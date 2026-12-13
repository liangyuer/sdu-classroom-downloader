"""One audio file per replay, original AAC in M4A by default."""
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone, timedelta
from pathlib import Path
import shutil
import json
import math
from urllib.parse import urlsplit
import subprocess
from threading import Event

import httpx
from rich.progress import Progress, TextColumn, BarColumn, DownloadColumn, TimeRemainingColumn

from .api import Platform, VodError, LoginRequired, PermissionDenied, SchemaChanged
from .download import Journal, job_lock, console
from .mp4audio import LocalSource, RangeSource, extract, DownloadCancelled, NoAudioTrack, read_movie, audio_plan
from .security import filename, file_hash, write_json


def probe_audio(path, cfg):
    try:
        result = subprocess.run([cfg.ffprobe,"-v","error","-show_entries","format=duration:stream=codec_type,codec_name,duration,sample_rate,channels","-of","json",str(path.resolve())],capture_output=True,timeout=120)
    except FileNotFoundError:
        raise VodError("请安装 FFmpeg/ffprobe 或配置其路径") from None
    if result.returncode:
        raise VodError("音频文件无法被 ffprobe 正常解析")
    try:
        data = json.loads(result.stdout)
        duration = float(data.get("format",{}).get("duration",0))
    except (ValueError,TypeError,AttributeError):
        raise VodError("音频探测返回了无效时长或无效格式") from None
    streams = data.get("streams",[])
    if not streams or any(x.get("codec_type") != "audio" for x in streams):
        raise VodError("音频结果缺少音轨或意外包含视频轨，未标记完成")
    if not math.isfinite(duration) or duration <= 0:
        raise VodError("音频时长无效")
    return data


def initial_detail(platform, vid, retries, cancel):
    for attempt in range(retries+1):
        try:
            return platform.detail(vid)
        except (LoginRequired, PermissionDenied, SchemaChanged):
            raise
        except (httpx.HTTPError, VodError):
            if attempt == retries:
                raise
            if cancel.wait(min(2**attempt,15)):
                raise DownloadCancelled("已停止下载")


def audio_job(cfg,row,name,journal,progress,*,force=False,view=None,fmt="m4a",cancel=None):
    vid = str(row["id"])
    platform = Platform(cfg)
    key,task = None,None
    cancel = cancel or Event()
    try:
        if cancel is not None and cancel.is_set():
            raise DownloadCancelled("音频队列已中断")
        detail = initial_detail(platform,vid,cfg.retries,cancel)
        cid = str(detail["teclId"])
        if row.get("teclId") is not None and str(row["teclId"]) != cid:
            raise SchemaChanged("回放与所选教学班不匹配")
        folder = cfg.output / (filename(name)+"__"+filename(cid,30))
        folder.mkdir(parents=True,exist_ok=True)
        title = str(detail.get("courName") or detail.get("subjName") or "课堂回放")
        when = detail.get("courBeginTime") or row.get("courBeginTime")
        if isinstance(when,(int,float)):
            when = datetime.fromtimestamp(when/1000,timezone(timedelta(hours=8))).isoformat()
        day = str(when or "日期未知")[:10]
        variant = "" if view is None else f"_view{view}"
        stem = folder / f"{filename(day)}_{filename(title,55)}__{filename(vid,20)}{variant}"
        output = stem.with_name(stem.name+"."+fmt)
        def output_key(kind):
            return journal.destination_key(f"audio:{cid}:{vid}:{kind}{variant}",stem.with_name(stem.name+"."+kind))
        key = output_key(fmt)
        if not force and journal.complete(key,output):
            console.print(f"跳过已校验音频：回放 {vid}")
            return {"status":"skipped","id":vid}
        journal.mark(key,"running")
        task = progress.add_task(f"音频 {vid}",total=None)
        stats = {}
        for attempt in range(cfg.retries+1):
            try:
                if attempt:
                    detail = platform.detail(vid)
                candidates = platform.streams(detail)
                if view is not None:
                    candidates = [x for x in candidates if x["view"] == view]
                else:
                    # The observed PPT recording contains the same classroom audio; keep one copy.
                    candidates.sort(key=lambda x:(x["view"] != 3,x["view"]))
                if not candidates:
                    raise VodError("没有符合所选 viewNum 的画面音源")
                source = None
                for selected in candidates:
                    media = selected.get("playback_url")
                    parsed = urlsplit(media or "")
                    if parsed.scheme != "https" or parsed.netloc != "kdzdb.wh.sdu.edu.cn" or not parsed.path.lower().endswith(".mp4"):
                        raise SchemaChanged("当前音频引擎仅适配本平台返回的同源、未加密MP4；不猜测替代地址")
                    # Reuse existing local originals or M4A when available.
                    local_keys = [f"{cid}:{vid}:{selected['view']}:{selected['id']}"]
                    if fmt == "mp3":
                        local_keys.insert(0,output_key("m4a"))
                    source = None
                    for local_key in local_keys:
                        if not journal.complete(local_key):
                            continue
                        for entry in journal.outputs(local_key):
                            path = Path(entry["path"])
                            if path.is_file() and path.stat().st_size == entry["size"]:
                                source = LocalSource(path)
                                break
                        if source:
                            break
                    if source is None:
                        source = RangeSource(platform,media)
                    try:
                        ftyp,moov = read_movie(source)
                        audio_plan(ftyp,moov,source.total)
                    except NoAudioTrack:
                        source = None
                        continue
                    break
                if source is None:
                    raise VodError("获准访问的画面均未提供已适配音轨")
                stage = stem.with_name(stem.name+".audio-stage.m4a")
                stats = extract(source,stage,progress,task,cancel)
                probe_audio(stage,cfg)
                if fmt == "m4a":
                    # The observed source has occasional duplicate DTS values. The MP4 muxer
                    # normalizes these while copying every AAC packet without re-encoding.
                    temp = output.with_name(output.stem+".remuxing.m4a")
                    result = subprocess.run([cfg.ffmpeg,"-nostdin","-v","error","-y","-i",str(stage.resolve()),"-map","0:a:0","-c:a","copy","-movflags","+faststart",str(temp.resolve())],capture_output=True)
                    if result.returncode:
                        raise VodError("M4A 封装失败；音轨中间文件已保留")
                    probe_audio(temp,cfg)
                    temp.replace(output)
                    stage.unlink()
                else:
                    temp = output.with_name(output.stem+".encoding.mp3")
                    result = subprocess.run([cfg.ffmpeg,"-nostdin","-v","error","-y","-i",str(stage.resolve()),"-map","0:a:0","-vn","-af","aresample=async=1:first_pts=0","-c:a","libmp3lame","-q:a","2",str(temp.resolve())],capture_output=True)
                    if result.returncode:
                        raise VodError("MP3 转码失败；无损音频中间文件已保留")
                    probe_audio(temp,cfg)
                    temp.replace(output)
                    stage.unlink()
                info = probe_audio(output,cfg)
                entry = {"path":str(output.resolve()),"size":output.stat().st_size,"sha256":file_hash(output),"probe":info,"source_view":selected["view"]}
                formats = {fmt:[entry]}
                other = "mp3" if fmt=="m4a" else "m4a"
                other_key = output_key(other)
                if journal.complete(other_key,stem.with_name(stem.name+"."+other)):
                    formats[other] = journal.outputs(other_key)
                # Only the private SQLite journal needs absolute paths.
                formats = {kind: [{**item, "path": Path(item["path"]).name} for item in entries]
                           for kind, entries in formats.items()}
                write_json(folder/("metadata_"+filename(vid)+variant+".audio.json"),{"id":vid,"course_id":cid,"course":name,"title":title,"date":when,"source_view":selected["view"],"format":fmt,"outputs":[item for values in formats.values() for item in values],"formats":formats,"transfer":stats,"source":"authorized course_vod_urls; credentials and media URLs omitted"})
                journal.mark(key,"complete",[entry])
                return {"status":"complete","id":vid,"output":str(output)}
            except (LoginRequired,PermissionDenied,SchemaChanged,DownloadCancelled):
                raise
            except (VodError,httpx.HTTPError,OSError,subprocess.TimeoutExpired) as exc:
                if attempt == cfg.retries:
                    raise VodError(f"回放 {vid} 音频提取失败（{type(exc).__name__}）；已保留可恢复的音频分块") from None
                if cancel.wait(min(2**attempt,15)):
                    raise DownloadCancelled("已停止下载")
    except Exception as exc:
        if key:
            journal.mark(key,"interrupted" if isinstance(exc,DownloadCancelled) else "failed",error=type(exc).__name__)
        raise
    finally:
        if task is not None:
            progress.remove_task(task)
        platform.close()


def run_audio_downloads(cfg,items,force=False,view=None,fmt="m4a",*,failed_items=None):
    if not shutil.which(cfg.ffprobe) or not shutil.which(cfg.ffmpeg):
        raise VodError("需要安装 FFmpeg/ffprobe 或配置其路径")
    failed,complete,skipped = 0,0,0
    cancel = Event()
    with job_lock(cfg.home):
        journal = Journal(cfg.home)
        with Progress(TextColumn("{task.description}"),BarColumn(),DownloadColumn(),TimeRemainingColumn(),console=console) as progress:
            with ThreadPoolExecutor(max_workers=cfg.concurrency) as pool:
                tasks = {pool.submit(audio_job,cfg,row,name,journal,progress,force=force,view=view,fmt=fmt,cancel=cancel):(row,name) for row,name in items}
                try:
                    for future in as_completed(tasks):
                        try:
                            result = future.result()
                            complete += result["status"] == "complete"
                            skipped += result["status"] == "skipped"
                        except LoginRequired:
                            cancel.set()
                            for pending in tasks:
                                pending.cancel()
                            raise
                        except (VodError,httpx.HTTPError,OSError,subprocess.TimeoutExpired) as exc:
                            row,name = tasks[future]
                            if failed_items is not None:
                                failed_items.append((row,name))
                            reason = str(exc) if isinstance(exc,VodError) else type(exc).__name__
                            console.print(f"回放 {row['id']} 失败（{reason}）",markup=False)
                            failed += 1
                except KeyboardInterrupt:
                    cancel.set()
                    for pending in tasks:
                        pending.cancel()
                    raise
    console.print(f"音频队列结束：新完成 {complete} 节，跳过 {skipped} 节，失败 {failed} 节。")
    return failed
