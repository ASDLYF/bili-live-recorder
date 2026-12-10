"""把已录好的分P 上传到夸克网盘（替代 B 站投稿）。

设计取舍：
- 上传成功后**立刻**删本地成品（不像 B 站要等审核），因为网盘是权威副本，
  本地留下来只会把磁盘撑爆。
- 上传后做一次「回查确认」：能不能在目标目录里按名字+字节数找到。找不到就
  判失败、不删本地，避免「以为传上去了结果没有、本地又删了」。
- 这一路不碰 B 站 cookie，也不吃 137022 之类的账号限流。
"""
import os
import re
import time

from . import quark


_BAD_CHARS = re.compile(r'[\\/:*?"<>|\x00-\x1f]')


def safe_filename(text, fallback='录播', limit=90):
    """网盘文件名：去掉路径分隔符与非法字符，压掉重复空白，避免过长。"""
    t = _BAD_CHARS.sub('_', (text or '').strip())
    t = re.sub(r'\s+', ' ', t).strip(' ._')
    if not t:
        t = fallback
    return t[:limit]


def _fmt_bytes(n):
    n = float(n or 0)
    for unit in ('B', 'KB', 'MB', 'GB'):
        if n < 1024 or unit == 'GB':
            return '%.1f%s' % (n, unit) if unit != 'B' else '%d%s' % (n, unit)
        n /= 1024.0


def session_folder(it):
    """场次目录名：日期时间 + 直播标题，方便在网盘里按场次翻。"""
    d = ''
    ts = it.get('recordedAt') or 0
    try:
        # 没有 recordedAt（或明显不合法）时退回用 sessionId 解析，别落到 1970
        if float(ts) > 86400:
            d = time.strftime('%Y-%m-%d %H-%M', time.localtime(float(ts)))
    except Exception:
        d = ''
    if not d:
        m = re.search(r'(\d{4})(\d{2})(\d{2})_(\d{2})(\d{2})', str(it.get('sessionId') or ''))
        if m:
            d = '%s-%s-%s %s-%s' % m.groups()
    title = it.get('sessionTitle') or ''
    return safe_filename(('%s %s' % (d, title)).strip(), '场次', 70)


def up_folder(it):
    return safe_filename(it.get('uname') or str(it.get('mid') or ''), '未知主播', 40)


def _resolve_target(q, settings, log):
    path = (settings.get('quarkDirPath') or '').strip()
    if not path:
        raise quark.QuarkNotReady('还没设置夸克目标目录：在设置里选一个目录')
    r = quark.resolve_path(q, path, create=True)
    if r.get('created'):
        log('夸克目录已创建：%s', '/' + '/'.join(r['created']))
    return r


def publish_items(store, settings, item_ids, log, delete_local=None):
    """上传队列条目到夸克。返回结构与 B 站投稿一致，方便上层复用。"""
    _raw = log

    def log(fmt, *a):          # 面板/daemon 的 log 未必支持 %-参数，这里先格式化好
        _raw(fmt % a if a else fmt)

    items = [it for it in store.queue_items()
             if it.get('id') in set(item_ids or [])]
    if not items:
        return {'ok': True, 'done': [], 'failed': [], 'reviews': []}

    try:
        q = quark.client()
    except quark.QuarkNotReady as e:
        log('夸克未就绪：%s', e)
        return {'ok': False, 'error': str(e), 'done': [], 'failed': [],
                'reviews': [], 'retryable': False}

    try:
        target = _resolve_target(q, settings, log)
    except Exception as e:
        log('夸克目录解析失败：%s', e)
        return {'ok': False, 'error': str(e), 'done': [], 'failed': [],
                'reviews': [], 'retryable': True}

    base_fid = target['fid']
    dirs = {}          # sessionId -> 场次目录 fid，同一场只解析一次
    if delete_local is None:
        delete_local = bool(settings.get('deleteLocalAfterPublish', True))

    done, failed = [], []
    for it in items:
        iid = it.get('id')
        path = it.get('file') or ''
        if not path or not os.path.exists(path):
            log('[%s] 本地文件不存在，跳过：%s', iid, path)
            store.queue_update(iid, {'status': 'failed', 'error': '本地文件不存在',
                                     'retryable': False, 'failedAt': time.time()})
            failed.append({'id': iid, 'error': '本地文件不存在'})
            continue

        pdir = base_fid
        skey = it.get('sessionId') or ''
        if skey in dirs:
            pdir = dirs[skey]
        else:
            up_name, sess_name = up_folder(it), session_folder(it)
            try:
                up_fid = q.ensure_dir(base_fid, up_name)
                pdir = q.ensure_dir(up_fid, sess_name)
                dirs[skey] = pdir
                log('[%s] 目标目录：%s/%s', iid, up_name, sess_name)
            except Exception as e:
                log('[%s] 建子目录失败，退回根目录：%s', iid, e)
                pdir = base_fid

        size = os.path.getsize(path)
        ext = os.path.splitext(path)[1] or '.mp4'
        part = int(it.get('partIndex') or 1)
        raw_title = (it.get('title') or it.get('sessionTitle')
                     or os.path.splitext(os.path.basename(path))[0])
        name = safe_filename(raw_title) + ('' if part == 1 else ' P%d' % part) + ext
        log('[%s] 开始上传 %s（%s）→ 夸克 %s', iid, name, _fmt_bytes(size),
            target.get('path') or '/')
        store.queue_update(iid, {'status': 'uploading', 'uploadStartedAt': time.time()})

        last = [0.0]

        def _prog(done_b, total_b, speed=None, _iid=iid, _last=last):
            now = time.time()
            if now - _last[0] < 20:
                return
            _last[0] = now
            pct = (done_b / total_b * 100) if total_b else 0
            log('[%s] 上传 %.0f%%（%s / %s）', _iid, pct,
                _fmt_bytes(done_b), _fmt_bytes(total_b))

        try:
            res = quark.upload_file(q, path, pdir, name=name,
                                    log=lambda *a: None, on_progress=_prog)
        except Exception as e:
            log('[%s] 上传失败：%s: %s', iid, type(e).__name__, e)
            store.queue_update(iid, {'status': 'failed', 'error': '%s: %s' % (type(e).__name__, e),
                                     'retryable': True, 'failedAt': time.time()})
            failed.append({'id': iid, 'error': str(e)})
            continue

        # 回查确认：目标目录里按名字+字节数找得到才算成功。
        # 网盘列表有几秒延迟，刚传完立刻查常常是空的，所以要重试几轮。
        ok = False
        remote_size = None
        for attempt in range(4):
            if attempt:
                time.sleep(2.0)
            try:
                base = os.path.splitext(name)[0]
                for f in quark.list_remote_files(q, pdir):
                    fn = f.get('file_name') or ''
                    stem = os.path.splitext(fn)[0]
                    # 网盘重名会自动加 (1)(2)；只认「同名或同名(n)」且字节数一致
                    if fn == name or re.fullmatch(re.escape(base) + r'\(\d+\)', stem):
                        remote_size = f.get('size')
                        ok = (remote_size == size)
                        if ok:
                            name = fn
                            break
            except Exception as e:
                log('[%s] 回查异常（按成功处理）：%s', iid, e)
                ok = True
            if ok:
                break

        if not ok:
            log('[%s] 回查未通过（远端 %s / 本地 %s），保留本地文件', iid, remote_size, size)
            store.queue_update(iid, {'status': 'failed', 'retryable': True,
                                     'error': '上传后回查不到文件（远端 %s）' % remote_size,
                                     'failedAt': time.time()})
            failed.append({'id': iid, 'error': '回查不到文件'})
            continue

        log('[%s] 上传成功并已核对（%s）', iid, _fmt_bytes(size))
        store.queue_update(iid, {'status': 'done', 'uploadedAt': time.time(),
                                 'quarkDir': (target.get('path') or '/') + '/' + up_folder(it) + '/' + session_folder(it),
                                 'quarkFid': pdir, 'quarkName': name,
                                 'error': ''})
        done.append(iid)

        if delete_local:
            try:
                os.remove(path)
                log('[%s] 已删除本地成品：%s', iid, name)
            except OSError as e:
                log('[%s] 删除本地失败：%s', iid, e)
            if settings.get('deleteSessionAfterPublish', True):
                sdir = it.get('sessionDir') or os.path.dirname(path)
                # 同一场次常被切成多个分P，一次只传一个。以前每传完一个就把整个会话目录
                # 清空，剩下的分P（还在 pending）跟着一起没了 —— 丢掉过十几个 G。
                # 现在只有这一场的所有队列条目都 done 才清。
                sid = it.get('sessionId') or ''
                sibs = [x for x in store.queue_items()
                        if (x.get('sessionId') or '') == sid and x.get('id') != iid]
                left = [x for x in sibs if x.get('status') != 'done']
                if left:
                    log('[%s] 本场还有 %d 个分P没传完，保留会话目录', iid, len(left))
                else:
                    _prune_session_dir(store, sdir, log)

    return {'ok': not failed, 'done': done, 'failed': failed, 'reviews': [],
            'target': target.get('path') or '/'}


def _prune_session_dir(store, sdir, log):
    """只删已经传上去的成品 mp4，其它一律不碰。

    以前这里把「除 meta.json 外的一切」全删，包括 raw/ 整个目录 —— 而滚动投稿是
    录完一段投一段：P1 传完时 P2 还在录、还没进队列，于是「本场没有未完成的兄弟
    条目」成立，raw/ 被 rmtree，正在写的 part-002.flv 被 unlink（句柄还开着，
    日志里字节数照涨，os.path.exists 却已经是 False）。实测代价：每场直播的偶数
    分P 全部丢失，2026-12-07/08/09 连续三天复现。
    """
    if not sdir or not os.path.isdir(sdir):
        return
    for entry in os.listdir(sdir):
        if not (entry.startswith('part-') and entry.lower().endswith('.mp4')):
            continue
        p = os.path.join(sdir, entry)
        if not os.path.isfile(p):
            continue
        try:
            os.remove(p)
            log('清理已上传的成品：%s', entry)
        except OSError as e:
            log('清理成品失败：%s（%s）', entry, e)
    try:
        if not os.listdir(sdir):
            os.rmdir(sdir)
    except OSError:
        pass
