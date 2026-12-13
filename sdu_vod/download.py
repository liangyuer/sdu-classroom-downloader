"""Conservative downloader: official download endpoint, scoped cookies, validated resume."""
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager
import json
import hashlib
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import time
from urllib.parse import urljoin, urlsplit
import zipfile

import httpx
from rich.console import Console
from rich.progress import Progress, BarColumn, DownloadColumn, TransferSpeedColumn, TimeRemainingColumn, TextColumn

from .api import Platform, VodError, LoginRequired, PermissionDenied, SchemaChanged
from .security import file_hash, filename, private_dir, write_json

console = Console()


class OfficialDownloadUnavailable(VodError):
    """Only the one exact, live-verified server-side URL construction error."""


@contextmanager
def job_lock(home):
    private_dir(home)
    path = home / "download.lock"
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        raise VodError("已有下载进程或遗留锁。确认没有下载进程后，删除私有目录中的 download.lock 再重试") from None
    try:
        os.write(fd, str(os.getpid()).encode())
        os.close(fd)
        yield
    finally:
        path.unlink(missing_ok=True)


class Journal:
    def __init__(self, home):
        private_dir(home)
        self.path = home / "jobs.sqlite3"
        with self.connect() as db:
            db.execute("CREATE TABLE IF NOT EXISTS jobs (key TEXT PRIMARY KEY, status TEXT NOT NULL, outputs TEXT, error TEXT, updated REAL)")

    @contextmanager
    def connect(self):
        # sqlite3's context manager commits/rolls back but does not close the file.
        db = sqlite3.connect(self.path, timeout=30)
        try:
            with db:
                yield db
        finally:
            db.close()

    def mark(self, key, status, outputs=None, error=None):
        with self.connect() as db:
            db.execute("INSERT OR REPLACE INTO jobs VALUES (?, ?, ?, ?, ?)", (key, status, json.dumps(outputs or [], ensure_ascii=False), error, time.time()))

    def destination_key(self, base, output):
        """Retain existing job IDs while keeping separate destinations independent."""
        entries = self.outputs(base)
        target = os.path.normcase(str(output.resolve()))
        suffix = hashlib.sha256(target.encode()).hexdigest()[:16]
        scoped = f"{base}:{suffix}"
        if self.outputs(scoped) or (entries and Path(entries[0]["path"]) != output.resolve()):
            return scoped
        return base

    def complete(self, key, output_path=None):
        with self.connect() as db:
            row = db.execute("SELECT status, outputs FROM jobs WHERE key=?", (key,)).fetchone()
        if not row or row[0] != "complete":
            return False
        for output in json.loads(row[1]):
            p = Path(output["path"])
            if output_path is not None and p != output_path.resolve():
                return False
            if not p.is_file() or p.stat().st_size != output["size"] or file_hash(p) != output["sha256"]:
                return False
        return bool(json.loads(row[1]))

    def outputs(self, key):
        with self.connect() as db:
            row = db.execute("SELECT outputs FROM jobs WHERE key=?", (key,)).fetchone()
        return json.loads(row[0]) if row else []

    def summary(self):
        with self.connect() as db:
            return db.execute("SELECT key,status,error FROM jobs ORDER BY updated DESC").fetchall()


def probe(path, ffprobe="ffprobe"):
    try:
        proc = subprocess.run([ffprobe, "-v", "error", "-show_entries", "format=duration:stream=codec_type,codec_name,duration", "-of", "json", str(path.resolve())], capture_output=True, timeout=120)
    except FileNotFoundError:
        raise VodError("找不到 ffprobe；安装 FFmpeg 或设置 config.toml 中的 ffprobe") from None
    except subprocess.TimeoutExpired:
        raise VodError("视频探测超时，文件未标记完成") from None
    if proc.returncode != 0:
        raise VodError("ffprobe 无法解析下载结果，文件未标记完成")
    result = json.loads(proc.stdout)
    if not any(x.get("codec_type") == "video" for x in result.get("streams", [])):
        raise VodError("下载结果不含可识别视频流")
    return result


def _open_stream(platform, url, headers):
    # Do not allow httpx to forward jwt-token through redirects.
    current = url
    for _ in range(9):
        request = platform.client.build_request("GET", current, headers={**platform.headers_for(current), **headers})
        response = platform.client.send(request, stream=True)
        if response.status_code not in {301, 302, 303, 307, 308}:
            return response
        target = urljoin(current, response.headers.get("location", ""))
        response.close()
        p = urlsplit(target)
        if p.scheme != "https" or p.username or p.password:
            raise VodError("下载重定向不是安全 HTTPS 地址；已停止")
        if p.hostname == "pass.sdu.edu.cn" or "/cas/" in p.path:
            raise LoginRequired("下载跳转统一认证；请重新 login")
        current = target
    raise VodError("下载重定向次数过多")


def fetch_file(platform, url, target, progress=None, task=None):
    while not _fetch_chunk(platform, url, target, progress, task):
        pass
    return target


def _fetch_chunk(platform, url, target, progress=None, task=None):
    part = target.with_suffix(".part")
    state_path = target.with_suffix(".resume.json")
    state = json.loads(state_path.read_text(encoding="utf-8")) if state_path.exists() else {}
    size = part.stat().st_size if part.exists() else 0
    validator = state.get("etag") or state.get("last_modified")
    headers = {"Accept-Encoding": "identity"}
    if size and validator:
        headers["If-Range"] = validator
    else:
        size = 0
    # Verified site behaviour: a full-body GET stalls, while finite Range requests stream.
    # Bounded chunks also limit retry cost and keep each signed-URL request short.
    headers["Range"] = f"bytes={size}-{size + 8 * 1024 * 1024 - 1}"
    response = _open_stream(platform, url, headers)
    try:
        if response.status_code == 401:
            raise LoginRequired("下载会话失效；请重新 login")
        if response.status_code == 403:
            raise PermissionDenied("平台禁止保存此回放；不会改用播放地址绕过下载限制")
        if response.status_code == 416:
            # A stale checkpoint is not evidence that the file is complete.
            part.unlink(missing_ok=True)
            state_path.unlink(missing_ok=True)
            raise VodError("断点范围已失效，已清理断点；下次重试将完整下载")
        if response.status_code not in {200, 206}:
            raise VodError(f"下载返回 HTTP {response.status_code}")
        content_type = response.headers.get("content-type", "").lower()
        if "json" in content_type:
            body = b""
            for chunk in response.iter_bytes(4096):
                body += chunk
                if len(body) > 65536:
                    raise SchemaChanged("下载返回过大的 JSON 响应，已停止")
            try:
                error = json.loads(body)
            except ValueError:
                raise SchemaChanged("下载返回无效 JSON") from None
            if error.get("status") == 401:
                raise LoginRequired("下载登录已过期")
            if error.get("status") == 403:
                raise PermissionDenied("平台禁止下载；不使用播放地址代替")
            if url.startswith("https://kdzdb.wh.sdu.edu.cn/jy-application-vod-he/v1/vod/files?") and error.get("status") == 500 and error.get("message") == "url can't be null":
                raise OfficialDownloadUnavailable("平台正式下载接口发生已确认的 URL 构造错误")
            raise SchemaChanged("下载接口返回未适配 JSON；请运行 diagnose")
        if any(x in content_type for x in ("text/html", "text/xml")):
            raise SchemaChanged("下载接口返回网页/JSON/XML，尚需登录诊断确认响应；未保存为视频")
        etag = response.headers.get("etag")
        if etag and etag.startswith("W/"):
            etag = None
        modified = response.headers.get("last-modified")
        length = response.headers.get("content-length")
        length = int(length) if length and length.isdecimal() else None
        total = length
        expected_end = length
        if response.status_code == 206:
            match = re.fullmatch(r"bytes (\d+)-(\d+)/(\d+)", response.headers.get("content-range", ""))
            if not match or int(match[1]) != size or int(match[2]) < size or int(match[2]) >= int(match[3]):
                raise VodError("服务端 Content-Range 不匹配；拒绝拼接文件")
            if state.get("etag") and etag != state["etag"]:
                part.unlink(missing_ok=True)
                state_path.unlink(missing_ok=True)
                raise VodError("远端资源已改变，已清理旧断点")
            if not state.get("etag") and validator and modified != validator:
                part.unlink(missing_ok=True)
                state_path.unlink(missing_ok=True)
                raise VodError("远端 Last-Modified 已改变，已清理旧断点")
            total = int(match[3])
            expected_end = int(match[2]) + 1
            if length is not None and int(match[2]) - size + 1 != length:
                raise VodError("分段长度不匹配")
        else:
            size = 0  # Range ignored or If-Range failed: safely overwrite.
        write_json(state_path, {"etag": etag, "last_modified": modified, "total": total}, private=False)
        if progress:
            progress.update(task, total=total, completed=size)
        with part.open("ab" if size else "wb") as f:
            for block in response.iter_bytes(256 * 1024):
                f.write(block)
                size += len(block)
                if progress:
                    progress.update(task, completed=size)
        if expected_end is not None and size != expected_end:
            raise VodError("下载长度不完整，已保留断点")
        if total is not None and size < total:
            if not (etag or modified):
                raise VodError("分段响应缺少资源校验标记，不能安全拼接后续分段")
            return False
        if size == 0:
            raise VodError("下载结果为空")
        with part.open("rb") as f:
            head = f.read(512).lstrip()
        if head.startswith((b"<", b"{", b"[", b"#EXTM3U")):
            raise SchemaChanged("正式下载接口未返回视频/ZIP 文件；需诊断响应类型后再适配")
        part.replace(target)
        state_path.unlink(missing_ok=True)
    finally:
        response.close()
    return True


def unpack_and_verify(payload, stem, cfg):
    outputs = []
    if zipfile.is_zipfile(payload):
        with zipfile.ZipFile(payload) as archive:
            files = [x for x in archive.infolist() if not x.is_dir()]
            if not files or len(files) > 100 or sum(x.file_size for x in files) > 1024**4:
                raise VodError("下载压缩包为空或超过安全解包上限")
            if any(x.flag_bits & 1 for x in files):
                raise VodError("下载压缩包已加密；不尝试解密")
            if any(Path(x.filename).suffix.lower() not in {".mp4", ".mkv", ".mov", ".flv", ".ts", ".webm", ".m4v"} for x in files):
                raise SchemaChanged("压缩包含未适配文件类型；保留原包，需检查后处理")
            for index, entry in enumerate(files, 1):
                # Ignore embedded directory names entirely: no Zip Slip or symlink extraction.
                extension = Path(entry.filename).suffix.lower()
                output = stem.with_name(stem.name + (f"_{index:02d}" if len(files) > 1 else "") + extension)
                temp = output.with_suffix(output.suffix + ".extracting")
                with archive.open(entry) as src, temp.open("wb") as dst:
                    shutil.copyfileobj(src, dst, 1024*1024)
                info = probe(temp, cfg.ffprobe)
                temp.replace(output)
                outputs.append((output, info))
        payload.unlink()
    else:
        info = probe(payload, cfg.ffprobe)
        # ffprobe identifies the container regardless of the temporary .payload suffix.
        with payload.open("rb") as f:
            head = f.read(16)
        extension = ".mp4" if head[4:8] == b"ftyp" else ".mkv" if head.startswith(b"\x1aE\xdf\xa3") else ".flv" if head.startswith(b"FLV") else ".ts" if head.startswith(b"G") else None
        if extension is None:
            raise SchemaChanged("视频容器未适配，保留 payload，避免错误命名")
        output = stem.with_name(stem.name + extension)
        payload.replace(output)
        outputs.append((output, info))
    return [{"path": str(path.resolve()), "size": path.stat().st_size, "sha256": file_hash(path), "probe": info} for path, info in outputs]


def download_video(cfg, row, course, journal, progress, *, force=False, views=None):
    video_id = str(row["id"])
    platform = Platform(cfg)
    try:
        detail = platform.detail(video_id)  # Always refresh; never reuse signed URLs from cache.
        title = str(detail.get("courName") or row.get("courName") or row.get("subjName") or "课堂回放")
        cid = str(detail.get("teclId"))
        folder = cfg.output / (filename(course) + "__" + filename(cid, 30))
        folder.mkdir(parents=True, exist_ok=True)
        raw_date = detail.get("courBeginTime") or row.get("courBeginTime") or "日期未知"
        if isinstance(raw_date, (int,float)):
            from datetime import datetime, timezone, timedelta
            raw_date = datetime.fromtimestamp(raw_date / 1000, timezone(timedelta(hours=8))).isoformat()
        raw_date = str(raw_date)
        date = filename(raw_date[:10])
        all_outputs = []
        for stream in platform.streams(detail):
            if views is not None and stream["view"] not in views:
                continue
            key = f"{cid}:{video_id}:{stream['view']}:{stream['id']}"
            if not force and journal.complete(key) and all(Path(item["path"]).parent == folder.resolve() for item in journal.outputs(key)):
                console.print(f"跳过已校验文件：回放 {video_id} / {stream['label']}")
                all_outputs.extend(journal.outputs(key))
                continue
            stem = folder / f"{date}_{filename(title,55)}__{filename(video_id,20)}_{stream['label']}_{filename(stream['id'],20)}"
            task = progress.add_task(f"{video_id} {stream['label']}", total=None)
            journal.mark(key, "running")
            succeeded = False
            for attempt in range(cfg.retries + 1):
                try:
                    payload = stem.with_name(stem.name + ".payload")
                    if force and attempt == 0:
                        payload.unlink(missing_ok=True)
                        payload.with_suffix(".part").unlink(missing_ok=True)
                        payload.with_suffix(".resume.json").unlink(missing_ok=True)
                    if not payload.exists():
                        try:
                            fetch_file(platform, stream["url"], payload, progress, task)
                        except OfficialDownloadUnavailable:
                            media = stream.get("playback_url")
                            parts = urlsplit(media or "")
                            if parts.scheme != "https" or parts.hostname != "kdzdb.wh.sdu.edu.cn" or not parts.path.lower().endswith(".mp4"):
                                raise SchemaChanged("平台下载入口失效且未提供已适配的同源 MP4；已停止")
                            console.print(f"回放 {video_id}：正式入口发生已知服务端错误，使用本次详情返回的授权 MP4（地址不记录）。")
                            fetch_file(platform, media, payload, progress, task)
                    outputs = unpack_and_verify(payload, stem, cfg)
                    journal.mark(key, "complete", outputs)
                    all_outputs.extend(outputs)
                    succeeded = True
                    break
                except (LoginRequired, PermissionDenied, SchemaChanged) as exc:
                    journal.mark(key, "failed", error=str(exc))
                    raise
                except (VodError, httpx.HTTPError, OSError, zipfile.BadZipFile) as exc:
                    # Exception text from HTTP/FFmpeg may contain signed URLs: do not persist it.
                    journal.mark(key, "failed", error=type(exc).__name__)
                    if attempt == cfg.retries:
                        raise VodError(f"回放 {video_id} / {stream['label']} 下载失败，已保留可恢复文件（{type(exc).__name__}）") from None
                    time.sleep(min(2 ** attempt, 15))
                    detail = platform.detail(video_id)
                    stream = next((x for x in platform.streams(detail) if x["id"] == stream["id"]), None)
                    if stream is None:
                        raise SchemaChanged("重试时画面列表改变；请重新运行下载")
            progress.remove_task(task)
            if not succeeded:
                raise VodError("下载任务未完成")
        # Each video has its own metadata file, so concurrent workers do not overwrite one another.
        write_json(folder / ("metadata_" + filename(video_id) + ".json"), {"id": video_id, "course_id": cid, "course": course, "title": title, "date": raw_date, "outputs": [{**item, "path": Path(item["path"]).name} for item in all_outputs], "source": "platform official /v1/vod/files; URLs and auth omitted"})
        return video_id
    finally:
        platform.close()


def run_downloads(cfg, items, force=False, views=None):
    if not shutil.which(cfg.ffprobe):
        raise VodError("需要先安装 FFmpeg/ffprobe，才能验证文件并标记完成")
    failed = 0
    with job_lock(cfg.home):
        journal = Journal(cfg.home)
        with Progress(TextColumn("{task.description}"), BarColumn(), DownloadColumn(), TransferSpeedColumn(), TimeRemainingColumn(), console=console) as progress:
            with ThreadPoolExecutor(max_workers=cfg.concurrency) as pool:
                tasks = {pool.submit(download_video, cfg, row, name, journal, progress, force=force, views=views): row for row, name in items}
                for future in as_completed(tasks):
                    try:
                        future.result()
                    except LoginRequired:
                        for pending in tasks:
                            pending.cancel()
                        raise
                    except VodError as exc:
                        failed += 1
                        console.print(str(exc), markup=False)
    return failed


def pip_video(cfg, background, inset, output):
    """Explicit local postprocessing; caller selects original files and alignment."""
    for path in (background, inset):
        probe(path, cfg.ffprobe)
    if output.exists():
        raise VodError("画中画输出已存在；请选择新的文件名")
    temporary = output.with_name(output.stem + ".composing.mp4")
    command = [cfg.ffmpeg, "-nostdin", "-v", "error", "-n", "-i", str(background.resolve()), "-i", str(inset.resolve()), "-filter_complex", "[0:v]setpts=PTS-STARTPTS[bg];[1:v]setpts=PTS-STARTPTS,scale=480:-2[small];[bg][small]overlay=W-w-20:H-h-20:shortest=1[v]", "-map", "[v]", "-map", "0:a?", "-c:v", "libx264", "-crf", "20", "-c:a", "aac", "-movflags", "+faststart", str(temporary.resolve())]
    try:
        result = subprocess.run(command, capture_output=True)
    except FileNotFoundError:
        raise VodError("找不到 ffmpeg") from None
    if result.returncode:
        raise VodError("FFmpeg 合成失败；原视频已保留")
    probe(temporary, cfg.ffprobe)
    temporary.replace(output)
