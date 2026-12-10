# -*- coding: utf-8 -*-
"""抓流：FLV 自己解析 tag 头，非 FLV（直连地址 / HLS）交给 ffmpeg。

两条路：
  1. FLV（B站/虎牙/抖音）：自己解析 tag 头，改写时间戳，按关键帧切分P。
     为什么不用 ffmpeg 直接拉流：
       - 本机命令行程序建不了 HTTPS（schannel 无凭据），ffmpeg 拉 https 直接失败；
       - 直播流地址带 expires，会过期，ffmpeg 不会自己换地址；
       - 自己读写才能精确统计字节/时长，并在断流处对齐关键帧。
  2. 直连地址（custom）/ HLS（视频号 m3u8）：地址由调用方给全，没有取流签名要换，
     交给 ffmpeg `-c copy -f mpegts` 直接落盘。分P 用「进程到点重启」切，文件名沿用
     part-%03d.flv（finalize 只清理 .flv，且 ffmpeg 靠内容探测格式，remux mp4 不受影响）。

每个分P文件都是完整可转封装的容器 → 之后用 ffmpeg -c copy 转 mp4 无损失。
"""
import os
import struct
import subprocess
import threading
import time

from . import httpc, live, platforms
from .util import ensure_dir, fmt_size

FLV_HEADER = b'FLV\x01\x05\x00\x00\x00\x09\x00\x00\x00\x00'
TAG_AUDIO, TAG_VIDEO, TAG_SCRIPT = 8, 9, 18
# 时间戳跳变阈值（毫秒）：直播正常帧间隔 <200ms，断流重连后绝对时间戳一次跳几十秒到几分钟。
# 超过这个值就判定为断流，把时间轴重锚到上一帧之后（见 FlvSink.write_tag）。
# 实测虎牙每次换线/重连只给 4~5 秒的洞，8000ms 的阈值根本兜不住：
# 47 分钟的场次音频时间轴被 1074 个 4~5 秒的洞拉长到 7595 秒（2.6 倍），
# 表现就是一卡一卡 + 音画彻底错位。正常帧间隔最长 ~100ms，取 500ms 足够。
TS_JUMP_MS = 500

# 跳变重锚时给每条轨补的「正常帧间隔」。原来统一 +1ms，会把跳变后的第一帧
# 压到上一帧紧后面，播放器看到的就是画面抽一下、音画错位。
FRAME_GAP_MS = {TAG_VIDEO: 40, TAG_AUDIO: 23}


class NotLive(RuntimeError):
    """接口说在播、取流时又报 live_status=0。这种重试也没用，直接收工。"""


class FlvSink:
    """往一个 FLV 文件里写 tag：新文件补 FLV 头，续写则接着原文件。"""

    def __init__(self, path, header=None, resume_ts=None):
        ensure_dir(os.path.dirname(path))
        self.path = path
        if resume_ts is None:
            self.f = open(path, 'wb')
            self.f.write(header or FLV_HEADER)
            self.base_ts = None       # 本文件首个 tag 的原始时间戳
            self.offset = 0
            self.last_ts = -1
        else:
            self.f = open(path, 'ab')
            self.base_ts = None
            self.offset = resume_ts + 1
            self.last_ts = resume_ts
        self.first_ts = 0 if resume_ts is None else 0
        # 断流重锚统计：录制结束时可以把「救回来的空档」写进日志
        self.jump_count = 0
        self.jump_saved_ms = 0
        # 音视频各自一条时间轴。以前共用一个 last_ts，音频写完 10ms 后视频帧
        # 就会被判定「时间戳倒退」并强行改成 last+1ms —— 40ms 的帧间隔被压成 1ms，
        # 表现就是画面一抽一抽，mp4 里还留下大量超短 duration。
        self._tracks = {}

    def close(self):
        try:
            self.f.flush()
            os.fsync(self.f.fileno())
        except Exception:
            pass
        try:
            self.f.close()
        except Exception:
            pass

    @property
    def bytes(self):
        return self.f.tell()

    @property
    def duration_ms(self):
        return max(0, self.last_ts)

    def _track(self, tag_type):
        st = self._tracks.get(tag_type)
        if st is None:
            # 每条轨自己的基准与偏移；续写时分P从 resume_ts 之后接上
            st = {'base': None, 'off': self.offset,
                  'last': (self.offset - 1) if self.offset else -1}
            self._tracks[tag_type] = st
        return st

    def write_tag(self, tag_type, data_size, raw_ts, ext_ts, stream_id, payload, set_base=True):
        raw = (int(ext_ts) << 24) | int(raw_ts)
        if tag_type in (TAG_AUDIO, TAG_VIDEO):
            st = self._track(tag_type)
            if st['base'] is None and set_base:
                # 直播流第一条往往是 onMetaData（时间戳 0），真正的音视频时间戳是
                # 「开播至今」，所以基准必须取首条音视频 tag，否则整段会被画到几小时长。
                st['base'] = raw
            if st['base'] is None:
                ts = self.offset
            else:
                ts = raw - st['base'] + st['off']
                # 断流重连时绝对时间戳会突然往前跳（实测 185s/333s/507s）。直接平移会让
                # mp4 出现「一帧持续好几分钟」，把跳变点重锚到上一帧 + 正常帧间隔。
                if st['last'] >= 0 and ts - st['last'] > TS_JUMP_MS:
                    gap = FRAME_GAP_MS.get(tag_type, 20)
                    saved = ts - st['last'] - gap
                    st['off'] = st['last'] + gap - (raw - st['base'])
                    ts = st['last'] + gap
                    self.jump_count += 1
                    if saved > 0:
                        self.jump_saved_ms += int(saved)
            if ts < 0:
                ts = 0
            if ts <= st['last']:
                ts = st['last'] + 1        # 同一毫秒内的包也要单调
            st['last'] = ts
        else:
            ts = self.offset                   # 脚本 tag：落在段落起点
        if ts > self.last_ts:
            self.last_ts = ts
        head = (struct.pack('>B', tag_type) + int(data_size).to_bytes(3, 'big') +
                (ts & 0xFFFFFF).to_bytes(3, 'big') +
                struct.pack('>B', (ts >> 24) & 0xFF) +
                int(stream_id).to_bytes(3, 'big'))
        self.f.write(head)
        self.f.write(payload)
        self.f.write(struct.pack('>I', 11 + data_size))


def _read_exact(stream, n):
    buf = b''
    while len(buf) < n:
        chunk = stream.read(n - len(buf))
        if not chunk:
            return buf
        buf += chunk
    return buf


def _stop_proc(proc, grace=5.0):
    """收掉 ffmpeg：先 SIGTERM 让它写完最后一个包，超时才 SIGKILL。"""
    if proc is None or proc.poll() is not None:
        return
    try:
        proc.terminate()
        proc.wait(timeout=grace)
        return
    except Exception:
        pass
    try:
        proc.kill()
        proc.wait(timeout=grace)
    except Exception:
        pass


def _file_tail(path, limit=600):
    try:
        with open(path, 'rb') as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - limit))
            return f.read().decode('utf-8', 'replace').strip()
    except OSError:
        return ''


def _short_url(url, limit=110):
    """日志里别把整条签名地址刷满屏。"""
    u = str(url or '')
    base = u.split('?', 1)[0]
    if len(base) > limit:
        base = base[:limit - 20] + '...' + base[-15:]
    return base + ('?…' if '?' in u else '')


class Capture:
    """一次直播的抓流器（跨断流重连）。对外只读 snapshot()。"""

    def __init__(self, session, settings, log, stop_event=None, danmaku=None, platform='bili'):
        self.session = session
        self.settings = settings
        self.log = log
        self.stop_event = stop_event or threading.Event()
        self.danmaku = danmaku
        self.platform = platform or 'bili'
        self.room_id = session.room_id
        self.cookie = settings.get('_cookie') or ''
        # maxQn = 0 表示「自动取该主播当前最高画质」（注意 0 是合法值，不能写 or 10000）
        qn = settings.get('maxQn')
        self.qn = int(qn) if qn not in (None, '') else 0
        self.raw_dir = ensure_dir(os.path.join(session.dir, 'raw'))
        self.status = {
            'state': 'starting',
            'bytes': 0,
            'parts': 0,
            'curPart': 0,
            'curPartBytes': 0,
            'curPartMs': 0,
            'startedAt': time.time(),
            'lastDataAt': 0,
            'stream': '',
            'reconnects': 0,
            'error': '',
            'bitrateKbps': 0,
        }
        self._lock = threading.Lock()
        self._sink = None
        # 非 FLV（custom / HLS）走 ffmpeg：没有 FlvSink，分P 进度靠 path 上的文件大小
        self._raw_path = ''
        self._raw_bytes = 0
        self._raw_base = 0
        self._part_index = 0
        self._part_last_ts = -1
        self._rotate = False
        self._speed_t0 = time.time()
        self._speed_bytes = 0
        self._total_bytes = 0
        self._part_started = time.time()
        self._part_closed = False
        self._seq = {}          # 关键的编解码头：video AVC/HEVC sequence header + AAC header
        # 虎牙的 FLV 是分块响应（单连接只给 1~2MB），必须高频重连；
        # 但每个 wsSecret 链接有效期有好几分钟，缓存住避免每次重连都打一次取流接口。
        self._stream_cache = None
        self._stream_cache_at = 0.0
        self._raw_last = {}     # 虎牙去重用：每个轨最近写过的绝对时间戳（ms）
        self._drop_video_until_idr = False   # 丢过 IDR 之后，P 帧要一直丢到下一个 IDR
        self._offline_hits = 0   # 连续「取不到流」的次数（见 run()，单次不算下播）

    # ------------------------------------------------------------ 取流缓存

    # 缓存多久：B站 playurl 的地址分钟级就可能失效，不缓存；虎牙的 wsSecret 几十分钟有效
    # 虎牙的 FLV 每次连接只回 1~2MB 的快照，必须重新取流（新 wsSecret）才能拿到更新的位置，
    # 所以这里不缓存；B站 playurl 地址本身就是长连接，也不需要缓存。
    _CACHE_TTL = {}

    def _cached_stream(self):
        ttl = self._CACHE_TTL.get(self.platform, 0)
        if not ttl or not self._stream_cache:
            return None
        if time.time() - self._stream_cache_at > ttl:
            return None
        return self._stream_cache

    def _cache_stream(self, best):
        if self.platform in self._CACHE_TTL:
            self._stream_cache = best
            self._stream_cache_at = time.time()

    # ------------------------------------------------------------ 对外

    def snapshot(self):
        s = dict(self.status)
        s['parts'] = self._part_index
        s['bytes'] = self._total_bytes
        if self._sink is not None:
            s['curPartBytes'] = self._sink.bytes
            s['curPartMs'] = self._elapsed_ms()
        elif self._raw_path:
            s['curPartBytes'] = self._raw_bytes
            s['curPartMs'] = self._elapsed_ms()
        return s

    @property
    def part_seconds(self):
        """分P 时长每次实时读设置：面板里改完，当前这场也立刻按新值切。"""
        try:
            return max(60, int(self.settings.get('partSeconds') or 7200))
        except (TypeError, ValueError):
            return 7200

    @property
    def offline_hits_needed(self):
        """连续几次取不到流才判定「真的下播」（默认 3）。"""
        try:
            return max(1, int(self.settings.get('offlineHits') or 3))
        except (TypeError, ValueError):
            return 3

    @property
    def offline_check_sec(self):
        """两次下播判定之间的间隔（默认 10 秒）。"""
        try:
            return max(1, int(self.settings.get('offlineCheckSec') or 10))
        except (TypeError, ValueError):
            return 10

    def _elapsed_ms(self):
        """分P 时长用墙钟算：直播流的时间戳是「开播至今」，不能当录制时长。"""
        if not self._part_started:
            return 0
        return int(max(0.0, time.time() - self._part_started) * 1000)

    def request_stop(self):
        self.stop_event.set()

    @property
    def stopping(self):
        return self.stop_event.is_set()

    # ------------------------------------------------------------ 主循环

    def run(self):
        backoff = 2.0
        fails = 0
        first_fail_at = 0.0   # 本轮连续失败的起始时间，给虎牙的「熬」逻辑用
        if self.danmaku:
            self.danmaku.start()
        try:
            while not self.stopping:
                try:
                    self._capture_once()
                except NotLive as e:
                    # 「stream() 这一下没拿到」≠「主播下播了」。平台的 playurl 会偶发
                    # live_status=0 / 空地址，一次就收工会把一场直播切成两段碎片录播，
                    # 所以：连续 N 次（默认 3 次、间隔 10 秒）都拿不到才判下播。
                    self._offline_hits += 1
                    need = self.offline_hits_needed
                    if self._offline_hits >= need:
                        self.log('连续 %d 次取不到流（%s），判定直播已结束，收工',
                                 self._offline_hits, e)
                        self.status['state'] = 'done'
                        # 正常下播不是错误：不清掉的话前端会把一场正常结束的直播
                        # 标成红字（error 停留在「取流失败 2/3」），看着像出事了。
                        self.status['error'] = ''
                        break
                    wait = self.offline_check_sec
                    self.log('取流说没在播（%s），第 %d/%d 次，%d 秒后再试（单次失败不算下播）',
                             e, self._offline_hits, need, wait)
                    self.status['state'] = 'reconnecting'
                    self.status['error'] = '取流失败 %d/%d：%s' % (self._offline_hits, need, e)
                    slept = 0.0
                    while slept < wait and not self.stopping:
                        step = min(0.5, wait - slept)
                        time.sleep(step)
                        slept += step
                    continue
                except Exception as e:
                    fails += 1
                    if not first_fail_at:
                        first_fail_at = time.time()
                    msg = '%s: %s' % (type(e).__name__, e)
                    self.log('抓流异常（连续第 %d 次）：%s', fails, msg)
                    _exc = getattr(self.log, 'exc', None)
                    if callable(_exc):
                        _exc('抓流异常详情')
                    self.status['state'] = 'reconnecting'
                    self.status['error'] = msg
                    self.status['reconnects'] = int(self.status.get('reconnects') or 0) + 1
                else:
                    fails = 0
                    first_fail_at = 0.0
                    self._offline_hits = 0
                    backoff = 1.0 if self.platform == platforms.HUYA else 2.0
                finally:
                    self._close_part_handle()

                if self.stopping:
                    break
                if fails >= 8:
                    # 虎牙的线路会成片 403，原来 8 次 × 0.15s ≈ 10 秒就判死，
                    # 一场两小时的直播能被切成几十个碎片。改成「次数够 + 时间也够」才放弃。
                    endured = (time.time() - first_fail_at) if first_fail_at else 0.0
                    if self.platform == platforms.HUYA and endured < 120:
                        if fails % 8 == 0:
                            self.log('连续失败 %d 次，已坚持 %d 秒，继续重试（虎牙线路抽风）',
                                     fails, int(endured))
                    else:
                        self.log('连续失败 %d 次，结束抓流', fails)
                        self.status['state'] = 'error'
                        break
                wait = min(20.0, backoff)
                slept = 0.0
                while slept < wait and not self.stopping:
                    step = min(0.5, wait - slept)
                    time.sleep(step)
                    slept += step
                backoff *= 1.6
        finally:
            self._close_part(closed=True)
            if self.danmaku:
                self.danmaku.stop()
            if self.status['state'] != 'error':
                self.status['state'] = 'done'
            self.status['endedAt'] = time.time()
        return self.snapshot()

    # ------------------------------------------------------------ 单次连接

    def _capture_once(self):
        prefer_codec = self.settings.get('preferCodec') or 'avc'
        best = self._cached_stream()
        try:
            if best is None:
                best = platforms.stream(self.platform, self.room_id, qn=self.qn,
                                        codec=prefer_codec, cookie=self.cookie)
                self._cache_stream(best)
        except live.LiveError as e:
            if 'live_status=0' in str(e):
                raise NotLive(str(e))
            raise
        if self.qn <= 0 and best.get('qn'):
            self.log('自动画质：qn=%s（%s %s）', best['qn'], best['codec'], best.get('qnDesc') or '')
            self.session.update({'maxQn': best['qn'], 'vcodec': best['codec']})
        self.status['stream'] = '%s/%s/%s qn=%s' % (
            best['protocol'], best['format'], best['codec'], best['qn'])
        self.status['state'] = 'recording'
        self.status['error'] = ''
        self.log('取流：%s %s（qn=%s %s）', best['protocol'], best['format'],
                 best['qn'], best.get('qnDesc') or '')
        if best['format'] != 'flv' or self.platform in (platforms.WX, platforms.CUSTOM, platforms.HUYA):
            # 直连地址 / HLS / 视频号 / 虎牙：整段交给 ffmpeg（-c copy 原样转封装）。
            # 虎牙为什么不走自研 FlvSink：它每次重连给的是「当前 GOP 起点快照」，自研路径
            # 必须自己判 GOP 边界、自己压时间轴，踩过花屏（缺参考帧）、时长虚高、收尾卡死
            # 三个坑。实测 ffmpeg 直拉同样拿不到满帧（11.5 fps，SPS 声称 60），但文件干净、
            # 时长准、断了就自己退出并由 run() 重新签名重连，稳定性换得来。
            # 视频号即使给的是 .flv 也走这条路：它的 flv 带微信自己的封装习惯，
            # 自解析得赌 tag 结构和时间戳都规矩，而 ffmpeg 的 demuxer 宽容得多，
            # 顺手还能靠 -sn/-dn 把字幕轨、数据轨挡在 mp4 外面。
            return self._capture_ffmpeg(best)

        try:
            stream = httpc.Stream(best['url'],
                                  headers=best.get('headers') or {'Referer': 'https://live.bilibili.com/'},
                                  cookie=self.cookie, timeout=25)
        except Exception:
            # 链接过期/被 CDN 拒了：丢掉缓存，下一轮重新取流
            self._stream_cache = None
            self._stream_cache_at = 0.0
            raise
        try:
            header = _read_exact(stream, 13)
            if not header or header[:3] != b'FLV':
                raise RuntimeError('不是 FLV 流（前 13 字节 %r）' % header[:13])

            # 同一次直播里重连：接着当前分P文件续写；分P 已收尾则另起一段
            if self._sink is None:
                if self._part_index == 0:
                    self._open_part(header, resume=False)
                else:
                    self._open_part(None, resume=not self._part_closed)
            first = True
            while not self.stopping:
                head = _read_exact(stream, 11)
                if len(head) < 11:
                    self.log('流结束（连接被关闭），准备重连')
                    return
                tag_type = head[0]
                data_size = int.from_bytes(head[1:4], 'big')
                raw_ts = int.from_bytes(head[4:7], 'big')
                ext_ts = head[7]
                stream_id = int.from_bytes(head[8:11], 'big')
                payload = _read_exact(stream, data_size)
                if len(payload) < data_size:
                    self.log('流中断（payload 不完整），准备重连')
                    return
                if len(_read_exact(stream, 4)) < 4:
                    self.log('流中断（缺 PreviousTagSize），准备重连')
                    return

                if first:
                    self.log('开始写入分P %d', self._part_index)
                    first = False

                # 记住编解码头：切新段时要补在最前面，否则 ffmpeg 拿不到 SPS/PPS
                if tag_type == TAG_VIDEO and len(payload) >= 2 and payload[1] == 0:
                    self._seq['video'] = payload
                elif tag_type == TAG_AUDIO and len(payload) >= 2 and payload[0] >> 4 == 10 and payload[1] == 0:
                    self._seq['audio'] = payload

                # 该切段了：等到下一个关键帧再切，保证每段都从关键帧开始
                if self._rotate and tag_type == TAG_VIDEO and payload and (payload[0] >> 4) == 1:
                    self._rotate = False
                    self._close_part(closed=True)
                    self._open_part(None, resume=False)

                if self.platform == platforms.HUYA and tag_type in (8, 9):
                    # 虎牙每次重连给的是「当前 GOP 起点的快照」，边缘节点还会重放同一段。
                    # 用绝对时间戳做闸门丢掉重放的部分 —— 但必须按 GOP 对齐：
                    # 一旦丢掉某个 IDR，它后面的 P 帧就没有参考帧了，硬接上去必花屏
                    # （实测表现：三格重复 + 马赛克 + illegal short term buffer state）。
                    raw_ms = (int(ext_ts) << 24) | int(raw_ts)
                    prev = self._raw_last.get(tag_type)
                    is_seq = (tag_type == TAG_VIDEO and len(payload) >= 2 and payload[1] == 0)
                    is_idr = (tag_type == TAG_VIDEO and len(payload) > 0 and (payload[0] >> 4) == 1)
                    if is_seq:
                        pass                       # 编解码头永远保留，丢了整段解不出来
                    elif tag_type == TAG_VIDEO:
                        if self._drop_video_until_idr:
                            if is_idr and (prev is None or raw_ms > prev):
                                self._drop_video_until_idr = False
                            else:
                                continue           # 还在等新的 IDR，P 帧继续丢
                        if prev is not None and raw_ms <= prev:
                            if is_idr:
                                self._drop_video_until_idr = True
                            continue
                    elif prev is not None and raw_ms <= prev:
                        continue                       # 音频帧互不依赖，重复的直接丢
                    self._raw_last[tag_type] = raw_ms
                self._sink.write_tag(tag_type, data_size, raw_ts, ext_ts, stream_id, payload)
                self._total_bytes += 11 + data_size + 4
                self._part_last_ts = self._sink.last_ts
                self.status['lastDataAt'] = time.time()
                if self._elapsed_ms() >= self.part_seconds * 1000:
                    self._rotate = True
                self._speed_tick()
        finally:
            stream.close()

    # ------------------------------------------------------------ 非 FLV：ffmpeg 直拉

    def _capture_ffmpeg(self, best):
        """直连地址 / HLS / 视频号：ffmpeg -c copy -f mpegts 直接落盘，到分P 时长重启进程切段。

        为什么写 mpegts 而不是 FLV：ffmpeg 输出 FLV 要自己管 tag 时间戳，断流续写更麻烦；
        mpegts 天生适合流式落盘。文件名仍用 part-%03d.flv —— finalize 里「清 raw」的条件是
        文件后缀 .flv，ffmpeg 又靠内容探测容器，所以既不用改 finalize，remux 成 mp4 也不受影响。
        """
        from .finalize import find_ffmpeg

        exe = find_ffmpeg()
        if not exe:
            raise RuntimeError('没找到 ffmpeg：直连地址 / HLS 录制需要它（设 BILI_FFMPEG 或装 ffmpeg）')
        url = (best.get('url') or '').strip()
        if not url:
            raise RuntimeError('取流结果里没有播放地址')
        headers = best.get('headers') or {}
        fmt = best.get('format') or 'auto'
        # 403 快速换线路的预算：虎牙的 hs/tx 几条 CDN 会整条挂掉，撞上就别吃 backoff，
        # 直接重新取流（platforms.stream 内部有线路轮转）换下一条。用完预算才退避。
        line_tries = 3
        prefer_codec = self.settings.get('preferCodec') or 'avc'

        while not self.stopping:
            path, err_path = self._open_part_raw()
            cmd = self._ffmpeg_cmd(exe, url, headers, path)
            self.log('ffmpeg 拉流（%s）：%s', fmt, _short_url(url))
            erf = open(err_path, 'wb')
            try:
                proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL,
                                        stdout=subprocess.DEVNULL, stderr=erf)
            finally:
                erf.close()
            died, rc, tail = False, None, ''
            try:
                while not self.stopping:
                    rc = proc.poll()
                    if rc is not None:
                        died = True
                        break
                    self._tick_raw()
                    if self._elapsed_ms() >= self.part_seconds * 1000:
                        self.log('分P %d 到点（%.1f 秒），切下一段', self._part_index,
                                 self._elapsed_ms() / 1000.0)
                        break
                    time.sleep(0.5)
            finally:
                _stop_proc(proc)
                tail = _file_tail(err_path)
                try:
                    with open(err_path, 'rb') as _ef:
                        _raw = _ef.read()[-8192:]
                    tail = (tail + '\n' + _raw.decode('utf-8', 'replace'))[-8192:]
                except OSError:
                    pass
                self._close_part_raw()
                try:
                    os.remove(err_path)
                except OSError:
                    pass
            if not died:
                if self.stopping:
                    return
                line_tries = 3                 # 完整录到一段，重置换线路预算
                continue                       # 到点切段：下一轮重新开分P
            if self.stopping:
                return
            # 403 / 连不上：这条 CDN 挂了。立刻换线路重试，把刚建的空分P 撤掉，
            # 否则面板上会堆一串 0 字节分P，收尾时还会被当成「超短分P」过滤掉。
            if line_tries > 0 and ('403' in tail or 'Forbidden' in tail
                                   or 'Error opening input' in tail):
                line_tries -= 1
                self._discard_empty_part()
                try:
                    nxt = platforms.stream(self.platform, self.room_id, qn=self.qn,
                                           codec=prefer_codec, cookie=self.cookie)
                    self._cache_stream(nxt)
                    best = nxt
                    url = (nxt.get('url') or '').strip()
                    headers = nxt.get('headers') or {}
                    fmt = nxt.get('format') or 'auto'
                    self.log('403，换线路重试（剩 %d 次）：%s', line_tries, _short_url(url))
                    if url:
                        continue
                except Exception as e:
                    self.log('换线路失败：%s: %s', type(e).__name__, e)
            # ffmpeg 自己退了（断流 / 地址过期 / 格式不对）：抛出去让 run() 重连取新地址
            raise RuntimeError('ffmpeg 退出（rc=%s）：%s' % (rc, tail or '无输出'))

    def _ffmpeg_cmd(self, exe, url, headers, path):
        u = str(url or '').lower()
        http_like = u.startswith(('http://', 'https://'))
        cmd = [exe, '-hide_banner', '-nostdin', '-loglevel', 'warning',
               '-rw_timeout', '15000000']
        # -reconnect 系列和 -headers 都只存在于 http(s) 协议层。喂给 rtmp / file
        # 会直接「Option reconnect not found」rc=8 退出 —— rtmp 直连地址就是这么挂的，
        # 而且失败得毫无线索（ffmpeg 只说找不到选项，不说协议不支持）。
        if http_like:
            # 虎牙也保留 ffmpeg 内部重连：实测关掉（-reconnect 0）后虎牙连接
            # 极脆，每段 0.5 秒就断，125 秒录出 10 个 0 帧碎片，比时长虚高更糟。
            # 时长虚高交给收尾的 tsfix 压平时间轴处理。
            cmd += ['-reconnect', '1', '-reconnect_streamed', '1',
                    '-reconnect_delay_max', '5']
        if headers and http_like:
            blob = ''.join('%s: %s\r\n' % (k, v) for k, v in headers.items())
            cmd += ['-headers', blob]
        cmd += ['-i', url,
                '-map', '0:v:0?', '-map', '0:a:0?',
                # 只留一条视频 + 一条音频：字幕/弹幕/数据轨一律不进 mp4。
                # 虎牙等平台的流里偶尔混着位图字幕轨或 timecode 轨，带进 mp4 会让
                # 后续转码报「音画轨参数不一致」，-sn/-dn 显式踢掉最省事。
                '-sn', '-dn',
                '-c', 'copy', '-f', 'mpegts', '-flush_packets', '1', path]
        return cmd

    def _open_part_raw(self):
        """非 FLV 分P：只建登记 + 起 ffmpeg，容器内容由 ffmpeg 写。"""
        self._part_index += 1
        self._part_last_ts = -1
        self._part_closed = False
        path = os.path.join(self.raw_dir, 'part-%03d.flv' % self._part_index)
        self._part_started = time.time()
        self._raw_path = path
        self._raw_bytes = 0
        self._speed_t0 = time.time()
        self._speed_bytes = self._total_bytes
        self.status['state'] = 'recording'
        self.status['curPart'] = self._part_index
        self.status['parts'] = self._part_index
        self.session.add_part({
            'index': self._part_index,
            'file': path,
            'bytes': 0,
            'durationMs': 0,
            'status': 'recording',
            'startedAt': time.time(),
        })
        self.log('新分P %d 开始（ffmpeg）', self._part_index)
        return path, path + '.ffmpeg.log'

    def _tick_raw(self):
        if not self._raw_path:
            return
        try:
            size = os.path.getsize(self._raw_path)
        except OSError:
            size = self._raw_bytes
        self._raw_bytes = size
        self._total_bytes = self._raw_base + size
        now = time.time()
        self.status['lastDataAt'] = now
        dt = now - self._speed_t0
        if dt >= 3.0:
            db = self._total_bytes - self._speed_bytes
            self.status['bitrateKbps'] = int(db * 8 / 1024 / dt) if dt else 0
            self.status['curPartBytes'] = size
            self.status['curPartMs'] = self._elapsed_ms()
            self.session.update_part(self._part_index, {
                'bytes': size, 'durationMs': self._elapsed_ms()})
            self._speed_t0 = now
            self._speed_bytes = self._total_bytes

    def _close_part_raw(self):
        path, self._raw_path = self._raw_path, ''
        if not path or self._part_index <= 0:
            return
        try:
            nbytes = os.path.getsize(path)
        except OSError:
            nbytes = self._raw_bytes
        # 用真实文件大小落账：进度 tick 每 3 秒才刷一次，收尾时若直接沿用 tick 的
        # 旧值，面板上的总字节数会永远停在上一个 tick（短录制时差得尤其明显）。
        self._total_bytes = self._raw_base + nbytes
        self._raw_base = self._total_bytes
        self._raw_bytes = 0
        self._part_closed = True
        self.session.update_part(self._part_index, {
            'bytes': nbytes, 'durationMs': self._elapsed_ms(),
            'status': 'closed', 'endedAt': time.time()})
        self.log('分P %d 收尾（ffmpeg）：%.1f 秒 %.1f MB', self._part_index,
                 self._elapsed_ms() / 1000.0, nbytes / 1024.0 / 1024.0)

    def _discard_empty_part(self):
        """撤掉刚建但没录进内容的空分P（403 换线路重试专用）。

        _open_part_raw 已经把分P 登记进 meta.json 并占了个序号，换线路重试时
        这段什么也没录到；不撤掉的话，面板和队列里会堆一串 0 字节分P。
        """
        idx = self._part_index
        path, self._raw_path = self._raw_path, ''
        # 403 残片：ffmpeg 可能已经吐了几百 KB 的垃圾（不是有效 GOP），一律删掉。
        # 只有明显像正经内容（> 8MB）才留着，免得误删。
        try:
            if path and os.path.exists(path):
                if os.path.getsize(path) < 8 * 1024 * 1024:
                    os.remove(path)
                else:
                    self.log('换线路：分P%d 已有 %.1f MB 内容，保留',
                             idx, os.path.getsize(path) / 1024.0 / 1024.0)
        except OSError:
            pass
        try:
            parts = self.session.data.get('parts') or []
            self.session.data['parts'] = [p for p in parts if p.get('index') != idx]
            self.session.save()
        except Exception:
            pass
        self._part_closed = True   # 序号不回退：下一轮 _open_part_raw 自然用 idx+1

    def _speed_tick(self):
        now = time.time()
        dt = now - self._speed_t0
        if dt >= 3.0:
            db = self._total_bytes - self._speed_bytes
            self.status['bitrateKbps'] = int(db * 8 / 1024 / dt) if dt else 0
            cur = self._sink.bytes if self._sink else 0
            ms = self._elapsed_ms()
            self.status['curPartBytes'] = cur
            self.status['curPartMs'] = ms
            self.session.update_part(self._part_index, {'bytes': cur, 'durationMs': ms})
            self._speed_t0 = now
            self._speed_bytes = self._total_bytes

    # ------------------------------------------------------------ 分P 生命周期

    def _open_part(self, header, resume=False):
        if not resume:
            self._part_index += 1
            self._part_last_ts = -1
        self._part_closed = False
        path = os.path.join(self.raw_dir, 'part-%03d.flv' % self._part_index)
        resume_ts = self._part_last_ts if (resume and self._part_last_ts >= 0) else None
        self._sink = FlvSink(path, header=header, resume_ts=resume_ts)
        if not resume:
            self._part_started = time.time()
            # 新分P：先把编解码头补上（part2 起没有 stream 开头的 sequence header）
            for kind in ('video', 'audio'):
                blob = self._seq.get(kind)
                if blob:
                    self._sink.write_tag(
                        TAG_VIDEO if kind == 'video' else TAG_AUDIO,
                        len(blob), 0, 0, 0, blob, set_base=False)
        self._speed_t0 = time.time()
        self._speed_bytes = self._total_bytes
        self.status['state'] = 'recording'
        self.status['curPart'] = self._part_index
        self.status['parts'] = self._part_index
        self.session.add_part({
            'index': self._part_index,
            'file': path,
            'bytes': 0,
            'durationMs': 0,
            'status': 'recording',
            'startedAt': time.time(),
        })
        if resume_ts is not None:
            self.log('分P %d 续写（上一段已有 %.1f 秒）', self._part_index, resume_ts / 1000.0)
        else:
            self.log('新分P %d 开始', self._part_index)

    def _close_part_handle(self):
        """连接结束：只关文件句柄，分P 仍算「录制中」（等重连续写或最终收尾）。"""
        sink, self._sink = self._sink, None
        if sink is not None:
            nbytes = sink.bytes          # 必须先取字节数：close() 之后 tell() 会抛
            elapsed = self._elapsed_ms()
            self._part_last_ts = sink.last_ts
            sink.close()
            self.session.update_part(self._part_index, {
                'bytes': nbytes, 'durationMs': elapsed})

    def _close_part(self, closed=False):
        self._close_part_handle()
        if self._part_index <= 0:
            return
        if closed:
            self._part_closed = True
        self.session.update_part(self._part_index, {
            'status': 'closed' if closed else 'recording',
            'endedAt': time.time(),
        })
        if closed:
            # 收尾瞬间把原始文件的实际存在性记下来。偶数分P 反复丢失（finalize 时
            # 文件已经不在了），有了这行日志就能确定它是在「切段前就没了」还是
            # 「切段之后被谁删了」—— 两者排查方向完全不同。
            try:
                p = next((x for x in self.session.parts()
                          if int(x.get('index') or 0) == self._part_index), {})
                src = p.get('file') or ''
                ok = bool(src) and os.path.exists(src)
                self.log('分P %d 收尾：%.1f 秒，原始文件%s（%s）',
                         self._part_index, self._elapsed_ms() / 1000.0,
                         '存在' if ok else '已消失',
                         fmt_size(os.path.getsize(src)) if ok else 'N/A')
            except Exception:
                self.log('分P %d 收尾：%.1f 秒', self._part_index, self._elapsed_ms() / 1000.0)
