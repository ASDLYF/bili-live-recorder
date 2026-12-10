# -*- coding: utf-8 -*-
"""状态存储：settings / ups / sessions / queue。

目录约定（workRoot 由插件配置决定，默认与后端同级的 _bili_live_work）：

  workRoot/
    settings.json              全局设置
    ups.json                   监控的 UP 主
    daemon.json                守护进程心跳
    queue.json                 待发布队列
    uploads/<id>.json          每条投稿任务的上传进度
    sessions/<sessionId>/
        meta.json              录制元信息 + 分P 列表
        raw/part-001.flv       原始 FLV（转 mp4 后可删）
        part-001.mp4           投稿用成品
        cover.jpg              自动封面
        danmaku.jsonl          弹幕原始记录
        danmaku.xml / danmaku.ass
        run.log
"""
import contextlib
import json
import os
import threading
import time

from .util import ensure_dir, now, pid_alive, read_json, write_json

try:
    import fcntl        # macOS / Linux：跨进程的排他文件锁
except Exception:       # Windows 没有 fcntl，退化成只靠线程锁（同机多进程仍会打架）
    fcntl = None

DEFAULT_SETTINGS = {
    # 监控
    'pollSeconds': 30,             # 开播轮询间隔
    'maxQn': 10000,                # 取流清晰度上限（10000=原画，20000=4K）
    'preferCodec': 'avc',          # avc=兼容性最好（推荐）/ hevc=仅在需要 4K 时用
    'partSeconds': 7200,           # 每 2 小时一个分P
    # 下播判定：连续 N 次取不到流才算真的下播（单次失败只记日志）。
    # 直播平台的 playurl 偶尔会单次回 live_status=0 / 空地址，一次就收工会把一场
    # 直播切成两段，还会让 fans 看到「刚开播就结束」的碎片录播。
    'offlineHits': 3,              # 连续几次拿不到流才判定下播
    'offlineCheckSec': 10,         # 每次判定之间的间隔（秒）
    # 录制后处理
    'recordRoot': '',              # 录制目录；留空 = workRoot/sessions
    'danmaku': True,               # 录弹幕
    'makeCover': True,             # 抽帧做封面
    'keepRawFlv': False,           # 转 mp4 后是否保留 FLV
    'minFreeGb': 8,                # 磁盘剩余低于此值停止录制
    'keepAwake': True,             # 录制期间用 caffeinate 阻止 macOS 休眠
    'huyaQuality': '',             # 虎牙录完降档：''=原画 / 1080p / 720p / 480p
    # 发布默认值（参考 B 站投稿选项）
    'titleTemplate': '【录播】{date} {uname} {title}',
    'descTemplate': ('{uname} 的直播录播（{date}）。\n'
                     '直播间：{roomUrl}\n'
                     '本录播由 DSH「直播小助手」自动录制。'),
    'tid': 21,                     # 分区：21=日常
    'tidName': '日常',
    'tags': ['录播', '{uname}'],
    'copyright': 1,                # 1 原创 / 2 转载
    'source': '',
    'visibility': 'private',       # private=仅自己可见 / public=公开 / scheduled=定时
    'dynamic': '',                 # 发布同时带一条动态，空=不带动
    'noReprint': 1,                # 禁止转载
    'openElec': 1,                 # 允许充电
    'closeDanmaku': 0,             # 关闭弹幕
    'closeReply': 0,               # 关闭评论
    'dtime': 0,                    # 定时发布时间戳（visibility=scheduled 时）
    'autoPublish': False,          # True = 录完直接投（默认走人工确认）
    'deleteLocalAfterPublish': True,
    'deleteSessionAfterPublish': True,   # 连会话目录（封面/弹幕/meta）一起删
    'rollingPublish': True,        # 长直播满一个分P 就立刻投稿+删本地，不等下播
    'deleteWaitReview': True,            # 等审核通过再删；被驳回就不删
    'reviewWaitSeconds': 900,            # 等审核最多多久（超时先不删）
    'publishConcurrency': 1,
    # 失败重投 / 频率退避（B 站「提交稿件」是账号级限流，21070 就是它）
    'publishRetrySeconds': 90,     # 扫队列里 pending/failed 的间隔
    'publishCooldownBase': 60,     # 撞 21070 后第一次冷却多少秒，之后每次翻倍
    'publishCooldownMax': 1800,    # 冷却上限（30 分钟），再撞也不会超过它
    'publishRetryGroups': 3,       # 每轮最多投几组（一份稿件=一组），避免一口气撞满
    # 发布目标：bili = 投稿 B 站 / quark = 上传夸克网盘
    'publishTarget': 'quark',
    'quarkDirPath': '',            # 夸克目标目录（/ 分隔，不存在会自动创建）
    'quarkDirName': '',            # 仅用于前端回显
    # 每个 UP 主的目标 B 站合集：{"<mid>": {"id": 9135411, "title": "路演"}}
    'seasonMap': {},
}


def settings_path(work_root):
    return os.path.join(work_root, 'settings.json')


def load_settings(work_root):
    s = dict(DEFAULT_SETTINGS)
    s.update(read_json(settings_path(work_root), {}) or {})
    return s


def save_settings(work_root, patch):
    cur = load_settings(work_root)
    for k, v in (patch or {}).items():
        if k in DEFAULT_SETTINGS:
            cur[k] = v
    write_json(settings_path(work_root), cur)
    return cur


class Store:
    """一个 workRoot 下的所有状态。线程安全（写操作加锁 + 原子替换）。"""

    def __init__(self, work_root, log=None):
        self.root = os.path.abspath(work_root)
        ensure_dir(self.root)
        self.log = log
        self._lock = threading.RLock()
        self.settings = load_settings(self.root)

    # ------------------------------------------------------------ settings

    def reload_settings(self):
        self.settings = load_settings(self.root)
        return self.settings

    def update_settings(self, patch):
        with self._lock:
            self.settings = save_settings(self.root, patch)
        return self.settings

    def with_cookie(self, cookie):
        s = dict(self.settings)
        s['_cookie'] = cookie or ''
        return s

    # ------------------------------------------------------------ ups

    def ups(self):
        return read_json(os.path.join(self.root, 'ups.json'), {'items': []}) or {'items': []}

    def save_ups(self, data):
        with self._lock:
            write_json(os.path.join(self.root, 'ups.json'), data)

    def find_up(self, mid):
        for up in self.ups().get('items') or []:
            if str(up.get('mid')) == str(mid):
                return up
        return None

    def upsert_up(self, up):
        with self._lock:
            data = self.ups()
            items = data.setdefault('items', [])
            for i, cur in enumerate(items):
                if str(cur.get('mid')) == str(up.get('mid')):
                    items[i] = {**cur, **up}
                    break
            else:
                items.append(up)
            write_json(os.path.join(self.root, 'ups.json'), data)
            return up

    def remove_up(self, mid):
        with self._lock:
            data = self.ups()
            data['items'] = [u for u in data.get('items') or [] if str(u.get('mid')) != str(mid)]
            write_json(os.path.join(self.root, 'ups.json'), data)

    # ------------------------------------------------------------ sessions

    def sessions_root(self):
        base = self.settings.get('recordRoot') or ''
        return base if base else os.path.join(self.root, 'sessions')

    def session_dir(self, session_id):
        return os.path.join(self.sessions_root(), session_id)

    def new_session(self, mid, meta):
        sid = '%s_%s' % (mid, time.strftime('%Y%m%d_%H%M%S'))
        d = self.session_dir(sid)
        ensure_dir(d)
        sess = Session(self, sid, d)
        sess.data = {
            'id': sid, 'mid': str(mid), 'createdAt': now(),
            'status': 'recording', **meta,
            'parts': [], 'danmaku': 0, 'cover': '', 'finalized': [],
        }
        sess.save()
        return sess

    def load_session(self, session_id):
        d = self.session_dir(session_id)
        if not os.path.isdir(d):
            return None
        sess = Session(self, session_id, d)
        sess.load()
        return sess

    def list_sessions(self, limit=100):
        root = self.sessions_root()
        out = []
        if not os.path.isdir(root):
            return out
        names = sorted(os.listdir(root), reverse=True)
        for name in names[:limit]:
            d = os.path.join(root, name)
            if not os.path.isdir(d):
                continue
            meta = read_json(os.path.join(d, 'meta.json'), None)
            if meta:
                out.append(meta)
        return out

    # ------------------------------------------------------------ queue

    def queue(self):
        """读队列。

        **绝不能**用 read_json 的默认值兜底：读失败返回 {'items': []} 之后，
        queue_update/queue_add 会把这个空对象原样写回文件 —— 一次读错误就把整个
        队列清空了（丢更新 + 空态覆盖，审计里真出现过 28 条一次性消失）。
        所以这里读失败先退到 .bak，实在没有才返回空队列，并且「读失败」要让
        调用方知道 —— 写操作靠 _queue_writable() 判断要不要动手。
        """
        path = os.path.join(self.root, 'queue.json')
        try:
            with open(path, encoding='utf-8') as f:
                data = json.load(f)
            if isinstance(data, dict) and isinstance(data.get('items'), list):
                return data
        except FileNotFoundError:
            return {'items': []}
        except Exception:
            pass
        bak = read_json(path + '.bak', None)
        if isinstance(bak, dict) and isinstance(bak.get('items'), list):
            return bak
        return {'items': []}

    @contextlib.contextmanager
    def queue_lock(self):
        """队列的跨进程排他锁。

        daemon 和命令行/面板是**两个进程**，都在做「读 queue.json → 改一条 → 写回」，
        没有锁时两次改动会互相覆盖（后写的赢），面板删条目和 daemon 记上传进度
        撞在一起时尤其容易丢。flock 是 OS 级锁，比自旋标记文件稳。
        没有 fcntl 的平台自动退化成「只在进程内串行」，行为跟改之前一致。
        """
        path = os.path.join(self.root, 'queue.lock')
        handle = None
        try:
            handle = open(path, 'a+')
        except Exception:
            handle = None
        try:
            if handle is not None and fcntl is not None:
                try:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
                except Exception:
                    pass
            yield
        finally:
            if handle is not None:
                try:
                    if fcntl is not None:
                        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
                except Exception:
                    pass
                try:
                    handle.close()
                except Exception:
                    pass

    def save_queue(self, data):
        with self._lock:
            with self.queue_lock():
                write_json(os.path.join(self.root, 'queue.json'), data)

    def queue_add(self, items):
        with self._lock:
            with self.queue_lock():
                data = self.queue()
                seq = data.get('seq') or 0
                added = []
                for it in items:
                    seq += 1
                    it = dict(it)
                    it['id'] = 'p%05d' % seq
                    it.setdefault('status', 'pending')
                    it.setdefault('createdAt', now())
                    data['items'].append(it)
                    added.append(it)
                data['seq'] = seq
                write_json(os.path.join(self.root, 'queue.json'), data)
                return added

    def queue_update(self, item_id, patch):
        with self._lock:
            with self.queue_lock():
                data = self.queue()
                hit = None
                for it in data.get('items') or []:
                    if it.get('id') == item_id:
                        it.update(patch)
                        hit = it
                        break
                write_json(os.path.join(self.root, 'queue.json'), data)
                return hit

    def queue_items(self, statuses=None):
        items = self.queue().get('items') or []
        if statuses:
            items = [i for i in items if i.get('status') in statuses]
        return items

    # ------------------------------------------------------------ uploads

    def upload_path(self, item_id):
        d = ensure_dir(os.path.join(self.root, 'uploads'))
        return os.path.join(d, '%s.json' % item_id)

    def upload_status(self, item_id):
        return read_json(self.upload_path(item_id), {}) or {}

    def set_upload_status(self, item_id, payload):
        with self._lock:
            cur = self.upload_status(item_id)
            cur.update(payload)
            cur['updatedAt'] = now()
            write_json(self.upload_path(item_id), cur)
            return cur

    # ------------------------------------------------------------ 投稿互斥锁

    def publish_lock_path(self):
        return os.path.join(self.root, 'publish.lock')

    # 投稿锁的年龄上限：持有者 pid 还活着（甚至是自己）但锁超过这么久没动过，
    # 就按僵尸锁回收。单条稿件上传 + 提交正常在 10 分钟内，20 分钟足够富余。
    STALE_LOCK_SEC = 1200

    def acquire_publish_lock(self):
        """跨进程的「正在投稿」锁。

        daemon 里三个 worker（rolling / catchup / retry）之间已经有线程锁，
        但用户在面板上点「重试」、或者命令行 `queue publish` 是**另一个进程**：
        两边同时提交稿件只会把 B 站的频率限制越撞越严（21070 的冷却窗口会被叠长）。
        所以真正的互斥放在这条链路的入口 publish.publish_items 里。

        判活用 pid_alive：进程被强杀留下的锁文件不该把投稿永久堵死；
        只要原来的进程还活着就不夺锁，不管它跑了多久（大文件上传可能要几十分钟）。
        """
        path = self.publish_lock_path()
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_RDWR)
            os.write(fd, str(os.getpid()).encode())
            os.close(fd)
            return True
        except FileExistsError:
            holder = 0
            try:
                with open(path, encoding='utf-8') as f:
                    holder = int(f.read().strip() or 0)
            except Exception:
                holder = 0
            # 自己已经持有：不再返回成功，否则两次 release 会把锁提前释放掉，
            # 后面的投稿就裸奔了（daemon 里有线程锁兜着，但这里也要自洽）
            if holder and holder == os.getpid():
                # 同一个 pid 还拿着锁：正常情况只可能是「本进程此刻真在投」。
                # 但上传线程要是卡在 SSL 读（B 站 CDN 几十秒不响应、socket 又没超时），
                # 这把锁会一直不释放，daemon 里所有投稿从此静默跳过 —— 2026-10-29 就是这么
                # 堆了 9 条稿件。所以给锁加年龄上限：超过 STALE_LOCK_SEC 就当僵尸回收。
                try:
                    age = time.time() - os.stat(path).st_mtime
                except Exception:
                    age = 0
                if age < self.STALE_LOCK_SEC:
                    return False
                # 落到这里 = 僵尸锁，往下走「清掉重来」
                try:
                    os.remove(path)
                    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_RDWR)
                    os.write(fd, str(os.getpid()).encode())
                    os.close(fd)
                    return True
                except Exception:
                    return False
            if holder and pid_alive(holder):
                return False
            # 持有者已经死了（或文件是空的）：这是残留锁，清掉重来
            try:
                os.remove(path)
                fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_RDWR)
                os.write(fd, str(os.getpid()).encode())
                os.close(fd)
                return True
            except Exception:
                return False
        except Exception:
            # 锁文件本身开不出来（权限/磁盘）：宁可放行也不要卡住投稿
            return True

    def release_publish_lock(self):
        path = self.publish_lock_path()
        try:
            if not os.path.exists(path):
                return
            holder = 0
            try:
                with open(path, encoding='utf-8') as f:
                    holder = int(f.read().strip() or 0)
            except Exception:
                holder = 0
            # 只删自己写的锁：别把别人（另一个进程）的锁当成自己的删掉。
            # 读到空文件（对方刚 O_EXCL 建好还没写 pid）时也不能删，宁可留下，
            # 下次 acquire 会因为「持有者 pid=0 不存活」自己清掉。
            if holder == os.getpid():
                os.remove(path)
        except Exception:
            pass

    # ------------------------------------------------------------ daemon

    def daemon_path(self):
        return os.path.join(self.root, 'daemon.json')

    def daemon_state(self):
        return read_json(self.daemon_path(), {}) or {}

    def set_daemon_state(self, payload):
        with self._lock:
            cur = self.daemon_state()
            cur.update(payload)
            cur['updatedAt'] = now()
            write_json(self.daemon_path(), cur)
            return cur


class Session:
    """一次直播（一个目录）。分P 列表写进 meta.json，随时可读。"""

    def __init__(self, store, sid, directory):
        self.store = store
        self.id = sid
        self.dir = directory
        self.data = {}
        self._lock = threading.RLock()

    def load(self):
        self.data = read_json(os.path.join(self.dir, 'meta.json'), {}) or {}

    def save(self):
        with self._lock:
            write_json(os.path.join(self.dir, 'meta.json'), self.data)

    def update(self, patch):
        with self._lock:
            self.data.update(patch)
            write_json(os.path.join(self.dir, 'meta.json'), self.data)
            return self.data

    def parts(self):
        return self.data.get('parts') or []

    def add_part(self, part):
        with self._lock:
            parts = self.data.setdefault('parts', [])
            for i, p in enumerate(parts):
                if p.get('index') == part.get('index'):
                    parts[i] = {**p, **part}
                    break
            else:
                parts.append(part)
            write_json(os.path.join(self.dir, 'meta.json'), self.data)
        return part

    def update_part(self, index, patch):
        with self._lock:
            for p in self.data.setdefault('parts', []):
                if p.get('index') == index:
                    p.update(patch)
                    write_json(os.path.join(self.dir, 'meta.json'), self.data)
                    return p
        return None

    @property
    def room_id(self):
        """直播间号。

        bili / huya / douyin 是数字房间号；custom（直连 m3u8/flv/rtmp 地址）和
        wx（视频号 liveId）存的是字符串，一律原样返回 —— 强转 int 会直接抛
        ValueError，把整个录制线程打死在启动前。
        """
        v = self.data.get('roomId')
        if isinstance(v, str):
            v = v.strip()
            return int(v) if v.isdigit() else v
        return int(v or 0)

    def log_path(self):
        return os.path.join(self.dir, 'run.log')
