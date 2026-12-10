"""直播平台适配层：B站 / 虎牙 / 抖音 / 视频号 / 直连地址。

上层（daemon / capture / cli / plugin）只认统一字段，平台差异全部收在这里：

    detect(text)                        把用户输入（链接 / 房间号 / UID）解析成 {platform, roomId, uid}
    room_info(platform, room_id)        直播间快照：{roomId, uid, live, title, cover, uname, face, online, liveTime}
    stream(platform, room_id, qn, codec) 可直接拉的 FLV：{url, qn, qnDesc, format, protocol, codec, headers}

B站走 live.py 的 playurl + pick_stream；虎牙走 mp.huya.com 的 profileRoom 缓存接口；
抖音走 webcast/room/web/enter；视频号走 mmfinderassistant-bin 的 get_live_info（要登录 cookie）；
直连地址（custom）不做平台解析，直接交给 ffmpeg / ffprobe（format 不是 flv，capture 会走 ffmpeg 路径）。
"""

import json
import os
import pathlib
import re
import secrets
import time
import urllib.request as _urlreq
from urllib.parse import urlencode, urlsplit

from . import httpc
from . import live

UA = ('Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 '
      '(KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36')

BILI = 'bili'
HUYA = 'huya'
DOUYIN = 'douyin'
WX = 'wx'
CUSTOM = 'custom'

LABELS = {BILI: 'B站', HUYA: '虎牙', DOUYIN: '抖音', WX: '视频号', CUSTOM: '直连地址'}

# 虎牙码率档位（rateArray 的 iBitRate → 显示名）
HUYA_QUALITY = [(8000, '蓝光8M'), (4000, '蓝光4M'), (2000, '超清'), (1000, '高清'), (500, '流畅')]


# ---------------------------------------------------------------- 输入解析

# 直连地址判定：rtmp/rtsp 一律算，http(s) 只看路径后缀（query 里的签名不参与）
_URL_PROTO = ('rtmp://', 'rtmps://', 'rtsp://', 'rtp://')
_MEDIA_SUFFIX = ('.m3u8', '.flv', '.ts', '.m4s', '.mp4')
# 这些域名有自己的房间号体系，别被「链接里带 .m3u8」抢走
_PLATFORM_HOSTS = ('huya.com', 'bilibili.com', 'douyin.com', 'weixin.qq.com',
                   'kuaishou.com', 'douyu.com')


def _looks_custom(s, low):
    if low.startswith(_URL_PROTO):
        return True
    if not low.startswith(('http://', 'https://')):
        return False
    if any(h in low for h in _PLATFORM_HOSTS):
        return False
    base = low.split('?', 1)[0].split('#', 1)[0].rstrip('/')
    return base.endswith(_MEDIA_SUFFIX)


def _wx_live_id(s):
    """从视频号链接里挖 liveId：/live/<id>、/web/pages/live/<id>、?liveId=/live_id=。"""
    m = re.search(r'channels\.weixin\.qq\.com/(?:live|web/pages/live)/([A-Za-z0-9_\-.]{4,})', s, re.I)
    if m:
        return m.group(1)
    m = re.search(r'[?&#](?:live_?id|liveId|liveid)=([A-Za-z0-9_\-.]{4,})', s, re.I)
    if m:
        return m.group(1)
    return ''


def detect(text):
    """把用户输入解析成 {platform, roomId, uid, label}。

    支持：
      919191 / 11342412                 纯数字（默认按 B站 房间号理解，除非给了平台前缀）
      huya:919191 / 虎牙 919191         显式平台
      https://www.huya.com/919191       虎牙房间页
      https://live.bilibili.com/22603245 B站直播间
      https://space.bilibili.com/6930731 B站 UP 主主页
      bili:6930731                      显式 B站 UID
      wx:abc123                         视频号 liveId
      https://channels.weixin.qq.com/live/abc123   视频号直播间
      https://x.com/a.m3u8?token=1      直连地址（m3u8 / flv / ts / rtmp / rtsp）
    """
    s = (text or '').strip()
    if not s:
        raise ValueError('输入为空')

    low = s.lower()

    # 视频号：wx:<liveid> / 视频号:<liveid> / channels.weixin.qq.com 的直播页
    m = re.match(r'^(?:wx|weixin|channels|视频号)\s*[:：]\s*([A-Za-z0-9_\-.]{4,})$', s)
    if m:
        return {'platform': WX, 'roomId': m.group(1), 'uid': 0, 'label': LABELS[WX]}
    if 'channels.weixin.qq.com' in low or ('weixin.qq.com' in low and 'live' in low):
        lid = _wx_live_id(s)
        if lid:
            return {'platform': WX, 'roomId': lid, 'uid': 0, 'label': LABELS[WX]}
        raise ValueError('视频号链接里找不到 liveId（支持 /live/<id> 或 ?liveId=xxx）：%s' % s)

    # 直连地址：custom:<url> 显式前缀，或直接贴 m3u8 / flv / ts / rtmp / rtsp
    m = re.match(r'^custom\s*[:：]\s*(\S+)$', s, re.I)
    if m:
        return {'platform': CUSTOM, 'roomId': m.group(1), 'uid': 0, 'label': LABELS[CUSTOM]}
    if _looks_custom(s, low):
        # 完整地址原样当 roomId（带 query 签名的 URL 不能截断）
        return {'platform': CUSTOM, 'roomId': s, 'uid': 0, 'label': LABELS[CUSTOM]}

    # 显式前缀：huya:919191 / bili:6930731
    m = re.match(r'^(huya|虎牙|bili|bilibili|b站)\s*[:：]?\s*(\d+)$', s)
    if m:
        plat = HUYA if m.group(1) in ('huya', '虎牙') else BILI
        rid = m.group(2)
        return {'platform': plat, 'roomId': int(rid) if plat == HUYA else 0,
                'uid': 0 if plat == HUYA else int(rid), 'label': LABELS[plat]}

    if 'huya.com' in low:
        m = re.search(r'huya\.com/(\d{4,12})', low)
        if not m:
            m = re.search(r'huya\.com/(?:u/)?(\d{4,12})', low)
        if not m:
            raise ValueError('从链接里找不到虎牙房间号：%s' % s)
        return {'platform': HUYA, 'roomId': int(m.group(1)), 'uid': 0, 'label': LABELS[HUYA]}

    if 'douyin.com' in low or low.startswith(('douyin:', 'dy:', '抖音')):
        m = re.search(r'douyin\.com/(?:share/)?(\d{6,20})', low)
        if not m:
            m = re.match(r'^(?:douyin|dy|抖音)\s*[:：]?\s*(\d{6,20})$', low)
        if not m:
            raise ValueError('从链接里找不到抖音直播间号（目前只支持 live.douyin.com/<数字>）：%s' % s)
        return {'platform': DOUYIN, 'roomId': int(m.group(1)), 'uid': 0, 'label': LABELS[DOUYIN]}

    if 'bilibili.com' in low:
        m = re.search(r'live\.bilibili\.com/(?:h5/)?(\d+)', low)
        if m:
            return {'platform': BILI, 'roomId': int(m.group(1)), 'uid': 0, 'label': LABELS[BILI]}
        m = re.search(r'space\.bilibili\.com/(\d+)', low)
        if m:
            return {'platform': BILI, 'roomId': 0, 'uid': int(m.group(1)), 'label': LABELS[BILI]}
        raise ValueError('B站链接里找不到房间号或 UID：%s' % s)

    m = re.match(r'^(\d{4,12})$', s)
    if m:
        # 纯数字默认当 B站 房间号；用户想看虎牙就写 huya:919191 或贴链接
        return {'platform': BILI, 'roomId': int(m.group(1)), 'uid': 0, 'label': LABELS[BILI]}

    raise ValueError('认不出这是哪个平台的输入：%s' % s)


# ---------------------------------------------------------------- B站

def _bili_room_info(room_id, cookie=''):
    d = live.room_info(room_id, cookie=cookie)
    uname, face = '', ''
    try:
        mi = live.master_info(int(d.get('uid') or 0), cookie=cookie)
        uname = mi.get('uname') or ''
        face = mi.get('face') or ''
    except Exception:
        pass
    return {
        'roomId': int(d.get('roomId') or room_id),
        'uid': int(d.get('uid') or 0),
        'live': bool(d.get('live')),
        'title': d.get('title') or '',
        'cover': d.get('cover') or '',
        'uname': uname,
        'face': face,
        'online': int(d.get('online') or 0),
        'liveTime': int(d.get('liveTime') or 0),
    }


def _bili_stream(room_id, qn=0, codec='', cookie=''):
    prefer = codec or 'avc'
    if qn <= 0:
        streams = live.playurl(room_id, qn=20000, cookie=cookie, codec='0,1')
        best = live.pick_stream(streams, 'flv', '')
    else:
        try:
            streams = live.playurl(
                room_id, qn=qn, cookie=cookie,
                codec='0' if prefer == 'avc' else ('1' if prefer == 'hevc' else '0,1'))
        except live.LiveError:
            streams = live.playurl(room_id, qn=qn, cookie=cookie, codec='0,1')
        best = live.pick_stream(streams, 'flv', prefer)
    return {
        'url': best['url'], 'qn': best['qn'],
        'qnDesc': live.QN_DESC.get(best['qn'], ''),
        'format': best['format'], 'protocol': best['protocol'], 'codec': best['codec'],
        'headers': {'Referer': 'https://live.bilibili.com/'},
    }


# ---------------------------------------------------------------- 虎牙

_HUYA_API = 'https://mp.huya.com/cache.php?m=Live&do=profileRoom&roomid=%s'


def _huya_profile(room_id):
    url = _HUYA_API % room_id
    try:
        r = httpc.get_json(url, headers={
            'Referer': 'https://www.huya.com/%s' % room_id,
            'User-Agent': UA,
            'Accept': 'application/json, text/plain, */*',
        })
    except Exception as e:
        raise live.LiveError('虎牙房间 %s 信息获取失败：%s' % (room_id, e))
    if not isinstance(r, dict):
        raise live.LiveError('虎牙房间 %s 信息返回为空（接口偶发空响应）' % room_id)
    if int(r.get('status') or 0) != 200 or not r.get('data'):
        raise live.LiveError('虎牙房间 %s 不存在或已关闭' % room_id)
    return r['data']


def _huya_room_info(room_id, cookie=''):
    d = _huya_profile(room_id)
    ld = d.get('liveData') or {}
    pf = d.get('profileInfo') or {}
    status = str(d.get('liveStatus') or '').upper()
    return {
        'roomId': int(ld.get('profileRoom') or room_id),
        'uid': int(pf.get('uid') or ld.get('yyid') or 0),
        'live': status == 'ON',
        'title': (ld.get('introduction') or d.get('welcomeText') or '').strip(),
        'cover': ld.get('screenshot') or '',
        'uname': (pf.get('nick') or ld.get('nick') or ('虎牙%s' % room_id)).strip(),
        'face': (pf.get('avatar180') or ld.get('avatar180') or ''),
        'online': int((d.get('liveData') or {}).get('totalCount') or 0),
        'liveTime': 0,
    }


_huya_line_rr = {}   # room_id -> 下一条要用的线路下标（403 时靠它 failover）


def _huya_stream(room_id, qn=0, codec='', cookie=''):
    d = _huya_profile(room_id)
    if str(d.get('liveStatus') or '').upper() != 'ON':
        raise live.LiveError('live_status=0（虎牙未开播）')
    stream = d.get('stream') or {}
    flv = stream.get('flv') or {}
    lines = flv.get('multiLine') or []
    if not lines:
        raise live.LiveError('虎牙没给出可用的 FLV 线路（可能是付费/加密直播）')
    # 线路优先级：webPriorityRate 越大越靠前；同档优先 AL
    lines = sorted(lines, key=lambda x: (int(x.get('webPriorityRate') or 0), x.get('cdnType') != 'AL'),
                   reverse=True)
    # 线路轮转：虎牙各 CDN 会单独抽风（实测 txdirect 2/5、tx 0/5 的 403），
    # 只盯 lines[0] 会在最好的线路不可用时直接录崩，把整场切成碎片。
    # 每次 stream() 调用（即每次重连）换下一条，最多 len(lines) 次内必能撞上好的。
    if len(lines) > 1:
        key = str(room_id)
        start = _huya_line_rr.get(key, 0) % len(lines)
        lines = lines[start:] + lines[:start]
        _huya_line_rr[key] = (start + 1) % len(lines)

    url = lines[0].get('url') or ''
    if not url:
        raise live.LiveError('虎牙线路地址为空')
    if url.startswith('//'):
        url = 'https:' + url

    rate = _huya_pick_rate(flv.get('rateArray') or [], qn)
    if rate:
        url += ('&' if '?' in url else '?') + 'ratio=%d' % rate

    return {
        'url': url, 'qn': qn or 0,
        'qnDesc': _huya_hint(stream, qn),
        'format': 'flv', 'protocol': 'http_stream', 'codec': 'avc',
        'headers': {'Referer': 'https://www.huya.com/%s' % room_id, 'User-Agent': UA},
    }


def _huya_pick_rate(rate_array, qn):
    """qn 是统一的码率上限（kbps），0/空 = 原画（不加 ratio）。"""
    if not rate_array or not qn:
        return 0
    avail = sorted({int(x.get('iBitRate') or 0) for x in rate_array if x.get('iBitRate')}, reverse=True)
    for b in avail:
        if b <= int(qn):
            return b
    return avail[-1] if avail else 0


def _huya_hint(stream, qn):
    ra = (stream.get('flv') or {}).get('rateArray') or []
    if not ra:
        return '原画'
    top = max(int(x.get('iBitRate') or 0) for x in ra)
    if not qn or qn >= top:
        return '原画(%d)' % top
    return '≤%d' % qn


# ---------------------------------------------------------------- 抖音

_DY_ENTER = 'https://live.douyin.com/webcast/room/web/enter/'
_DY_COOKIE_HINT = ('workRoot/douyin_cookie.txt', '环境变量 DOUYIN_COOKIE_FILE')
_dy_cache = {'ttwid': '', 'at': 0.0}

# flv_pull_url 的档位 -> 显示名（高到低）
DY_QUALITY = [('FULL_HD1', '超清'), ('HD1', '高清'), ('SD1', '标清'), ('SD2', '流畅')]


def _cn_num(v):
    """抖音在线人数可能是 '6万+' / '1.2万' / '' 这类中文，统一成 int。"""
    if isinstance(v, (int, float)):
        return int(v)
    t = str(v or '').strip().replace('+', '').replace(',', '')
    if not t:
        return 0
    mult = 1
    if t.endswith('万'):
        mult, t = 10000, t[:-1]
    elif t.endswith('亿'):
        mult, t = 100000000, t[:-1]
    try:
        return int(float(t) * mult)
    except Exception:
        return 0


def _dy_cookie_file():
    """抖音 cookie 文件：优先环境变量，其次 backend/../../_bili_live_work/douyin_cookie.txt。"""
    import os
    env = os.environ.get('DOUYIN_COOKIE_FILE')
    if env and os.path.exists(env):
        return env
    root = pathlib.Path(__file__).resolve().parents[2] / '_bili_live_work' / 'douyin_cookie.txt'
    return str(root)


def _dy_cookie():
    try:
        import pathlib as _pl
        return _pl.Path(_dy_cookie_file()).read_text(encoding='utf-8').strip()
    except Exception:
        return ''


def _dy_cookie_field(cookie, key):
    for part in (cookie or '').split(';'):
        part = part.strip()
        if part.startswith(key + '='):
            return part.split('=', 1)[1]
    return ''


def _dy_ttwid(force=False):
    """拿 ttwid：先读 cookie 文件，没有再请求 live.douyin.com 种一个。"""
    if not force and _dy_cache['ttwid'] and time.time() - _dy_cache['at'] < 3600:
        return _dy_cache['ttwid']
    ck = _dy_cookie()
    tw = _dy_cookie_field(ck, 'ttwid')
    if tw:
        _dy_cache['ttwid'] = tw
        _dy_cache['at'] = time.time()
        return tw
    try:
        req = _urlreq.Request('https://live.douyin.com/', headers={
            'User-Agent': UA, 'Accept': 'text/html,application/xhtml+xml'})
        with _urlreq.urlopen(req, timeout=15, context=httpc._CTX) as r:
            for sc in (r.headers.get_all('Set-Cookie') or []):
                if sc.startswith('ttwid='):
                    tw = sc.split(';', 1)[0].split('=', 1)[1]
                    _dy_cache['ttwid'] = tw
                    _dy_cache['at'] = time.time()
                    return tw
    except Exception:
        pass
    return ''


def _dy_enter(web_rid):
    """调 webcast/room/web/enter，返回房间 dict。ttwid+msToken 就够，不需要 a_bogus。"""
    ttwid = _dy_ttwid()
    if not ttwid:
        raise live.LiveError('抖音 ttwid 获取失败（检查 douyin_cookie.txt 或网络）')
    params = {
        'aid': '6383', 'app_name': 'douyin_web', 'live_id': '1',
        'device_platform': 'web', 'language': 'zh-CN', 'enter_from': 'web_live',
        'cookie_enabled': 'true', 'screen_width': '1920', 'screen_height': '1080',
        'browser_language': 'zh-CN', 'browser_platform': 'MacIntel',
        'browser_name': 'Chrome', 'browser_version': '131.0.0.0',
        'web_rid': str(web_rid),
    }
    url = _DY_ENTER + '?' + urlencode(params)
    ck = _dy_cookie()
    pieces = ['ttwid=%s' % ttwid, 'msToken=%s' % secrets.token_hex(64)]
    sid = _dy_cookie_field(ck, 'sessionid')
    if sid:
        pieces.append('sessionid=%s' % sid)
    try:
        r = httpc.get_json(url, headers={
            'Referer': 'https://live.douyin.com/%s' % web_rid,
            'User-Agent': UA,
            'Accept': 'application/json, text/plain, */*',
            'Accept-Language': 'zh-CN,zh;q=0.9',
        }, cookie='; '.join(pieces))
    except Exception as e:
        raise live.LiveError('抖音房间 %s 信息获取失败：%s' % (web_rid, e))
    rooms = ((r.get('data') or {}).get('data') or [])
    if not rooms:
        raise live.LiveError('抖音房间 %s 不存在或已关播' % web_rid)
    return rooms[0]


def _dy_room_info(web_rid, cookie=''):
    r = _dy_enter(web_rid)
    owner = r.get('owner') or {}
    stats = r.get('stats') or {}
    cover = ''
    urls = ((r.get('cover') or {}).get('url_list') or [])
    if urls:
        cover = urls[0]
    return {
        'roomId': int(r.get('id_str') or 0) or int(web_rid),
        'uid': int(owner.get('id_str') or 0),
        'live': str(r.get('status')) in ('2', '3'),
        'title': (r.get('title') or '').strip(),
        'cover': cover,
        'uname': (owner.get('nickname') or ('抖音%s' % web_rid)).strip(),
        'face': (((owner.get('avatar_thumb') or {}).get('url_list') or [''])[0]),
        'online': _cn_num(stats.get('total_user') or stats.get('user_count_str') or 0),
        'liveTime': 0,
    }


def _dy_stream(web_rid, qn=0, codec='', cookie=''):
    r = _dy_enter(web_rid)
    if str(r.get('status')) not in ('2', '3'):
        raise live.LiveError('live_status=0（抖音未开播）')
    su = r.get('stream_url') or {}
    flv = su.get('flv_pull_url') or {}
    if not flv:
        raise live.LiveError('抖音没给出 FLV 地址（可能是付费/连麦房间）')
    # 选档：qn=0 取最高；否则按 qn 当作「档位序号」理解（1=最高）
    order = [k for k, _ in DY_QUALITY if k in flv]
    order += [k for k in flv if k not in order]
    idx = 0
    if qn and int(qn) > 0:
        idx = min(int(qn) - 1, len(order) - 1)
    key = order[idx]
    url = flv.get(key) or ''
    if not url:
        raise live.LiveError('抖音 %s 档地址为空' % key)
    if url.startswith('//'):
        url = 'https:' + url
    return {
        'url': url, 'qn': 0,
        'qnDesc': dict(DY_QUALITY).get(key, key),
        'format': 'flv', 'protocol': 'http_stream', 'codec': 'avc',
        'headers': {'Referer': 'https://live.douyin.com/%s' % web_rid, 'User-Agent': UA},
    }


# ---------------------------------------------------------------- 直连地址（custom）

def _probe_media(url, timeout=15):
    """ffprobe 探一次直连地址（只读头，不落盘）。

    拿得到 streams 就算地址活着。直播流没有 duration，所以不拿 duration 当判据。
    ffprobe 不一定在 PATH 里（本机就是 /opt/homebrew/bin），统一走 finalize 的查找逻辑。
    """
    import subprocess
    from .finalize import find_ffprobe

    exe = find_ffprobe()
    if not exe:
        raise live.LiveError('没找到 ffprobe（装 ffmpeg 或设 BILI_FFPROBE），探测不了直连地址')
    entries = 'format=duration:stream=width,height,codec_name'
    fast = [exe, '-v', 'error', '-rw_timeout', '8000000',
            '-analyzeduration', '1500000', '-probesize', '1200000',
            '-show_entries', entries, '-of', 'json', url]
    plain = [exe, '-v', 'error', '-show_entries', entries, '-of', 'json', url]

    err = ''
    # 两次机会：带限制的快探（15s）→ 裸探（10s）。首次 DNS/TLS 冷启动偶尔吃满超时。
    for cmd, to in ((fast, timeout), (plain, min(timeout, 10))):
        try:
            p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                               timeout=to)
        except subprocess.TimeoutExpired:
            err = 'ffprobe 超时（%ss）' % to
            continue
        except Exception as e:
            err = '%s: %s' % (type(e).__name__, e)
            continue
        data = {}
        if p.returncode == 0:
            try:
                data = json.loads(p.stdout.decode('utf-8', 'replace') or '{}')
            except Exception:
                data = {}
        if data.get('streams'):
            return data
        err = ((p.stderr or b'').decode('utf-8', 'replace').strip().splitlines() or [''])[-1]\
            or ('ffprobe 退出码 %s' % p.returncode)
    raise live.LiveError('ffprobe 探测失败：%s' % (err or '未知错误'))


def _custom_title(url):
    u = (url or '').strip()
    base = u.split('?', 1)[0].split('#', 1)[0].rstrip('/')
    name = base.rsplit('/', 1)[-1]
    if name and name != base:
        return name
    return u or '直连地址'


def _custom_uname(url):
    try:
        host = urlsplit(url).netloc
    except Exception:
        host = ''
    return ('直连 %s' % host) if host else '直连地址'


_PROBE_CACHE = {}          # url -> (ts, data|None, hint)
_PROBE_TTL = 30.0


def _custom_probe(url):
    now = time.time()
    hit = _PROBE_CACHE.get(url)
    if hit and now - hit[0] < _PROBE_TTL:
        return hit[1], hit[2]
    data, hint = None, ''
    try:
        data = _probe_media(url)
    except Exception as e:
        hint = str(e)
    if len(_PROBE_CACHE) > 32:
        _PROBE_CACHE.clear()
    _PROBE_CACHE[url] = (now, data, hint)
    return data, hint


def _custom_room_info(url, cookie=''):
    url = (url or '').strip()
    if not url:
        raise live.LiveError('直连地址为空')
    probed, hint = _custom_probe(url)
    streams = (probed or {}).get('streams') or []
    if not streams:
        return {
            'roomId': url, 'uid': 0, 'live': False,
            'title': _custom_title(url), 'cover': '',
            'uname': _custom_uname(url), 'face': '',
            'online': 0, 'liveTime': 0,
            'hint': hint or 'ffprobe 没探到音视频流（地址失效 / 需要鉴权 / 不是媒体流）',
        }
    vids = [s for s in streams if s.get('width')]
    v = max(vids, key=lambda s: int(s.get('width') or 0) * int(s.get('height') or 0)) if vids else {}
    desc = []
    if v.get('width'):
        desc.append('%sx%s' % (v.get('width'), v.get('height') or '?'))
    codecs = [s.get('codec_name') for s in streams if s.get('codec_name')]
    if codecs:
        desc.append('/'.join(dict.fromkeys(codecs)))
    return {
        'roomId': url, 'uid': 0, 'live': True,
        'title': _custom_title(url), 'cover': '',
        'uname': _custom_uname(url), 'face': '',
        'online': 0, 'liveTime': 0,
        'hint': ' '.join(desc) or 'ffprobe 探测通过',
    }


def _custom_stream(url, qn=0, codec='', cookie=''):
    """直连地址不做任何转手：地址原样交给 capture，由 ffmpeg 拉流。

    format='auto' 是给 capture 的信号 —— 不是 FLV，别走 FLV tag 解析。
    """
    url = (url or '').strip()
    if not url:
        raise live.LiveError('直连地址为空')
    return {
        'url': url, 'qn': 0, 'qnDesc': '直连',
        'format': 'auto', 'protocol': 'ffmpeg', 'codec': 'copy',
        'headers': {},
    }


def _safe_mid(platform, key):
    """mid 会被拼进录制目录名（store.new_session: '<mid>_<时间>'），所以不能直接放 URL。

    custom 的完整地址里有 / : ? —— 拼进路径会把目录树拆散；用短 hash 当 mid，
    真实地址仍然留在 roomId 里，录制时照旧传给 platforms.stream()。
    """
    k = str(key or '')
    if platform == CUSTOM:
        import hashlib
        return 'custom_' + hashlib.md5(k.encode('utf-8')).hexdigest()[:10]
    if platform == WX:
        return 'wx_' + k
    return k


# ---------------------------------------------------------------- 视频号（wx）

_WX_LIVE_INFO = ('https://channels.weixin.qq.com/cgi-bin/'
                 'mmfinderassistant-bin/live/get_live_info')
_WX_COOKIE_PATH = str(pathlib.Path(__file__).resolve().parents[1] / 'wx_cookie.txt')
# 报错文案要能照着做：说清「从哪拿、放哪里」。只写「未配置或已失效（backend/wx_cookie.txt）」
# 等于让人自己猜相对路径落在哪（cwd 一变就找不到），也不告诉人 cookie 从哪儿复制。
_WX_COOKIE_HINTS = ('面板「视频号」的 cookie 输入框', '环境变量 WX_COOKIE_FILE', _WX_COOKIE_PATH)
_WX_NO_COOKIE = (
    '视频号直播需要登录 cookie：当前没有可用的。'
    '复制浏览器里已登录 channels.weixin.qq.com 的整行 Cookie'
    '（F12 → Network → get_live_info → 请求头 Cookie），粘进面板「视频号」的 cookie 框保存；'
    '也可以直接写进 %s，或用环境变量 WX_COOKIE_FILE / WX_COOKIE 指定。' % _WX_COOKIE_PATH)


def _wx_cookie_file():
    """视频号 cookie：环境变量 > backend/wx_cookie.txt > _bili_live_work/wx_cookie.txt。"""
    env = os.environ.get('WX_COOKIE_FILE')
    if env and os.path.exists(env):
        return env
    here = pathlib.Path(__file__).resolve()
    cand = [here.parents[1] / 'wx_cookie.txt',               # backend/wx_cookie.txt
            here.parents[2] / '_bili_live_work' / 'wx_cookie.txt']
    for p in cand:
        if p.exists():
            return str(p)
    return str(cand[0])


def _wx_cookie():
    v = (os.environ.get('WX_COOKIE') or '').strip()
    if v:
        return v
    try:
        raw = pathlib.Path(_wx_cookie_file()).read_text(encoding='utf-8').strip()
    except Exception:
        return ''
    # 允许整行粘贴（浏览器网络面板里复制的那一行能带 Cookie: 前缀）
    raw = raw.splitlines()[0].strip() if raw else ''
    if raw.lower().startswith('cookie:'):
        raw = raw.split(':', 1)[1].strip()
    return raw


def wx_cookie_path():
    """写在哪里：固定 backend/wx_cookie.txt（和 quark_cookie.txt 同级同风格）。

    和报错文案里的 _WX_COOKIE_PATH 用同一个常量，避免两处算法漂移后
    「提示的路径」和「实际写入的路径」对不上。
    """
    return _WX_COOKIE_PATH


def _wx_clean_cookie(text):
    """整行清理：去注释行、跨行拼成一行、剥掉 'Cookie:' 前缀。"""
    raw = ' '.join(l.strip() for l in (text or '').splitlines()
                   if l.strip() and not l.strip().startswith('#'))
    if raw.lower().startswith('cookie:'):
        raw = raw.split(':', 1)[1].strip()
    return raw


def save_wx_cookie(text):
    """整行 cookie 落盘（600 权限）。返回写入路径。"""
    raw = _wx_clean_cookie(text)
    if not raw:
        raise live.LiveError('视频号 cookie 是空的')
    if 'sessionid' not in raw:
        raise live.LiveError('视频号 cookie 不完整：必须含 sessionid（F12 → Network → '
                             'get_live_info → 复制整行 Cookie）')
    path = wx_cookie_path()
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, 'w', encoding='utf-8') as f:
        f.write(raw + '\n')
    return path


def _wx_headers():
    return {
        'Content-Type': 'application/json',
        'Referer': 'https://channels.weixin.qq.com/',
        'Origin': 'https://channels.weixin.qq.com',
        'User-Agent': UA,
        'Accept': 'application/json, text/plain, */*',
        'Accept-Language': 'zh-CN,zh;q=0.9',
    }


def wx_check(cookie=''):
    """探活：拿一个占位 live_id 调 get_live_info。300330 = 没登录 / cookie 失效。

    接口对「不存在的 live_id」会回业务层错误码（300334 之类），那恰好证明 cookie 过了鉴权；
    所以判据是「是不是 300330」，不是「返没返错」。
    """
    from . import httpc as _h
    path = wx_cookie_path()
    ck = (cookie or '').strip() or _wx_cookie()
    if not ck:
        return {'ok': False, 'ready': False, 'hasCookie': False, 'cookieFile': path,
                'error': _WX_NO_COOKIE}
    try:
        r = _h.post_json(_WX_LIVE_INFO, {'live_id': '1'}, headers=_wx_headers(),
                         cookie=ck, timeout=20)
    except Exception as e:
        return {'ok': False, 'ready': False, 'hasCookie': True, 'cookieFile': path,
                'error': '视频号接口请求失败：%s' % e}
    code, msg = _wx_err_code(r)
    if str(code) in ('', 'None', '0'):
        return {'ok': True, 'ready': True, 'hasCookie': True, 'cookieFile': path,
                'errCode': code, 'note': '凭据有效'}
    if str(code) in ('300330', '-1'):
        return {'ok': False, 'ready': False, 'hasCookie': True, 'cookieFile': path,
                'errCode': code, 'errMsg': msg,
                'error': 'cookie 无效或未登录（errCode=%s %s）' % (code, msg or '')}
    return {'ok': True, 'ready': True, 'hasCookie': True, 'cookieFile': path,
            'errCode': code, 'errMsg': msg,
            'note': 'cookie 已通过鉴权（接口回 errCode=%s，属业务层错误）' % code}


def _find_stream_urls(obj, _out=None):
    """递归翻响应 JSON，把所有 .m3u8 / .flv 地址捞出来（去重，https+m3u8 优先）。

    故意不写死字段路径：视频号的返回结构时不时变，字段名猜错的代价比多翻一层大。
    """
    out = [] if _out is None else _out
    if isinstance(obj, dict):
        for v in obj.values():
            _find_stream_urls(v, out)
    elif isinstance(obj, (list, tuple)):
        for v in obj:
            _find_stream_urls(v, out)
    elif isinstance(obj, str):
        u = obj.strip()
        if u.startswith('//'):
            u = 'https:' + u
        low = u.lower()
        if low.startswith(('http://', 'https://')) and \
                low.split('?', 1)[0].split('#', 1)[0].endswith(('.m3u8', '.flv')):
            out.append(u)
    return _wx_dedup_urls(out)


def _wx_dedup_urls(urls):
    seen, uniq = set(), []
    for u in urls:
        if u in seen:
            continue
        seen.add(u)
        uniq.append(u)
    uniq.sort(key=lambda u: (0 if u.lower().startswith('https://') else 1,
                             0 if '.m3u8' in u.lower().split('?', 1)[0] else 1))
    return uniq


def _wx_err_code(r):
    """从响应里翻错误码：顶层 errCode/errcode/ret，或嵌套的 base_resp.ret。"""
    if isinstance(r, dict):
        for k in ('errCode', 'errcode', 'ret'):
            if k in r:
                return r.get(k), (r.get('errMsg') or r.get('errmsg') or r.get('msg') or '')
        for v in r.values():
            if isinstance(v, (dict, list)):
                code, msg = _wx_err_code(v)
                if str(code) not in ('', 'None'):
                    return code, msg
    elif isinstance(r, (list, tuple)):
        for v in r:
            code, msg = _wx_err_code(v)
            if str(code) not in ('', 'None'):
                return code, msg
    return '', ''


def _find_first(obj, keys, kind=str):
    """按 key 名递归找一个值（不写死完整路径）。流地址一类的 http 值会被跳过。"""
    keys = {k.lower() for k in keys}
    if isinstance(obj, dict):
        for k, v in obj.items():
            if str(k).lower() in keys and isinstance(v, kind) and not isinstance(v, bool):
                if isinstance(v, str):
                    v = v.strip()
                    if not v or v.startswith(('http://', 'https://', '//')):
                        continue
                if v != '':
                    return v
        for v in obj.values():
            if isinstance(v, (dict, list, tuple)):
                got = _find_first(v, keys, kind)
                if got is not None:
                    return got
    elif isinstance(obj, (list, tuple)):
        for v in obj:
            if isinstance(v, (dict, list, tuple)):
                got = _find_first(v, keys, kind)
                if got is not None:
                    return got
    return None


def _wx_live_info(live_id, cookie=''):
    """POST get_live_info，返回 {'raw': 响应, 'urls': [可选流地址]}。

    事实：没有登录态时这个接口恒定回 {"errCode":300330,"errMsg":"request failed"}，
    所以错误信息里必须带 errCode，使用者一眼能看出是「cookie 没配/过期」还是别的问题。
    """
    live_id = str(live_id or '').strip()
    if not live_id:
        raise live.LiveError('视频号需要 liveId（wx:<liveId> 或贴直播页链接）')
    ck = (cookie or '').strip() or _wx_cookie()
    if not ck:
        raise live.LiveError(_WX_NO_COOKIE)
    try:
        r = httpc.post_json(_WX_LIVE_INFO, {'live_id': live_id},
                            headers=_wx_headers(), cookie=ck, timeout=20)
    except Exception as e:
        raise live.LiveError('视频号 live_info 请求失败：%s' % e)

    code, msg = _wx_err_code(r)
    if str(code) not in ('', 'None', '0'):
        extra = ''
        if str(code) in ('300330', '-1', '300334'):
            extra = ('；这个码通常就是未登录 / cookie 过期'
                     '（在面板「视频号」里重新粘贴 cookie，或写进 %s）' % _WX_COOKIE_PATH)
        raise live.LiveError('视频号 live_info 返回 errCode=%s errMsg=%s%s'
                             % (code, msg or '(空)', extra))
    return {'raw': r, 'urls': _find_stream_urls(r), 'liveId': live_id}


def _wx_room_info(live_id, cookie=''):
    d = _wx_live_info(live_id, cookie)
    r = d['raw']
    online = _find_first(r, ('online_count', 'onlineCount', 'viewer_count',
                             'audience_count', 'audienceCount'), int)
    if online is None:
        online = _cn_num(_find_first(r, ('online_count', 'onlineCount', 'viewer_count',
                                         'audience_count'), str) or 0)
    return {
        'roomId': str(live_id), 'uid': 0,
        'live': bool(d['urls']),
        'title': (_find_first(r, ('title', 'liveTitle', 'live_title', 'desc', 'description'), str)
                  or '').strip(),
        'cover': (_find_first(r, ('cover', 'coverUrl', 'cover_url', 'thumb', 'thumbUrl'), str) or ''),
        'uname': (_find_first(r, ('nickname', 'nickName', 'nick_name', 'username'), str)
                  or ('视频号%s' % live_id)).strip(),
        'face': (_find_first(r, ('headImgUrl', 'head_img', 'headImg', 'avatar'), str) or ''),
        'online': int(online or 0),
        'liveTime': 0,
    }


def _wx_stream(live_id, qn=0, codec='', cookie=''):
    d = _wx_live_info(live_id, cookie)
    urls = d['urls']
    if not urls:
        raise live.LiveError('视频号 %s 没解析到流地址（可能未开播/已结束，或返回结构变了）'
                             % live_id)
    url = urls[0]
    fmt = 'hls' if url.lower().split('?', 1)[0].endswith('.m3u8') else 'flv'
    return {
        'url': url, 'qn': 0, 'qnDesc': '原画',
        'format': fmt, 'protocol': 'http_stream', 'codec': 'avc',
        'headers': {'Referer': 'https://channels.weixin.qq.com/', 'User-Agent': UA},
    }

# ---------------------------------------------------------------- 统一入口

def room_info(platform, room_id, cookie=''):
    platform = platform or BILI
    if platform == HUYA:
        return _huya_room_info(room_id, cookie)
    if platform == DOUYIN:
        return _dy_room_info(room_id, cookie)
    if platform == WX:
        return _wx_room_info(room_id, cookie)
    if platform == CUSTOM:
        return _custom_room_info(room_id, cookie)
    return _bili_room_info(room_id, cookie)


def stream(platform, room_id, qn=0, codec='', cookie=''):
    platform = platform or BILI
    if platform == HUYA:
        return _huya_stream(room_id, qn, codec, cookie)
    if platform == DOUYIN:
        return _dy_stream(room_id, qn, codec, cookie)
    if platform == WX:
        return _wx_stream(room_id, qn, codec, cookie)
    if platform == CUSTOM:
        return _custom_stream(room_id, qn, codec, cookie)
    return _bili_stream(room_id, qn, codec, cookie)


def resolve(text, cookie=''):
    """输入 → 完整的主播条目（ups.json 里存的那一坨）。"""
    info = detect(text)
    plat, rid, uid = info['platform'], info['roomId'], info['uid']
    if plat == DOUYIN:
        if not rid:
            raise ValueError('抖音需要直播间号（live.douyin.com/<数字>）')
        snap = _dy_room_info(rid)
        return {'mid': str(rid), 'platform': DOUYIN, 'roomId': rid,
                'uid': snap['uid'], 'uname': snap['uname'], 'face': snap['face'],
                'title': snap['title'], 'live': snap['live'], 'enabled': True}
    if plat == HUYA:
        if not rid:
            raise ValueError('虎牙需要房间号')
        snap = _huya_room_info(rid)
        return {'mid': str(snap['roomId']), 'platform': HUYA, 'roomId': snap['roomId'],
                'uid': snap['uid'], 'uname': snap['uname'], 'face': snap['face'],
                'title': snap['title'], 'live': snap['live'], 'enabled': True}
    if plat == CUSTOM:
        if not rid:
            raise ValueError('直连地址需要完整 URL（m3u8 / flv / ts / rtmp）')
        snap = _custom_room_info(rid, cookie)
        return {'mid': _safe_mid(CUSTOM, rid), 'platform': CUSTOM, 'roomId': str(rid),
                'uid': 0, 'uname': snap['uname'], 'face': '',
                'title': snap['title'], 'live': snap['live'], 'enabled': True}
    if plat == WX:
        if not rid:
            raise ValueError('视频号需要 liveId（wx:<liveId> 或贴直播页链接）')
        snap = _wx_room_info(rid, cookie)
        return {'mid': _safe_mid(WX, rid), 'platform': WX, 'roomId': str(rid),
                'uid': 0, 'uname': snap['uname'], 'face': snap['face'],
                'title': snap['title'], 'live': snap['live'], 'enabled': True}
    # B站：给了 UID 就先查房间
    if not rid and uid:
        r = live.room_of_mid(uid, cookie=cookie)
        if r and r.get('roomId'):
            rid = int(r['roomId'])
    if not rid:
        raise ValueError('B站需要直播间号或 UP 主 UID')
    snap = _bili_room_info(rid, cookie)
    return {'mid': str(snap['uid'] or rid), 'platform': BILI, 'roomId': snap['roomId'],
            'uid': snap['uid'], 'uname': snap['uname'], 'face': snap['face'],
            'title': snap['title'], 'live': snap['live'], 'enabled': True}


def label(platform):
    return LABELS.get(platform or BILI, platform or LABELS[BILI])

