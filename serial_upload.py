#!/usr/bin/env python3
"""串行上传队列到夸克：一条一条传，校验字节数一致才删本地，然后下一条。

用法：
    python3 serial_upload.py            # 按队列顺序全部跑
    python3 serial_upload.py --limit 3  # 只跑 3 条
    python3 serial_upload.py --dry-run  # 只打印要传的清单
"""
import argparse
import os
import sys
import time

BASE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(BASE, 'backend'))

from bili_rec import quarkpub, store as S  # noqa: E402

WD = os.path.join(BASE, '_bili_live_work')


def log(msg):
    print('[%s] %s' % (time.strftime('%H:%M:%S'), msg), flush=True)


def human(n):
    return '%.1f MB' % (n / 1024 / 1024) if n < 1024**3 else '%.2f GB' % (n / 1024**3)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--limit', type=int, default=0)
    ap.add_argument('--dry-run', action='store_true')
    ap.add_argument('--only', default='')
    args = ap.parse_args()

    st = S.Store(WD)
    settings = st.reload_settings()
    items = [x for x in st.queue_items()
             if x.get('status') in ('pending', 'failed')]
    if args.only:
        want = set(args.only.split(','))
        items = [x for x in items if x.get('id') in want]

    todo = []
    for it in items:
        p = it.get('file') or ''
        if p and os.path.exists(p):
            todo.append((it, os.path.getsize(p)))
        else:
            log('%s 本地文件不存在，跳过：%s' % (it.get('id'), p))

    total = sum(s for _, s in todo)
    log('待传 %d 条，共 %s' % (len(todo), human(total)))
    if args.limit:
        todo = todo[:args.limit]
        log('本次只跑前 %d 条' % len(todo))

    if args.dry_run:
        for it, s in todo:
            log('  %s  %-10s %s' % (it.get('id'), human(s), os.path.basename(it.get('file'))))
        return 0

    ok = fail = 0
    t_start = time.time()
    for n, (it, size) in enumerate(todo, 1):
        iid = it.get('id')
        log('')
        log('===== [%d/%d] %s  %s  %s' % (n, len(todo), iid, human(size),
                                          os.path.basename(it.get('file'))))
        t0 = time.time()
        try:
            r = quarkpub.publish_items(st, settings, [iid], log, delete_local=True)
        except Exception as e:
            log('%s 异常：%s' % (iid, e))
            ok_fail = False
            r = {'ok': False, 'failed': [{'id': iid, 'error': str(e)}], 'done': []}
        dt = time.time() - t0

        done = r.get('done') or []
        failed = r.get('failed') or []
        if done and not failed:
            still = os.path.exists(it.get('file') or '')
            ok += 1
            log('%s ✓ 成功，耗时 %.0f 秒，本地%s' % (iid, dt, '仍在（未删）' if still else '已删除'))
        else:
            fail += 1
            err = (failed[0].get('error') if failed else r.get('error') or '未知') or ''
            log('%s ✗ 失败，耗时 %.0f 秒：%s' % (iid, dt, str(err)[:160]))

    el = time.time() - t_start
    log('')
    log('===== 结束：成功 %d / 失败 %d，总耗时 %.1f 分钟' % (ok, fail, el / 60))
    return 0 if fail == 0 else 1


if __name__ == '__main__':
    sys.exit(main())
