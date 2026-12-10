# -*- coding: utf-8 -*-
"""把待发布队列里的条目真正投出去：逐P上传 → 一次提交 → 记录结果。"""
import os
import re
import shutil
import time

from . import quarkpub
from . import upload as up
from .util import fmt_size

_P_SUFFIX = re.compile(r'\s*P\d+\s*$')


def _strip_part_suffix(title):
    return _P_SUFFIX.sub('', title or '')


def publish_items(store, settings, cookie, item_ids, log, delete_local=None):
    """投稿入口。

    所有投稿都必须从这里进来：daemon 的三个 worker（rolling / catchup / retry）
    和用户在面板上点的「重试」最后都落到这个函数。抢到跨进程锁之后才真正开投，
    否则两边同时提交只会让 B 站的 21070 越撞越久。

    publishTarget=quark 时改走夸克网盘（不碰 B 站 cookie、不吃账号限流），
    也不占 B 站投稿锁 —— 两条路互不影响。
    """
    if (settings.get('publishTarget') or 'bili') == 'quark':
        return quarkpub.publish_items(store, settings, item_ids, log,
                                      delete_local=delete_local)
    if not store.acquire_publish_lock():
        log('另一个投稿进程正在提交稿件，本次跳过 %d 条（避免撞频率限制）',
            len(item_ids or []))
        return {'ok': False, 'busy': True, 'retryable': False,
                'error': '另一个投稿进程正在提交稿件，本次跳过',
                'done': [], 'failed': []}
    try:
        out = _publish_items(store, settings, cookie, item_ids, log, delete_local)
    finally:
        store.release_publish_lock()
    # 锁已经放掉，才去慢慢跟审核、删本地。这一步最长要等 reviewWaitSeconds，
    # 占着闸门就会把队列里剩下的条目全堵在外面 —— 以前「队列一直不自动发布」就是这个。
    try:
        _post_review(store, settings, cookie, out.get('reviews') or [], log)
    except Exception as e:
        log('审核跟进异常（不影响本次投稿结果）：%s', e)
    return out


def _post_review(store, settings, cookie, reviews, log):
    """投稿成功之后的慢活：等审核出状态 → 通过才删本地成品/会话目录。

    必须在 publish.lock 之外跑：审核是 B 站侧的排队，等它跟抢投稿频率限制无关，
    但只要它还握着锁，其它条目就连上传的机会都没有。
    """
    for rev in reviews or []:
        aid = rev.get('aid')
        ids = rev.get('items') or []
        if not aid or not ids:
            continue
        by_id = {i['id']: i for i in (store.queue().get('items') or [])}
        items = [by_id[i] for i in ids if i in by_id]
        if not items:
            continue
        review = {'ok': True, 'state': None, 'reason': '未等待审核'}
        if settings.get('deleteWaitReview'):
            try:
                review = up.wait_archive_passed(
                    cookie, aid, log=log,
                    timeout_sec=int(settings.get('reviewWaitSeconds') or 900))
            except Exception as e:
                review = {'ok': False, 'state': None, 'reason': '查询审核状态失败：%s' % e}
            log('审核结论：%s（state=%s）', review.get('reason'), review.get('state'))
        if not review.get('ok'):
            for it in items:
                store.queue_update(it['id'], {
                    'keepReason': '未等到审核通过，本地文件已保留：%s' % review.get('reason')})
            continue
        for it in items:
            try:
                if it.get('file') and os.path.exists(it['file']):
                    os.remove(it['file'])
                    log('已删除本地成品：%s', os.path.basename(it['file']))
                    store.queue_update(it['id'], {'fileDeleted': True})
            except Exception as e:
                log('删本地成品失败：%s', e)
        if settings.get('deleteSessionAfterPublish'):
            for sid in {it.get('sessionId') for it in items if it.get('sessionId')}:
                try:
                    d = store.session_dir(sid)
                    if os.path.isdir(d):
                        shutil.rmtree(d, ignore_errors=True)
                        log('已删除会话目录：%s', sid)
                except Exception as e:
                    log('删会话目录失败：%s', e)


def _publish_items(store, settings, cookie, item_ids, log, delete_local=None):
    """按会话分组投稿。item_ids 顺序即分P 顺序。"""
    data = store.queue()
    by_id = {it['id']: it for it in data.get('items') or []}
    wanted = [by_id[i] for i in item_ids if i in by_id]
    if not wanted:
        return {'ok': False, 'error': '队列里没有这些条目', 'done': [], 'failed': []}
    # 允许 uploaded 进来：那是「文件已经传完、只差提交」的条目（upload.py 的生成物）。
    # 放它过闸门是为了重试时能走「只提交、不重传」的路径 —— 21070 是提交阶段的
    # 频率限制，把几百 MB 再传一遍不但没用，还会额外撞 preupload 的风控。
    ok_states = ('pending', 'failed', 'uploaded')
    missing = [it['id'] for it in wanted if it.get('status') not in ok_states]
    if missing:
        # 以前这里是**整批拒绝**：队列里只要有一条卡在 uploading 的僵死条目，
        # 补投 24 条就会一条都投不出去，面板上看着就是「队列卡住不动」。
        # 现在只跳过不可投的那几条，其余照投，跳过的名单回给调用方。
        log('跳过 %d 条不可投的条目（已投过/正在投）：%s',
            len(missing), ', '.join(missing))
    wanted = [it for it in wanted if it.get('status') in ok_states]
    if not wanted:
        return {'ok': False, 'error': '这些条目已经投过、正在投，或不可投：%s' % ', '.join(missing),
                'done': [], 'failed': [], 'retryable': False, 'skipped': missing}

    groups = {}
    order = []
    for it in wanted:
        key = it.get('sessionId') or it['id']
        if key not in groups:
            groups[key] = []
            order.append(key)
        groups[key].append(it)

    totals = {'done': [], 'failed': [], 'retryable': False}
    for key in order:
        items = sorted(groups[key], key=lambda x: int(x.get('partIndex') or 1))
        out = _publish_group(store, settings, cookie, items, log,
                             delete_local if delete_local is not None
                             else settings.get('deleteLocalAfterPublish', True))
        totals['done'] += out.get('done') or []
        totals['failed'] += out.get('failed') or []
        # 只要有一组是「可重试失败」，整批就带 retryable 标记，
        # daemon 据此进入全局冷却（不是每组各退各的，那样节奏会互相顶）
        totals['retryable'] = totals['retryable'] or bool(out.get('retryable'))
    return {'ok': True, 'done': totals['done'], 'failed': totals['failed'],
            'retryable': totals['retryable'], 'skipped': missing}


def _publish_group(store, settings, cookie, items, log, delete_local):
    done, failed = [], []
    # 审核跟进（等 state 变 -30/0 再删本地）挪到锁外做：见 publish_items / _post_review。
    # 以前它就在上传提交之后、锁还没放的时候跑，最长要等 reviewWaitSeconds（默认 900 秒），
    # 这十几分钟里所有 worker 都撞 publish.lock 被拒，面板上看着就是「队列卡住不动」。
    reviews = []
    uploaded = []
    first = items[0]
    retryable = False
    try:
        for it in items:
            path = it.get('file') or ''
            prev_name = it.get('uploadedName') or ''
            # 复用上次已经传完的 B 站 filename，绝不重传整份文件。
            # 21070 发生在 submit 这一步，文件早就传好了；以前重试时从头再传一遍，
            # 几分钟白等不说，preupload 还会跟着撞风控，越重越糟。
            # filename 是 B 站侧的对象名（upos_uri 的 basename），跟本地文件删没删无关。
            # 不按 status 判断：面板上的「重试」会把 failed 改回 pending，uploadedName 却留着，
            # 那种情况同样不该重传。
            if prev_name:
                log('复用已上传的文件：%s（%s，跳过重传）',
                    prev_name, os.path.basename(path) or '本地已删')
                uploaded.append({'filename': prev_name, 'title': it.get('title') or ''})
                store.queue_update(it['id'], {'status': 'uploaded', 'phase': 'submit'})
                store.set_upload_status(it['id'], {
                    'phase': 'uploaded', 'percent': 100,
                    'note': '复用已上传的文件，等待提交'})
                continue
            if not os.path.exists(path):
                raise RuntimeError('文件不见了：%s' % path)
            store.queue_update(it['id'], {'status': 'uploading', 'phase': 'upload'})
            total = os.path.getsize(path)
            last_report = [0.0]

            def progress(sent, size, item_id=it['id'], name=os.path.basename(path)):
                pct = int(sent * 100 / size) if size else 0
                now = time.time()
                if now - last_report[0] < 0.8 and sent != size:
                    return
                last_report[0] = now
                store.set_upload_status(item_id, {
                    'phase': 'uploading', 'percent': pct, 'sent': sent, 'total': size,
                    'file': name, 'note': '%s / %s' % (fmt_size(sent), fmt_size(size)),
                })

            log('开始上传 %s（%s）', os.path.basename(path), fmt_size(total))
            res = up.upload_file(cookie, path, progress=progress, cli_log=log)
            store.set_upload_status(it['id'], {
                'phase': 'uploaded', 'percent': 100, 'note': '已上传，等待合并提交'})
            uploaded.append({'filename': res['filename'], 'title': it.get('title') or ''})
            # 记下 B 站侧的 filename：以后要改可见范围/编辑稿件还得用它，
            # 提交失败重试时也靠它跳过重传（uploadedName 就是为此存在的）。
            store.queue_update(it['id'], {'status': 'uploaded', 'phase': 'submit',
                                          'uploadedName': res['filename']})

        # 封面：优先用本组第一条的封面
        # 封面也缓存下来（coverUrl）：重试时直接复用，少调一次上传接口就少一次撞风控的机会
        cover_url = first.get('cachedCoverUrl') or ''
        if not cover_url and first.get('cover') and os.path.exists(first['cover']):
            try:
                cover_url = up.upload_cover(cookie, first['cover'])
                log('封面上传成功：%s', cover_url)
                for it in items:
                    store.queue_update(it['id'], {'cachedCoverUrl': cover_url})
            except Exception as e:
                log('封面上传失败（不影响投稿）：%s', e)
        elif cover_url:
            log('复用上次已上传的封面')

        title = _strip_part_suffix(first.get('title') or '')
        if len(items) > 1:
            title = '%s（共%dP）' % (title, len(items))
        meta = {
            'title': title[:80],
            'desc': first.get('desc') or '',
            'tag': first.get('tag') or '',
            'tid': first.get('tid') or settings.get('tid') or 21,
            'cover': cover_url,
            'copyright': first.get('copyright') or 1,
            'source': first.get('source') or '',
            'noReprint': first.get('noReprint') or 0,
            'openElec': first.get('openElec') or 0,
            'closeDanmaku': first.get('closeDanmaku') or 0,
            'closeReply': first.get('closeReply') or 0,
            'dynamic': first.get('dynamic') or '',
            'dtime': int(first.get('dtime') or 0),
            'videos': uploaded,
        }
        # 目标合集（按 UP 主配置）
        season = (settings.get('seasonMap') or {}).get(str(first.get('mid'))) or {}
        season_id = int(season.get('id') or 0)
        season_title = season.get('title') or ''
        if season_id:
            meta['seasonId'] = season_id
            log('目标合集：%s（%s）', season_title or season_id, season_id)
        season_result = {'ok': True, 'id': season_id, 'title': season_title}

        log('提交稿件：%s（%dP）', meta['title'], len(uploaded))
        res = up.submit(cookie, meta)
        aid, bvid = res.get('aid'), res.get('bvid')
        log('投稿成功：aid=%s bvid=%s', aid, bvid)
        # 提交成功就立刻把 aid/bvid 落到 upload 进度文件里。
        # 万一后面设可见范围 / 等审核时进程被杀，队列状态还停在 uploaded，
        # 重启后的 _reconcile 会拿这个痕迹把它补成 done —— 没有它就只能标 failed
        # 再投一遍，而同一条视频被投两遍是最难收拾的事故（p00039 就是这么来的）。
        for it in items:
            store.set_upload_status(it['id'], {
                'phase': 'done', 'percent': 100, 'note': '已投稿（已提交）',
                'aid': aid, 'bvid': bvid, 'submitted': True})

        vis = first.get('visibility') or settings.get('visibility') or 'private'
        if vis not in ('private', 'public', 'scheduled'):
            vis = 'private'
        # 可见范围/禁止转载/充电这些开关走「提交后编辑」，提交时带会被判 21001
        extras = {
            'title': meta['title'], 'desc': meta['desc'], 'tag': meta['tag'],
            'tid': meta['tid'], 'cover': meta['cover'], 'copyright': meta['copyright'],
            'source': meta['source'], 'videos': uploaded, 'dtime': meta['dtime'],
            'dynamic': meta['dynamic'], 'no_reprint': meta['noReprint'],
            'is_only_self': 1 if vis == 'private' else 0,
        }
        vis_result = {'ok': True, 'applied': vis}
        if aid:
            try:
                r = up.edit_archive(cookie, aid, extras)
                vis_result = {'ok': bool(r.get('ok')),
                              'applied': vis if r.get('ok') else 'unknown',
                              'message': r.get('message') or ''}
                if not r.get('ok'):
                    log('可见范围/开关设置未生效：%s', r.get('message'))
                else:
                    log('稿件设置已更新（可见范围=%s，禁止转载=%s，充电=%s）',
                        vis, meta['noReprint'], meta['openElec'])
            except Exception as e:
                log('稿件设置更新异常：%s', e)
                vis_result = {'ok': False, 'applied': 'unknown', 'message': str(e)}

        # 合集：B 站的合集写入接口不可用（-400），只能「投稿时带 season_id + 事后校验」
        if season_id and aid:
            try:
                eps = up.season_episodes(cookie, season_id)
                if aid in eps:
                    log('已归入合集「%s」', season_title or season_id)
                else:
                    r = up.add_to_season(cookie, season_id, [aid])
                    if r.get('ok'):
                        log('合集写入接口通了：%s', r.get('via'))
                    time.sleep(2)
                    eps2 = up.season_episodes(cookie, season_id)
                    if aid in eps2:
                        log('复查：已归入合集「%s」', season_title or season_id)
                    else:
                        season_result = {'ok': False, 'id': season_id, 'title': season_title,
                                         'error': r.get('error') or '合集中没有出现该稿件'}
                        log('没能自动归入合集：%s（需要到创作中心手动加入）',
                            season_result['error'])
            except Exception as e:
                season_result = {'ok': False, 'id': season_id, 'title': season_title,
                                 'error': str(e)}
                log('合集校验异常：%s', e)

        for it in items:
            store.queue_update(it['id'], {
                'status': 'done', 'aid': aid, 'bvid': bvid,
                'submittedAt': time.time(), 'visibility': vis,
                # 投成了就把上次的失败痕迹擦掉：状态字段是 update 语义，
                # 不清的话界面会一直挂着旧错误，重投白名单也可能误判
                'error': '', 'retryable': False, 'attempts': 0,
                'visibilityApplied': vis_result.get('applied'),
                'visibilityNote': vis_result.get('message') or vis_result.get('note') or '',
                'seasonId': season_result.get('id') or 0,
                'seasonTitle': season_result.get('title') or '',
                'seasonOk': bool(season_result.get('ok')),
                'seasonNote': season_result.get('error') or '',
            })
            store.set_upload_status(it['id'], {'phase': 'done', 'percent': 100,
                                               'note': '已投稿', 'aid': aid, 'bvid': bvid})
            done.append(it['id'])
        # 删除本地 / 等审核通过 全部挪到锁外（_post_review）：
        # 投稿接口返回 0 只代表**已提交**，稿件随后进审核队列，可能要十几分钟才出状态。
        # 那段时间占着 publish.lock，后面的条目一条都投不出去，队列就堆住了。
        if delete_local and aid:
            reviews.append({'aid': aid, 'items': [it['id'] for it in items]})
    except Exception as e:
        msg = str(e)
        # 可重试 = 风控/限流这类「等一会儿就过」的错（upload.RetryableError 的 retryable 字段）。
        # 其它错（参数错、文件丢了、cookie 失效）照旧当终态失败，绝不无脑重投。
        retryable = up.is_retryable(e)
        if retryable:
            log('投稿被限流：%s（等冷却结束后自动重试，已上传的分P 不会重传）', msg)
        else:
            log('投稿失败：%s', msg)
        code = getattr(e, 'code', None)
        retry_after = int(getattr(e, 'retry_after', 0) or 0)
        for it in items:
            attempts = int(it.get('attempts') or 0) + 1
            store.queue_update(it['id'], {
                'status': 'failed', 'error': msg, 'failedAt': time.time(),
                # retryable 是重投白名单的依据：daemon 的 _queue_retry_worker 只自动
                # 捡这一类（外加历史数据里能认出 21070 的老条目）
                'retryable': retryable, 'retryAfter': retry_after, 'errorCode': code,
                'attempts': attempts,
            })
            store.set_upload_status(it['id'], {
                'phase': 'failed', 'note': msg,
                'retryable': retryable, 'attempts': attempts})
            failed.append(it['id'])
    return {'done': done, 'failed': failed, 'retryable': retryable,
            'reviews': reviews}
