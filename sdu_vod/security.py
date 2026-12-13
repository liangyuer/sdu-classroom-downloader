"""Private session storage and deliberately lossy, shareable diagnostics."""
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import tempfile
from urllib.parse import parse_qsl, urlencode, urlsplit

SENSITIVE = re.compile(r"token|cookie|authorization|password|passwd|secret|signature|signture|ticket|credential|session|csrf|jwt|tenant|user|student|phone|email|teac.*(name|code)|tecCode", re.I)
SAFE_QUERY = {"id", "courseId", "teclId", "teclIds", "acteId", "page.pageIndex", "page.pageSize", "pageIndex", "pageSize", "playType", "page.orders[0].asc", "page.orders[0].field", "courBeginTime", "courEndTime"}
SAFE_KEYS = set("status code data message error timestamp path records rowCount total id courseId courId teclId subjId letiId vodId viewNum page pageIndex pageSize count courseVodViewList url courName teclName subjName teachClassName teachClassCode courBeginTime courEndTime acteBeginDate acteEndDate acyeCode acteTerm verify list roleSigns user rolePerspective roleCode perspectiveTypes tecCode teacNames signature signture jwt_token token refresh_token unknown".split())
SAFE_KEYS.update({"result", "success", "totalCount", "totalPages", "current", "size", "acteId", "vodCount", "courseCount", "teclVodCount", "courVodDown", "courVodOpen"})


def _windows_private(path, create):
    try:
        import ntsecuritycon
        import pywintypes
        import win32api
        import win32con
        import win32security as sec
    except ImportError:
        raise ValueError("Windows 需要 pywin32，请运行 python -m pip install -r requirements.txt") from None

    try:
        token = sec.OpenProcessToken(win32api.GetCurrentProcess(), win32con.TOKEN_QUERY)
        try:
            sid = sec.GetTokenInformation(token, sec.TokenUser)[0]
        finally:
            token.Close()
        flags = sec.DACL_SECURITY_INFORMATION
        if create:
            acl = sec.ACL()
            inheritance = win32con.OBJECT_INHERIT_ACE | win32con.CONTAINER_INHERIT_ACE
            acl.AddAccessAllowedAceEx(sec.ACL_REVISION, inheritance, ntsecuritycon.FILE_ALL_ACCESS, sid)
            sec.SetNamedSecurityInfo(str(path), sec.SE_FILE_OBJECT,
                                     flags | sec.PROTECTED_DACL_SECURITY_INFORMATION, None, None, acl, None)
        descriptor = sec.GetNamedSecurityInfo(str(path), sec.SE_FILE_OBJECT,
                                               flags | sec.OWNER_SECURITY_INFORMATION)
        acl = descriptor.GetSecurityDescriptorDacl()
        if descriptor.GetSecurityDescriptorOwner() != sid or acl is None or not acl.GetAceCount():
            return False
        trusted = [sid, sec.CreateWellKnownSid(sec.WinLocalSystemSid),
                   sec.CreateWellKnownSid(sec.WinBuiltinAdministratorsSid)]
        for index in range(acl.GetAceCount()):
            header, *_, trustee = acl.GetAce(index)
            if header[0] != sec.ACCESS_ALLOWED_ACE_TYPE or trustee not in trusted:
                return False
        return True
    except pywintypes.error:
        raise ValueError("无法核验本机目录访问权限，请使用当前用户独享的本地目录") from None


def check_private(path, *, directory=True, fresh=False):
    info = path.lstat()
    if (getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
            or not (stat.S_ISDIR if directory else stat.S_ISREG)(info.st_mode)
            or (not directory and info.st_nlink != 1)):
        raise ValueError("私有路径类型不符或为链接，已停止操作")
    if os.name == "nt":
        ok = _windows_private(path, fresh)
    else:
        ok = info.st_uid == os.getuid() and not (info.st_mode & 0o077)
    if not ok:
        raise ValueError("私有路径的所有者或权限不安全，请改用当前用户独享的目录")


def private_dir(path: Path):
    try:
        path.mkdir(mode=0o700, parents=True)
    except FileExistsError:
        check_private(path)
    else:
        check_private(path, fresh=True)


def write_json(path: Path, value, private=False):
    if private:
        private_dir(path.parent)
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
    # Unique files, user-only permissions on POSIX, no following a stale .tmp link.
    fd, name = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
    tmp = Path(name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            if private:
                check_private(tmp, directory=False)
            json.dump(value, f, ensure_ascii=False, indent=2)
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def safe_url(url: str):
    """Keep only known route segments; opaque/signed paths and query values are removed."""
    p = urlsplit(url)
    # Only documented business route paths are useful in shared diagnostics.
    routes = {"/v1/list/termYear", "/v1/courseInfo", "/v1/course/verify", "/v1/subject_vod_list", "/v1/group_subject_vod_list", "/v1/vod/files", "/v1/user/teaching_class/t-1", "/v1/course_vod_urls", "/v1/course_vod_videoinfos", "/v1/config/keyValues", "/v1/mediaConfig/resources", "/v1/term_year/date"}
    route = p.path.removeprefix("/jy-application-vod-he")
    if p.hostname != "kdzdb.wh.sdu.edu.cn" or route not in routes | {"/authority/me"}:
        return "<other>"
    keys = sorted({k for k, _ in parse_qsl(p.query, keep_blank_values=True) if k in SAFE_QUERY})
    return route + ("?" + urlencode({key: "<value>" for key in keys}) if keys else "")


def shape(value, key="", depth=0):
    """Only schema names and JSON types. No values, hashes, lengths or cardinalities."""
    if SENSITIVE.search(key):
        return "<redacted>"
    if depth > 12:
        return "<depth-limit>"
    if isinstance(value, dict):
        return {k: shape(v, k, depth+1) for k, v in value.items() if k in SAFE_KEYS}
    if isinstance(value, list):
        return [shape(value[0], key, depth+1)] if value else []
    if isinstance(value, bool):
        return "<boolean>"
    if isinstance(value, (int, float)):
        return "<number>"
    return "<null>" if value is None else "<string>"


def filename(text: str, limit=85):
    text = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", str(text)).strip(" .")[:limit].rstrip(" .")
    if not text or re.fullmatch(r"(?i:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\..*)?", text):
        text = "_" + (text or "未命名")
    return text


def file_hash(path: Path):
    h = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1024*1024), b""):
            h.update(block)
    return h.hexdigest()
