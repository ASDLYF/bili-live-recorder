"""夸克网盘：凭据、目录解析、上传封装。

底层复用仓库自带的 quark_upload.Quark（纯标准库实现，HTTP 走 http_util）。
这里只做三件事：读写 cookie、把 `/a/b/c` 这样的路径解析成 pdir_fid、把上传包一层。
"""
import os

from quark_upload import Quark, QuarkError  # noqa: F401  (QuarkError 供上层捕获)

BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
COOKIE_FILE = os.path.join(BACKEND_DIR, 'quark_cookie.txt')

ROOT_FID = '0'


class QuarkNotReady(Exception):
    """cookie 没配或格式不对，属于「用户还没准备好」，不是上传失败。"""


def cookie_path():
    return COOKIE_FILE


def load_cookie():
    """环境变量 QUARK_COOKIE 优先，其次 backend/quark_cookie.txt。"""
    v = (os.environ.get('QUARK_COOKIE') or '').strip()
    if not v and os.path.exists(COOKIE_FILE):
        with open(COOKIE_FILE, encoding='utf-8') as f:
            v = ' '.join(l.strip() for l in f if l.strip() and not l.strip().startswith('#'))
    if not v:
        raise QuarkNotReady('还没填夸克 cookie：在设置里粘贴，或写入 %s' % COOKIE_FILE)
    if '__puus' not in v:
        raise QuarkNotReady('夸克 cookie 不完整：必须含 __puus 字段（F12 → Network 里复制整行）')
    return v


def save_cookie(text):
    """整行 cookie 落盘（600 权限）。返回写入路径。"""
    text = ' '.join(l.strip() for l in (text or '').splitlines()
                    if l.strip() and not l.strip().startswith('#'))
    if '__puus' not in text:
        raise QuarkNotReady('夸克 cookie 不完整：必须含 __puus 字段')
    fd = os.open(COOKIE_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, 'w', encoding='utf-8') as f:
        f.write(text + '\n')
    return COOKIE_FILE


def client():
    return Quark(load_cookie())


def _is_dir(it):
    return bool(it.get('dir'))


def find_subdir(q, parent_fid, name):
    for it in q.list_all(parent_fid, size=100, sub_dirs=1):
        if it.get('file_name') == name and _is_dir(it):
            return it
    return None


def list_dirs(q, fid=ROOT_FID):
    """列某个目录下的子文件夹（给前端做目录选择器）。"""
    out = []
    for it in q.list_all(fid, size=100, sub_dirs=1):
        if _is_dir(it):
            out.append({'name': it.get('file_name'), 'fid': it.get('fid')})
    out.sort(key=lambda x: x['name'] or '')
    return out


def list_remote_files(q, fid):
    """列目录下的文件（非文件夹），用于上传后回查。"""
    return [it for it in q.list_all(fid, size=100, sub_dirs=0) if not _is_dir(it)]


def resolve_path(q, path, create=True):
    """`/A/B` → pdir_fid。逐级找同名目录，找不到就建（create=False 时报错）。"""
    raw = (path or '').replace('\\', '/').strip()
    parts = [p.strip() for p in raw.split('/') if p.strip()]
    cur, created = ROOT_FID, []
    for part in parts:
        it = find_subdir(q, cur, part)
        if it:
            cur = it['fid']
            continue
        if not create:
            raise QuarkError('目录不存在：%s' % part)
        cur = q.ensure_dir(cur, part)
        created.append(part)
    return {'fid': cur, 'path': '/'.join(parts), 'name': parts[-1] if parts else '根目录',
            'created': created}


def account_info(q):
    """容量信息，用于设置页展示「已用 / 总量」。"""
    try:
        d = q.member()
    except Exception:
        return {}
    data = (d or {}).get('data') or {}
    return {
        'nickname': data.get('nickname') or '',
        'total': data.get('total_capacity') or 0,
        'used': data.get('use_capacity') or 0,
    }


def upload_file(q, local_path, pdir_fid, name=None, concurrency=4, log=print, on_progress=None):
    """上传单个文件到 pdir_fid。返回底层结果字典。"""
    return q.upload(local_path, pdir_fid, name=name, concurrency=concurrency,
                    log=log, on_progress=on_progress)
