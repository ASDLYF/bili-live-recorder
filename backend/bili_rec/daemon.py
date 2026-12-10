# -*- coding: utf-8 -*-
"""录播守护进程：轮询开播 → 抓流 + 录弹幕 → 下播收尾 → 进待发布队列。

一个进程管所有 UP 主，状态全部落盘（daemon.json / sessions/*/meta.json / queue.json），
所以插件重启、DSH 重启都不影响已录内容；进程活着就能继续录。
"""
import json
import os
import shutil
import signal
import subprocess
import threading
import time

from . import capture as cap
from . import danmaku as dm
from . import finalize as fin
from . import live, platforms, publish
from . import __version__
from .store import Store
from .util import fmt_size, iso, now, read_json, write_json, Log, pid_alive as _pid_alive


def disk_free_gb(path):
    try:
        return shutil.disk_usage(path).free / (1024.0 ** 3)
    except Exception:
        return 999.0


def room_key(platform, value):
    """把 ups.json 里的 roomId 归一成「能直接传给 platforms.*」的房间号。

    bili / huya / douyin 是数字直播间号；custom（直连 m3u8/flv/rtmp 完整地址）和
    wx（视频号 liveId）存的是字符串。以前这里无条件 int()，只要监控列表里有一条
    custom/wx，整个轮询就会在 int() 上抛 ValueError 被主循环 catch 掉 ——
    表现为「所有主播都不再开播检测」，录制链路等于没接通。
    """
    if platform in (platforms.CUSTOM, platforms.WX):
        return str(value or '').strip()
    if isinstance(value, str):
        value = value.strip()
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


class Daemon:
    # 撞 21070（投稿频率过快）后的全局冷却：第一次 60 秒，之后每次翻倍，封顶 30 分钟。
    # 这个状态必须是 daemon 级的，不能每个 worker 各算各的 —— B 站限的是**账号**，
    # rolling 和 retry 分开退避等于两边轮流去撞同一堵墙，只会把窗口越撞越长。
    PUB_COOLDOWN_BASE = 60
    PUB_COOLDOWN_MAX = 1800
    # 组与组之间的最小间隔：B 站要求投稿间隔 > 30 秒，一口气连投必撞 21070
    PUB_GROUP_GAP = 40

    def __init__(self, work_root, cookie='', log_path=''):
        self.work_root = os.path.abspath(work_root)
        self.log_path = log_path or os.path.join(self.work_root, 'daemon.log')
        self.log = Log(self.log_path)
        self.store = Store(self.work_root, log=self.log)
        self.cookie = cookie
        self.recorders = {}       # mid -> ctx
        self.finalizers = []      # 正在收尾的线程
        self._offline_hits = {}   # mid -> 连续「未开播」次数（防抖：避免掉线抖动切成两段）
        self._cooldown = {}       # mid -> 冷却到期时间（空转一次后别立刻重试）
        self._stop = threading.Event()
        # ---- 投稿节流（rolling / catchup / retry 三个 worker 共用）----
        self._pub_lock = threading.Lock()   # 同一时刻只允许一个 worker 投
        self._pub_cool_until = 0.0          # 全局冷却到期时间（限流期间谁都不许投）
        self._pub_streak = 0                # 连续被限流的次数，指数退避的指数就是它
        self._retry_now = threading.Event()  # 让补投 worker 立刻跑一轮（启动补投用）
        self.started = now()
        self.events_path = os.path.join(self.work_root, 'events.jsonl')
        self.control_path = os.path.join(self.work_root, 'control.json')

    # ------------------------------------------------------------ 事件

    def event(self, kind, text, extra=None):
        rec = {'at': now(), 'time': iso(), 'kind': kind, 'text': text}
        if extra:
            rec.update(extra)
        try:
            with open(self.events_path, 'a', encoding='utf-8') as f:
                f.write(json.dumps(rec, ensure_ascii=False) + '\n')
        except Exception:
            pass
        self.log('[事件] %s：%s', kind, text)

    # ------------------------------------------------------------ 主循环

    def run(self):
        if not self._acquire():
            self.log('已有录播守护进程在跑，退出')
            return 2
        self.log('录播守护进程启动 v%s，工作目录 %s', __version__, self.work_root)
        self.event('daemon-start', '录播守护进程启动')
        try:
            self._recover_orphans()
        except Exception:
            self.log.exc('恢复残留会话失败（继续运行）')
        settings = self.store.reload_settings()
        # 重启不该等于「冷却清零」：队列里刚被 21070 打回来的条目说明限流窗口还在
        try:
            self._restore_publish_cooldown()
        except Exception:
            self.log.exc('恢复投稿冷却失败（继续运行）')
        # 长直播滚动投稿：满 partSeconds 切出来的分P 不等下播，当场投出去再删本地
        rolling = threading.Thread(target=self._rolling_worker, name='rolling', daemon=True)
        rolling.start()
        # 补投 worker：队列里 pending / 可重试 failed 的兜底，90 秒一轮
        threading.Thread(target=self._queue_retry_worker, name='retry',
                         daemon=True).start()
        threading.Thread(target=self._catchup_publish, name='catchup', daemon=True).start()
        last_poll = 0.0
        try:
            while not self._stop.is_set():
                try:
                    settings = self.store.reload_settings()
                    self._handle_control()
                    if time.time() - last_poll >= max(10, int(settings.get('pollSeconds') or 30)):
                        last_poll = time.time()
                        self._poll_all(settings)
                    self._reap()
                    self._reconcile()
                    self._heartbeat(settings)
                except Exception:
                    self.log.exc('主循环异常（继续运行）')
                for _ in range(10):
                    if self._stop.is_set():
                        break
                    time.sleep(0.5)
        finally:
            self._shutdown()
        return 0

    def stop(self):
        self._stop.set()
        # 叫醒可能正在等 90 秒的补投 worker，别让它拖到收尾之后
        self._retry_now.set()

    def _acquire(self):
        """单实例锁：daemon.json 可能被手动杀进程弄脏，所以再用 O_EXCL 锁文件兜一层。"""
        lock = os.path.join(self.work_root, 'daemon.lock')
        try:
            fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_RDWR)
            os.write(fd, str(os.getpid()).encode())
            os.close(fd)
            self._lock_path = lock
        except FileExistsError:
            other = 0
            try:
                with open(lock, encoding='utf-8') as f:
                    other = int(f.read().strip() or 0)
            except Exception:
                other = 0
            if other and other != os.getpid() and _pid_alive(other):
                self.log('另一个守护进程（PID %s）已在运行，退出', other)
                return False
            try:
                os.remove(lock)
                fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_RDWR)
                os.write(fd, str(os.getpid()).encode())
                os.close(fd)
                self._lock_path = lock
            except Exception as e:
                self.log('拿不到单实例锁：%s', e)
                return False
        state = self.store.daemon_state()
        pid = state.get('pid')
        if pid and pid != os.getpid() and _pid_alive(pid):
            self.log('daemon.json 里记录的 PID %s 仍存活，退出（避免双开）', pid)
            self._release_lock()
            return False
        self.store.set_daemon_state({'pid': os.getpid(), 'startedAt': now(),
                                     'version': __version__, 'stale': False})
        try:
            signal.signal(signal.SIGTERM, lambda *a: self.stop())
            signal.signal(signal.SIGINT, lambda *a: self.stop())
        except Exception:
            pass
        return True

    def _release_lock(self):
        try:
            if getattr(self, '_lock_path', ''):
                os.remove(self._lock_path)
                self._lock_path = ''
        except Exception:
            pass

    # ------------------------------------------------------------ 控制文件

    def _handle_control(self):
        ctrl = read_json(self.control_path, None)
        if not ctrl:
            return
        reqs = ctrl.get('requests') or []
        keep = []
        for r in reqs:
            action = r.get('action')
            mid = str(r.get('mid') or '')
            if action == 'start' and mid:
                up = self.store.find_up(mid) or {'mid': mid}
                self._start_recording(up, self.store.reload_settings(), manual=True)
            elif action == 'stop' and mid:
                self._stop_recording(mid, reason='手动停止')
            elif action == 'reload':
                pass
            elif action == 'quit':
                self.log('收到退出请求')
                self._stop.set()
            else:
                keep.append(r)
        write_json(self.control_path, {'requests': keep})

    # ------------------------------------------------------------ 轮询开播

    def _poll_all(self, settings):
        data = self.store.ups()
        ups = [u for u in (data.get('items') or []) if u.get('enabled', True)]
        free = disk_free_gb(self.work_root)
        low_disk = free < float(settings.get('minFreeGb') or 8)
        for up in ups:
            mid = str(up.get('mid') or '')
            if not mid:
                continue
            plat = up.get('platform') or platforms.BILI
            ctx = self.recorders.get(mid)
            # 注意：custom / wx 的 roomId 是字符串（地址 / liveId），不能 int()
            room_id = room_key(plat, up.get('roomId'))
            info = None
            try:
                # B站老数据可能只有 UID 没有房间号，先补一次
                if not room_id and plat == platforms.BILI:
                    it = live.room_of_mid(mid, cookie=self.cookie)
                    if it:
                        self.store.upsert_up({**up, 'roomId': it['roomId']})
                        room_id = room_key(plat, it['roomId'])
                if room_id:
                    info = platforms.room_info(plat, room_id, cookie=self.cookie)
            except Exception as e:
                self.log('轮询 %s(%s) 失败：%s', mid, platforms.label(plat), e)
                continue
            if not info:
                continue
            up_state = {
                'mid': mid, 'platform': plat, 'roomId': room_id, 'live': bool(info.get('live')),
                'title': info.get('title') or '', 'cover': info.get('cover') or '',
                'online': info.get('online') or 0,
                'checkedAt': now(),
            }
            if info.get('uname'):
                up_state['uname'] = info['uname']
            if info.get('face'):
                up_state['face'] = info['face']
            self.store.upsert_up({**up, **up_state})
            if info.get('live'):
                self._offline_hits.pop(mid, None)
                until = self._cooldown.get(mid, 0)
                if until and now() < until:
                    if not up.get('_coolLogged') or (now() - until) > -540:
                        self.log('%s 开播了，但上次空转已冷却到 %s，先跳过', mid, iso(until))
                    continue
                if not ctx and not low_disk:
                    self._start_recording({**up, **up_state}, settings)
                elif low_disk:
                    self.log('磁盘剩余 %.1fGB 低于阈值，不开始录制', free)
            else:
                if ctx and not ctx.get('stopping'):
                    # 「这一轮判未开播」也别立刻收工：接口抖一下就把一场直播切成两段。
                    # 次数跟 capture 层保持一致（settings.offlineHits，默认 3），
                    # 下限 2——设成 1 等于取消防抖。
                    hits = self._offline_hits.get(mid, 0) + 1
                    self._offline_hits[mid] = hits
                    need = max(2, int(settings.get('offlineHits') or 3))
                    if hits >= need:
                        self._stop_recording(mid, reason='直播已结束')
                    else:
                        self.log('%s 判未开播（第 %d/%d 次），继续观察', mid, hits, need)

        # 被移除 / 被暂停的 UP 主：录制线程不会自己停，这里主动收尾。
        # 否则 remove 之后进程还在往 flv 里写，直到手动 stop 或磁盘写满。
        watched = {str(u.get('mid') or '') for u in ups}
        for mid in list(self.recorders.keys()):
            if str(mid) in watched:
                continue
            ctx = self.recorders.get(mid)
            if ctx and not ctx.get('stopping'):
                self.log('UP %s 已不在监控列表，停止录制', mid)
                self._stop_recording(mid, reason='已从监控列表移除')

    # ------------------------------------------------------------ 录制生命周期

    def _start_recording(self, up, settings, manual=False):
        mid = str(up.get('mid') or '')
        plat = up.get('platform') or platforms.BILI
        room_id = room_key(plat, up.get('roomId'))
        if not room_id and plat == platforms.BILI:
            try:
                info = live.room_of_mid(mid, cookie=self.cookie)
                room_id = room_key(plat, (info or {}).get('roomId'))
            except Exception as e:
                self.log('拿不到直播间：%s', e)
        if not room_id:
            self.event('error', 'UP %s(%s) 没有可用的直播间号' % (mid, platforms.label(plat)))
            return None
        if mid in self.recorders:
            return self.recorders[mid]
        info = {}
        try:
            info = platforms.room_info(plat, room_id, cookie=self.cookie)
        except Exception:
            info = up or {}
        sess = self.store.new_session(mid, {
            'mid': mid,
            'platform': plat,
            'uname': up.get('uname') or info.get('uname') or ('UP%s' % mid),
            'roomId': room_id,
            'title': info.get('title') or up.get('title') or '',
            'liveStart': info.get('liveTime') or 0,
            'recStart': now(),
            'manual': bool(manual),
            'host': self.work_root,
        })
        s = self.store.with_cookie(self.cookie)
        # 每个 UP 主可以单独设画质：maxQn=0/未设 = 自动取该主播当前最高档
        if up.get('maxQn') not in (None, ''):
            s['maxQn'] = int(up.get('maxQn') or 0)
        if up.get('preferCodec'):
            s['preferCodec'] = up.get('preferCodec')
        dan = None
        # 弹幕抓取目前只有 B站 实现（虎牙是 tars 私有协议，暂不接）
        if plat == platforms.BILI and self.store.settings.get('danmaku'):
            dan = dm.DanmakuRecorder(sess, room_id, self.cookie, Log(sess.log_path()), t0=sess.data['recStart'])
        recorder = cap.Capture(sess, s, Log(sess.log_path()), danmaku=dan, platform=plat)
        thread = threading.Thread(target=self._record_worker, args=(mid, sess, recorder),
                                  name='rec-%s' % mid, daemon=True)
        self.recorders[mid] = {'session': sess, 'capture': recorder, 'thread': thread,
                               'danmaku': dan, 'stopping': False, 'startedAt': now()}
        thread.start()
        if s.get('keepAwake', True) and settings.get('keepAwake', True):
            self._keep_awake(True)
        self.event('live-start', '%s 开播，开始录制：%s' % (
            sess.data.get('uname'), sess.data.get('title') or ''), {'mid': mid, 'sessionId': sess.id})
        return sess

    def _record_worker(self, mid, sess, recorder):
        try:
            recorder.run()
        except Exception:
            self.log.exc('录制线程异常 mid=%s' % mid)
            sess.update({'status': 'error', 'error': '录制线程异常'})
        finally:
            self.log('录制线程结束 mid=%s', mid)

    def _stop_recording(self, mid, reason=''):
        ctx = self.recorders.get(mid)
        if not ctx or ctx.get('stopping'):
            return
        ctx['stopping'] = True
        ctx['stopReason'] = reason
        ctx['capture'].request_stop()
        self.event('live-stop', '停止录制（%s）：%s' % (
            reason, ctx['session'].data.get('uname')), {'mid': mid,
                                                         'sessionId': ctx['session'].id})

    # ------------------------------------------------------------ 防休眠（macOS）

    def _keep_awake(self, on):
        """录制期间用 caffeinate 顶住休眠 —— 这台 mac 一睡，直播流就断了。"""
        if not hasattr(self, '_caff'):
            self._caff = None
        p = self._caff
        if on:
            if p is not None and p.poll() is None:
                return
            if not shutil.which('caffeinate'):
                return
            try:
                self._caff = subprocess.Popen(
                    ['caffeinate', '-i', '-m', '-s'],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    stdin=subprocess.DEVNULL)
                self.log('录制中，已开启防休眠（caffeinate pid %s）', self._caff.pid)
            except Exception:
                self._caff = None
                self.log.exc('开启防休眠失败（不影响录制）')
        else:
            if p is not None and p.poll() is None:
                try:
                    p.terminate()
                    self.log('已关闭防休眠')
                except Exception:
                    pass
            self._caff = None

    def _reap(self):
        """收割已结束的录制线程 → 收尾（单独线程，转码不阻塞轮询）。"""
        for mid, ctx in list(self.recorders.items()):
            th = ctx.get('thread')
            if th and th.is_alive():
                continue
            if not ctx.get('reaped'):
                ctx['reaped'] = True
                sess = ctx['session']
                got = sum((p.get('bytes') or 0) for p in sess.parts())
                if got <= 0:
                    # 一分数据都没拿到：删掉空目录，并给这个 UP 主上一段冷却，
                    # 否则「看着在播但拉不到流」的直播间会无限起空会话。
                    sess.update({'status': 'empty', 'recEnd': now()})
                    cooldown = 15 * 60
                    self._cooldown[mid] = now() + cooldown
                    self.event('error', '%s 这次没拿到任何数据（可能是付费/加密/无可用流），%d 分钟内不再自动重试' % (
                        sess.data.get('uname'), cooldown // 60), {'mid': mid})
                    self.log('会话 %s 空转，删除目录并冷却 %d 秒', sess.id, cooldown)
                    try:
                        import shutil
                        shutil.rmtree(sess.dir, ignore_errors=True)
                    except Exception:
                        pass
                else:
                    sess.update({'status': 'finalizing', 'recEnd': now()})
                    self._cooldown.pop(mid, None)
                    t = threading.Thread(target=self._finalize_worker, args=(mid, sess),
                                         name='fin-%s' % mid, daemon=True)
                    t.start()
                    self.finalizers = [x for x in self.finalizers if x.is_alive()]
                    self.finalizers.append(t)
            if ctx.get('reaped'):
                del self.recorders[mid]
        if not self.recorders:
            self._keep_awake(False)

    # ------------------------------------------------------------ 投稿节流（全局）

    def _publish_gate(self, settings, item_ids, log, source=''):
        """**所有**自动投稿的唯一入口：串行 + 全局冷却 + 指数退避。

        返回 publish.publish_items 的结果，另带两个标记：
          cooling=True  —— 冷却期里没投，条目还躺在队列里，等这一轮结束再来
          retryable=True —— 撞了 21070 这类限流，冷却已按倍数抬高

        为什么要这么绕：B 站的「投稿频率过快」是账号级计数器，rolling 切线投稿、
        启动补投、失败重投三个 worker 谁先谁后都会算进同一个计数器。以前它们
        各投各的，一条 21070 之后另外两条还在往下冲，结果全组被打回，队列就卡死了。
        """
        ids = list(item_ids or [])
        if not ids:
            return {'done': [], 'failed': [], 'cooling': False, 'retryable': False}
        # 夸克网盘是自家存储，没有「账号投稿频率」这回事：冷却、串行、退避全都不适用
        if (settings.get('publishTarget') or 'bili') == 'quark':
            out = publish.publish_items(self.store, settings, self.cookie, ids, log)
            out.setdefault('cooling', False)
            return out
        base = int(settings.get('publishCooldownBase') or self.PUB_COOLDOWN_BASE)
        cap = int(settings.get('publishCooldownMax') or self.PUB_COOLDOWN_MAX)
        # 先在锁外瞄一眼冷却：省得每轮都白抢锁、白读一遍队列
        left = self._pub_cool_until - time.time()
        if left > 0:
            log('投稿冷却中（还剩 %d 秒，来源=%s），这 %d 条先留在队列里',
                int(left) + 1, source or 'unknown', len(ids))
            return {'done': [], 'failed': [], 'cooling': True, 'retryable': False,
                    'wait': int(left) + 1}
        with self._pub_lock:
            # 拿锁后再判一次：可能刚才那个 worker 已经把冷却抬起来了
            left = self._pub_cool_until - time.time()
            if left > 0:
                log('投稿冷却中（还剩 %d 秒，来源=%s），这 %d 条先留在队列里',
                    int(left) + 1, source or 'unknown', len(ids))
                return {'done': [], 'failed': [], 'cooling': True, 'retryable': False,
                        'wait': int(left) + 1}
            out = publish.publish_items(self.store, settings, self.cookie, ids, log)
            if out.get('busy'):
                # 别的进程（面板上的手动重试 / 命令行）正在投：不动冷却计数，本次让路
                log('别的进程正在投稿，%s 这轮跳过 %d 条', source or 'worker', len(ids))
                return out
            if out.get('retryable'):
                self._pub_streak += 1
                # 60 → 120 → 240 → 480 … 封顶 30 分钟
                delay = min(cap, base * (2 ** max(0, self._pub_streak - 1)))
                self._pub_cool_until = time.time() + delay
                log('撞到 B 站投稿频率限制（连续第 %d 次）：全局冷却 %d 秒，到 %s',
                    self._pub_streak, delay, iso(self._pub_cool_until))
                self.event('publish-cooldown', '投稿被限流（连续第 %d 次），%d 秒内不再投稿' % (
                    self._pub_streak, delay))
            elif out.get('done'):
                # 只有「真的投成过」才清零：非可重试的失败（文件丢了之类）不清零，
                # 也不会额外加冷却，它本来就不该反复重投
                if self._pub_streak:
                    log('投稿成功，频率退避计数清零（之前连续被限流 %d 次）', self._pub_streak)
                self._pub_streak = 0
                self._pub_cool_until = 0.0
            return out

    def _restore_publish_cooldown(self):
        """启动时按队列里的失败痕迹把冷却恢复起来。

        重启会把内存里的「冷却到几点」清掉，如果队列里 10 秒前刚被 21070 打回，
        新进程会立刻再投一次 —— 相当于每次重启都在限流窗口上再踹一脚，
        B 站的计数是累积的，踹多了就变成更长的封禁。这里按最近一次失败时间补上冷却。
        """
        base = int(self.store.settings.get('publishCooldownBase') or self.PUB_COOLDOWN_BASE)
        nowt = time.time()
        recent = 0.0
        for it in self.store.queue().get('items') or []:
            if it.get('status') != 'failed':
                continue
            err = it.get('error') or ''
            # 历史数据（这次改动之前写的 failed）没有 retryable 字段，靠文案认
            if not (it.get('retryable') or '21070' in err or '频率过快' in err):
                continue
            recent = max(recent, float(it.get('failedAt') or 0))
        if not recent:
            return
        until = recent + base
        if until > nowt:
            self._pub_cool_until = until
            self._pub_streak = 1
            self.log('队列里有 %d 秒前因限流失败的条目，先冷却 %d 秒再开投',
                     int(nowt - recent), int(until - nowt))

    def _retry_candidate(self, it):
        """这条该不该被自动重投。

        规则（宁保守不激进）：
          pending                          → 投
          failed + retryable=True          → 投（限流/风控，等冷却就是这么回事）
          failed + retryable=False         → 不投（参数错、文件丢、cookie 失效，投也白投）
          failed + 老数据（没有该字段）    → 认识 21070 / 「上传进程已退出」的投；
                                             其它给一次机会（attempts<2），不无限重试
        """
        st = it.get('status')
        if st == 'pending':
            return True
        if st != 'failed':
            return False
        if it.get('retryable') is False:
            return False
        if it.get('retryable') is True:
            return True
        err = it.get('error') or ''
        if ('21070' in err or '137022' in err or '频率过快' in err
                or '过于频繁' in err or '上传进程已退出' in err):
            return True
        return int(it.get('attempts') or 0) < 2

    # ------------------------------------------------------------ 补投 / 失败重投

    def _catchup_publish(self):
        """启动后 20 秒，叫醒补投 worker 先把上次遗留的 pending 处理掉。

        这里以前是自己投一遍；现在投稿节奏统一走 _queue_retry_worker（它管冷却、
        管退避、管「只提交不重传」），所以这里退化成一个触发器 ——
        同一件事有两个地方各投一遍，正是当初 21070 被无限放大的原因。
        """
        if self._stop.wait(20):   # 先让轮询和录制稳定下来，别跟开播抢带宽
            return
        self.log('启动 20 秒，唤醒补投 worker')
        self._retry_now.set()

    def _queue_retry_worker(self):
        """每 90 秒扫一遍队列：pending 和「可重试的 failed」自动重投。

        为什么需要它：_rolling_worker 只管「录制中会话刚切出来的分P」，
        _catchup_publish 只跑一次，两边都不看队列里已经 failed 的条目 ——
        21070 一旦把某条打成 failed，它就永久躺在队列里，面板上还在但永远没人再投。
        这个 worker 补的就是这个洞。
        """
        while not self._stop.is_set():
            settings = self.store.reload_settings()
            interval = max(30, int(settings.get('publishRetrySeconds') or 90))
            # 等下一轮（顺便被启动补投请求 / stop 提前叫醒），先等再投：
            # 刚启动时磁盘和网络都紧，20 秒后由 _catchup_publish 主动叫一次
            self._retry_now.wait(interval)
            self._retry_now.clear()
            if self._stop.is_set():
                break
            try:
                self._queue_retry_tick()
            except Exception:
                self.log.exc('补投队列异常（继续运行）')

    def _queue_retry_tick(self):
        settings = self.store.reload_settings()
        if not settings.get('autoPublish'):
            return   # 关了自动投稿就只攒着等人工确认（跟 rolling 的策略保持一致）
        # 冷却期内连队列都不用扫：反正一条也投不了，省下每 90 秒一遍的读盘和日志噪音
        left = self._pub_cool_until - time.time()
        if left > 0:
            self.log('投稿冷却中（还剩 %d 秒），本轮不扫队列', int(left) + 1)
            return
        items = self.store.queue().get('items') or []
        cand = [it for it in items if self._retry_candidate(it)]
        if not cand:
            return

        # 分组：同一个 sessionId 的多个分P 要一次性提交（B 站一次投稿带多个 videos）
        groups, order = {}, []
        for it in cand:
            key = it.get('sessionId') or it['id']
            if key not in groups:
                groups[key] = []
                order.append(key)
            groups[key].append(it)

        limit = max(1, int(settings.get('publishRetryGroups') or 3))
        log = Log(os.path.join(self.work_root, 'publish.log'))
        log('补投扫描：候选 %d 条 / %d 组，本轮最多投 %d 组', len(cand), len(order), limit)
        tried = 0
        for key in order[:limit]:
            if self._stop.is_set():
                break
            batch = sorted(groups[key], key=lambda x: int(x.get('partIndex') or 1))
            # 投不了的就地判死（不是重试能救的情况），免得每轮都白捡一遍
            hopeless = [i for i in batch
                        if not (i.get('uploadedName')
                                or (i.get('file') and os.path.exists(i.get('file') or '')))]
            if hopeless:
                for i in hopeless:
                    self.store.queue_update(i['id'], {
                        'status': 'failed', 'retryable': False,
                        'error': '本地成品不在了，也没有已上传的记录，需要重新录或手动处理'})
                log('跳过 %d 条：没有文件也没有已上传记录', len(hopeless))
                continue
            ids = [i['id'] for i in batch]
            out = self._publish_gate(settings, ids, log, 'retry')
            if out.get('cooling') or out.get('busy'):
                break      # 冷却中 / 别人在投：本轮到此为止，别把节奏顶回去
            tried += 1
            if out.get('retryable'):
                break      # 撞限流，冷却已经抬起来了，再试只是浪费
            if out.get('done'):
                self.event('published', '补投成功 %d 条' % len(out.get('done') or []),
                           {'items': out.get('done')})
            if tried < len(order[:limit]):
                # 组间留 40 秒：B 站要求投稿间隔 >30 秒，连投必撞 21070
                if self._stop.wait(self.PUB_GROUP_GAP):
                    break

    # ------------------------------------------------------------ 滚动投稿

    def _rolling_worker(self):
        """每 60 秒扫一遍：录制中会话里已闭合的分P，够长就单独立刻投出去。

        主播连播 6 小时也不会等到下播才上传 —— 每满 partSeconds 切一段，
        这段落盘、转 mp4、投稿、校验、删本地，然后录制继续往下走。
        """
        while not self._stop.is_set():
            try:
                self._rolling_tick()
            except Exception:
                self.log.exc('滚动投稿异常（继续运行）')
            self._stop.wait(60)

    def _rolling_tick(self):
        settings = self.store.reload_settings()
        if not settings.get('rollingPublish', True):
            return
        if not settings.get('autoPublish'):
            return  # 关了自动投稿就只攒着，等人工确认
        min_bytes = 20 * 1024 * 1024
        for mid, ctx in list(self.recorders.items()):
            sess = ctx.get('session')
            if not sess or sess.data.get('status') not in ('recording', 'finalizing'):
                continue
            log = Log(sess.log_path())
            # 先对一次账：上一轮因为限流「只入队没投成」的分P，等它真投成功了
            # 就把当时留着的原始 FLV 删掉，否则那些 flv 永远没人清，白占磁盘
            try:
                self._cleanup_rolling_raw(sess, log)
            except Exception:
                self.log.exc('清理滚动投稿原始 FLV 失败（继续运行）')
            pend = [p for p in sess.parts()
                    if p.get('status') == 'closed'
                    and not p.get('published')
                    and (p.get('bytes') or 0) >= min_bytes]
            if not pend:
                continue
            idx = sorted(int(p['index']) for p in pend)
            names = sess.data.get('uname')
            self.log('滚动投稿开始：%s 分P %s', names, idx)
            # 这一轮先别删原始 flv：投稿失败还得靠它重来，成功后再清
            s2 = dict(settings)
            s2['keepRawFlv'] = True
            res = fin.finalize_session(self.store, sess, settings=s2, log=log,
                                       only_indexes=idx, keep_session_open=True)
            items = res.get('items') or []
            if not items:
                # 有字节数却没产出成品 = 原始文件在投稿前就没了（异常），
                # 这种绝不能标 published —— 标了就永远不会再处理，等于静默丢失。
                # 2026-12-07 不二丸叽 P2/P4/P6 就是这样丢的。
                for i in idx:
                    p = next((x for x in pend if int(x['index']) == int(i)), {})
                    nbytes = p.get('bytes') or 0
                    if nbytes >= 50 * 1024 * 1024:
                        sess.update_part(i, {'rawMissing': True,
                                             'skipReason': 'raw_missing'})
                        self.log('滚动投稿异常：分P%s 登记 %.1f MB 但原始文件已不在（不标已发布）',
                                 i, nbytes / 1024.0 / 1024.0)
                    else:
                        sess.update_part(i, {'published': True, 'publishedAt': time.time(),
                                             'skipReason': 'empty'})
                continue
            out = self._publish_gate(settings, [i['id'] for i in items], log, 'rolling')
            ok_ids = set(out.get('done') or [])
            if ok_ids:
                # 投稿链路走通了才删原始 flv（成品 mp4 由 publish 的「审核通过再删」处理）
                for p in pend:
                    f = p.get('file') or ''
                    if f and os.path.exists(f):
                        try:
                            os.remove(f)
                            log('滚动投稿已删原始 FLV：%s', os.path.basename(f))
                        except Exception as e:
                            log('删原始 FLV 失败：%s', e)
                for i in idx:
                    sess.update_part(i, {'published': True, 'publishedAt': time.time()})
                self.event('published', '%s 的分P %s 已滚动上传（%d 条）' % (
                    names, idx, len(ok_ids)), {'mid': mid, 'sessionId': sess.id,
                                               'items': sorted(ok_ids)})
                self.log('滚动投稿完成：%s 分P %s', names, sorted(ok_ids))
            else:
                # 没投成（冷却中/被限流/终态失败）也要标 published：
                # 条目已经进队列了，交给 _queue_retry_worker 补投。
                # 不标的话下一轮 tick 会重新 finalize 同一个分P → queue_add 出第二条，
                # 同一条视频被投两遍（以前失败分支就是这个坑，转换+入队每 60 秒重来一次）。
                # queuedOnly 让 _cleanup_rolling_raw 知道这些分P 的原始 FLV 还没删。
                for i in idx:
                    sess.update_part(i, {'published': True, 'publishedAt': time.time(),
                                         'queuedOnly': True})
                self.log('滚动投稿本轮未投出：%s 分P %s（冷却中或失败），%s',
                         names, idx,
                         '等冷却结束由补投 worker 接手' if (out.get('cooling')
                                                          or out.get('retryable'))
                         else '条目留在队列里等补投/人工处理')

    def _cleanup_rolling_raw(self, sess, log):
        """补删滚动投稿的原始 FLV。

        滚动投稿被限流推迟时，那一段 flv 这一轮是不删的（要留着重传兜底）；
        等队列里这条真正投成（status=done）以后，它就成了纯粹的磁盘占用 ——
        一场 6 小时的直播能攒出好几 GB。每个滚动 tick 顺手对一次账。
        """
        try:
            latest = {}
            for it in self.store.queue().get('items') or []:
                if it.get('sessionId') != sess.id:
                    continue
                try:
                    latest[int(it.get('partIndex') or 0)] = it
                except (TypeError, ValueError):
                    continue
        except Exception:
            return
        for p in sess.parts():
            if not p.get('queuedOnly') or p.get('rawDeleted'):
                continue
            it = latest.get(int(p.get('index') or 0)) or {}
            if it.get('status') != 'done':
                continue     # 还没投成，flv 留着（重传要用）
            f = p.get('file') or ''
            if f and os.path.exists(f):
                try:
                    os.remove(f)
                    log('补删滚动投稿的原始 FLV：%s', os.path.basename(f))
                except Exception as e:
                    log('补删原始 FLV 失败：%s', e)
            sess.update_part(p.get('index'), {'rawDeleted': True})

    def _finalize_worker(self, mid, sess):
        settings = self.store.reload_settings()
        log = Log(sess.log_path())
        try:
            left = [int(p['index']) for p in sess.parts()
                    if p.get('status') == 'closed' and not p.get('published')]
            if not left:
                sess.update({'status': 'done', 'finalizedAt': time.time(),
                             'recEnd': now()})
                self.event('finalized', '%s 的分P 都已滚动投稿完毕' % sess.data.get('uname'),
                           {'mid': mid, 'sessionId': sess.id})
                return
            res = fin.finalize_session(self.store, sess, settings, log, only_indexes=left)
            items = res.get('items') or []
            if items:
                total = sum(i.get('bytes') or 0 for i in items)
                self.event('finalized', '%s 录制完成，%d 个分P（%s）已进待发布队列' % (
                    sess.data.get('uname'), len(items), fmt_size(total)),
                    {'mid': mid, 'sessionId': sess.id, 'items': [i['id'] for i in items]})
                if settings.get('autoPublish'):
                    self.log('已开启自动投稿，开始上传 %d 条', len(items))
                    # 走统一闸门：这里和滚动投稿、补投共享同一个冷却/锁，
                    # 下播收尾时正好撞上别处在投，就排队等冷却，不硬冲
                    self._publish_gate(settings, [i['id'] for i in items], log, 'finalize')
            else:
                self.event('finalized', '%s 没有录到可用内容' % sess.data.get('uname'),
                           {'mid': mid, 'sessionId': sess.id})
        except Exception as e:
            log.exc('收尾失败')
            self.event('error', '收尾失败：%s' % e, {'mid': mid, 'sessionId': sess.id})
            sess.update({'status': 'error', 'error': str(e)})
        finally:
            self.log('收尾线程结束 mid=%s', mid)

    # ------------------------------------------------------------ 心跳

    def _recover_orphans(self):
        """启动时捞回上次残留的「录制中」会话。

        进程被强杀/断电后，meta.json 会停在 recording、raw/*.flv 留在盘上没人管。
        这里把它们按「已结束」处理：能转出成品就进队列，一点数据都没有就删空目录。
        """
        recovered = 0
        for meta in self.store.list_sessions(limit=500):
            if str(meta.get('status')) not in ('recording', 'finalizing'):
                continue
            sid = meta.get('id')
            if not sid or sid in self.recorders:
                continue
            sess = self.store.load_session(sid)
            if not sess:
                continue
            parts = sess.parts()
            total = sum((p.get('bytes') or 0) for p in parts)
            # 最后一段可能还挂着 recording，收尾前先关掉，否则 finalize 会跳过它
            for p in parts:
                if p.get('status') == 'recording':
                    sess.update_part(p.get('index'), {'status': 'closed', 'endedAt': now()})
            if total <= 0:
                sess.update({'status': 'empty', 'recEnd': now()})
                try:
                    shutil.rmtree(sess.dir, ignore_errors=True)
                except Exception:
                    pass
                self.log('清理空残留会话 %s', sid)
                continue
            sess.update({'status': 'finalizing', 'recEnd': now(), 'recovered': True})
            mid = str(meta.get('mid') or '')
            t = threading.Thread(target=self._finalize_worker, args=(mid, sess),
                                 name='rec-%s' % sid, daemon=True)
            t.start()
            self.finalizers = [x for x in self.finalizers if x.is_alive()]
            self.finalizers.append(t)
            recovered += 1
            self.event('finalized', '捞回上次未收尾的录制：%s（%d 个分P，%s）' % (
                meta.get('uname') or sid, len(parts), fmt_size(total)),
                {'mid': mid, 'sessionId': sid})
        if recovered:
            self.log('启动时捞回 %d 个未收尾的会话', recovered)

    def _reconcile(self):
        """修掉「卡住」的队列条目。

        投稿是独立进程跑的；如果它被强杀（重启 DSH、任务管理器、我手动清进程），
        条目会永远停在 uploading/uploaded，面板上一直显示上传中，还没法重试。
        这里按「上传进度文件多久没更新」判定僵死，标成 failed 让面板能重试。
        """
        stale_after = 15 * 60
        nowt = now()
        for it in self.store.queue().get('items') or []:
            if it.get('status') not in ('uploading', 'uploaded'):
                continue
            up = self.store.upload_status(it['id']) or {}
            # 先看「是不是其实已经投成功了」：上传进度里 phase=done 且带 aid，
            # 说明投稿接口已经返回过 aid，只是队列状态没来得及写（进程正好被杀）。
            # 这种情况必须补成 done —— 标 failed 会被补投 worker 再投一遍，
            # 同一个视频在 B 站上就会出现两条稿件（p00039 现在是 uploading，
            # 但它 uploads/p00039.json 里已经有 aid/bvid，就是活例子）。
            if up.get('phase') == 'done' and (up.get('aid') or it.get('aid')):
                self.store.queue_update(it['id'], {
                    'status': 'done',
                    'aid': up.get('aid') or it.get('aid'),
                    'bvid': up.get('bvid') or it.get('bvid'),
                    'submittedAt': it.get('submittedAt') or up.get('updatedAt') or nowt,
                    'error': '', 'retryable': False,
                    'recoveredFromUploadLog': True,
                    'keepReason': it.get('keepReason')
                                  or '从上传日志补回投稿结果，本地成品未自动删除',
                })
                self.log('队列条目 %s 其实已经投稿成功（aid=%s），补成 done 而不是标红',
                         it['id'], up.get('aid'))
                self.event('published', '按上传日志补回一条已投稿记录：%s' % (
                    it.get('title') or it['id']), {'itemId': it['id'], 'aid': up.get('aid')})
                continue
            touched = up.get('updatedAt') or it.get('createdAt') or 0
            if nowt - touched < stale_after:
                continue
            self.store.queue_update(it['id'], {
                'status': 'failed',
                'error': '上传进程已退出（可能重启过），点「重试失败」重新上传',
                'failedAt': nowt,
                # 这种失败不是投稿参数的问题，文件还在、重来一次就好；
                # 标成可重试，补投 worker 会自己捡走（有 uploadedName 的走「只提交」路径）
                'retryable': True,
            })
            self.log('队列条目 %s 僵死已置为失败（%d 分钟没进度）', it['id'],
                     stale_after // 60)
            self.event('error', '上传卡住已自动标红：%s（%s）' % (
                it.get('title') or it['id'], it.get('uname') or ''),
                {'itemId': it['id']})

    def _heartbeat(self, settings):
        rec = {}
        for mid, ctx in self.recorders.items():
            # 把最新设置推给正在跑的抓流器（分P 时长改完立即生效，不用重启）
            try:
                ctx['capture'].settings.update({
                    'partSeconds': settings.get('partSeconds'),
                    'maxQn': settings.get('maxQn'),
                    'preferCodec': settings.get('preferCodec'),
                })
            except Exception:
                pass
            snap = ctx['capture'].snapshot()
            dan = ctx['danmaku'].snapshot() if ctx.get('danmaku') else {'count': 0}
            rec[mid] = {'sessionId': ctx['session'].id, **snap,
                        'danmaku': dan.get('count'), 'stopping': ctx.get('stopping')}
        self.store.set_daemon_state({
            'pid': os.getpid(), 'version': __version__, 'heartbeatAt': now(),
            'recording': rec, 'uptimeSec': int(now() - self.started),
            'sessions': len(self.store.list_sessions(limit=500)),
        })

    # ------------------------------------------------------------ 退出

    def _shutdown(self):
        self.log('守护进程收尾中…')
        for mid, ctx in list(self.recorders.items()):
            try:
                ctx['capture'].request_stop()
            except Exception:
                pass
        deadline = time.time() + 40
        for mid, ctx in list(self.recorders.items()):
            th = ctx.get('thread')
            if th:
                th.join(timeout=max(1.0, deadline - time.time()))
            sess = ctx['session']
            try:
                sess.update({'status': 'finalizing', 'recEnd': now()})
                fin.finalize_session(self.store, sess, self.store.reload_settings(),
                                     Log(sess.log_path()))
            except Exception:
                self.log.exc('退出时收尾失败')
        self._keep_awake(False)
        self.store.set_daemon_state({'pid': 0, 'stoppedAt': now(), 'recording': {}})
        self._release_lock()
        self.event('daemon-stop', '录播守护进程已退出')
        self.log('守护进程已退出')


def main(argv=None):
    import argparse
    ap = argparse.ArgumentParser(description='直播小助手守护进程')
    ap.add_argument('--workdir', required=True)
    ap.add_argument('--cookie-file', default='')
    ap.add_argument('--log', default='')
    args = ap.parse_args(argv)
    cookie = ''
    if args.cookie_file:
        from .httpc import load_cookie
        cookie = load_cookie(args.cookie_file)
    d = Daemon(args.workdir, cookie=cookie, log_path=args.log)
    return d.run()


if __name__ == '__main__':
    raise SystemExit(main())
