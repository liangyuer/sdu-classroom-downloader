import asyncio
import json
import os
import time
from contextlib import contextmanager
from pathlib import Path
import shutil

from playwright.async_api import async_playwright, Error as PlaywrightError
from rich.console import Console

from .config import ORIGIN, VOD_PAGE, API
from .security import check_private, private_dir, safe_url, shape, write_json

console = Console()


class Recorder:
    def __init__(self):
        self.events = []
        self.headers = {}
        self.pending = set()

    def attach(self, context):
        def response(resp):
            task = asyncio.create_task(self.record(resp))
            self.pending.add(task)
            task.add_done_callback(self.pending.discard)
        context.on("response", response)

    async def record(self, resp):
        try:
            url = resp.url
            if not url.startswith(API + "/"):
                return
            request = resp.request
            headers = await request.all_headers()
            for key in ("jwt-token", "tenantid"):
                if headers.get(key):
                    self.headers[key] = headers[key]
            route = safe_url(url)
            if len(self.events) >= 1500 or route == "<other>" or request.method not in {"GET", "POST", "HEAD", "OPTIONS"}:
                return
            entry = {"method": request.method, "route": route, "status": resp.status}
            ct = resp.headers.get("content-type", "").split(";")[0]
            if (request.resource_type in {"xhr", "fetch"} and "json" in ct
                    and int(resp.headers.get("content-length", "0")) < 3_000_000):
                body = await resp.body()
                if len(body) < 3_000_000:
                    entry["response_shape"] = shape(json.loads(body))
            if entry not in self.events:
                self.events.append(entry)
        except (PlaywrightError, ValueError, json.JSONDecodeError):
            pass

    async def flush(self):
        if self.pending:
            await asyncio.gather(*list(self.pending), return_exceptions=True)


async def save_session(context, recorder, cfg):
    # Never export a full browser snapshot or cookies scoped to the CAS host.
    cookies = await context.cookies([API + "/authority/me", API + "/v1/list/termYear", ORIGIN + "/"])
    headers = {key: recorder.headers[key] for key in ("jwt-token", "tenantid") if key in recorder.headers}
    write_json(cfg.auth / "session.json", {"storage": {"cookies": cookies}, "headers": headers}, private=True)


async def authenticated(context, recorder):
    headers = dict(recorder.headers)
    for page in context.pages:
        if page.url.startswith(ORIGIN + "/"):
            try:
                values = await page.evaluate("""() => {
                    const entries = [...Object.entries(sessionStorage), ...Object.entries(localStorage)];
                    const read = suffix => entries.find(([k,v]) => k.endsWith(suffix) && v)?.[1];
                    return {'jwt-token': read('_STORAGE_KEY_JWT_TOKEN'), tenantid: read('_STORAGE_KEY_TENANT_ID')};
                }""")
                if values.get("jwt-token"):
                    headers["jwt-token"] = values["jwt-token"]
                if values.get("tenantid"):
                    headers.setdefault("tenantid", values["tenantid"])
            except PlaywrightError:
                continue
    try:
        resp = await context.request.get(API + "/authority/me", headers=headers, timeout=8000, max_redirects=0)
        if resp.status != 200:
            return False
        data = await resp.json()
        result = data.get("result", data) if isinstance(data, dict) else {}
        if isinstance(data,dict) and data.get("status") == 200 and isinstance(result, dict) and result.get("user"):
            recorder.headers.update(headers)
            return True
    except (PlaywrightError, ValueError):
        pass
    return False


@contextmanager
def auth_lock(base):
    """Serialize login and logout. OS releases this lock even on a crash."""
    private_dir(base)
    path = base / ".sdu-vod-login.lock"
    with path.open("a+b") as file:
        try:
            if os.name == "nt":
                import msvcrt
                file.seek(0)
                msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise ValueError("已有登录或诊断窗口正在使用本地会话，请先关闭") from None
        yield


def logout(cfg, *, legacy=False):
    root = Path(".sdu-vod") if legacy else cfg.auth
    if not root.exists() and not root.is_symlink():
        return
    check_private(root)
    with auth_lock(root if legacy else root.parent):
        session = root / "session.json"
        profile = root / "browser"
        if legacy:
            if not session.exists() and not profile.exists():
                return
            if not (root / "jobs.sqlite3").is_file() and not session.exists():
                raise ValueError("无法确认旧版目录归属，已取消清理")
            if session.exists():
                check_private(session, directory=False)
                data = json.loads(session.read_text(encoding="utf8"))
                if not isinstance(data, dict) or not {"storage", "session_storage", "saved_at"} <= data.keys():
                    raise ValueError("无法确认旧版会话归属，已取消清理")
            if profile.exists() and not (profile / "Local State").is_file():
                raise ValueError("无法确认旧版专用浏览器目录，已取消清理")
        elif not (root / ".managed").is_file():
            raise ValueError("此目录缺少应用标记，已取消清理")
        targets = [profile] if legacy else [profile, root / "tmp"]
        for path in targets:
            if path.exists() or path.is_symlink():
                check_private(path)
                if path.resolve().parent != root.resolve() or path.is_mount():
                    raise ValueError("拒绝清理指向其他位置的目录")
        session.unlink(missing_ok=True)
        for path in targets:
            if path.exists():
                shutil.rmtree(path)


async def browse(cfg, **options):
    root = cfg.auth
    with auth_lock(root.parent):
        fresh = not root.exists()
        private_dir(root)
        marker = root / ".managed"
        if fresh:
            marker.touch(mode=0o600, exist_ok=False)
        if not marker.is_file():
            raise ValueError("登录目录缺少应用标记，请选用新的私有目录")
        ignore = root / ".gitignore"
        if not ignore.exists():
            with ignore.open("x", encoding="ascii") as file:
                file.write("*\n")
        private_dir(root / "browser")
        private_dir(root / "tmp")
        # Playwright's Node driver also creates temporary files before Chrome starts.
        keys = ("TMPDIR", "TEMP", "TMP") if os.name == "nt" else ("TMPDIR",)
        previous = {key: os.environ.get(key) for key in keys}
        try:
            for key in keys:
                os.environ[key] = str((root / "tmp").resolve())
            return await _browse(cfg, **options)
        finally:
            for key, value in previous.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value


async def _browse(cfg, *, diagnose=False, seconds=900, url=VOD_PAGE, stop_file=None):
    recorder = Recorder()
    logged_in = False
    async with async_playwright() as pw:
        launch = {"headless": False, "accept_downloads": False}
        launch["args"] = ["--restore-last-session"]
        if cfg.channel != "chromium":
            launch["channel"] = cfg.channel
        context = await pw.chromium.launch_persistent_context(str((cfg.auth / "browser").resolve()), **launch)
        recorder.attach(context)
        # Chrome's dedicated profile retains SSO. Do not inject stale tokens into
        # every navigation, which could replace the newly issued CAS session.
        page = context.pages[0] if context.pages else await context.new_page()
        console.print("已打开独立浏览器。请在学校统一认证页面手动登录，无需提供密码或 Cookie。")
        if diagnose:
            console.print("请打开课程列表、进入一门课并播放一节回放；切换教师/PPT画面。诊断结束前请保留浏览器。")
        try:
            await page.goto(url, wait_until="domcontentloaded", timeout=60000)
            deadline = time.monotonic() + seconds
            last_check = 0.0
            while time.monotonic() < deadline and context.pages:
                if stop_file and stop_file.exists():
                    break
                if time.monotonic() - last_check > 5:
                    last_check = time.monotonic()
                    if await authenticated(context, recorder):
                        if not logged_in:
                            console.print("[green]录播平台身份检查通过。[/green]")
                        logged_in = True
                        await save_session(context, recorder, cfg)
                        if not diagnose:
                            break
                await asyncio.sleep(0.5)
        except PlaywrightError:
            console.print("浏览器连接结束或页面加载失败。")
        finally:
            await recorder.flush()
            await context.close()
    if not logged_in:
        console.print("[yellow]尚未确认录播平台登录成功。CAS 登录状态不能代替平台身份检查。[/yellow]")
    if diagnose:
        output = cfg.home / "diagnostics" / "network.redacted.json"
        write_json(output, {"version": 2, "events": recorder.events}, private=True)
        console.print("诊断文件：", str(output))
    return logged_in
