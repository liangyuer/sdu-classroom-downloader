import argparse
import asyncio
from datetime import date
import json
import logging
import sqlite3
import subprocess
from logging.handlers import RotatingFileHandler
from pathlib import Path
import shutil
import sys

import httpx
from playwright.async_api import Error as PlaywrightError
from rich.console import Console
from rich.table import Table

from .api import Platform, VodError, LoginRequired, course_name, detail_ids, filter_dates
from .browser import browse, logout
from .config import Config, ORIGIN, VOD_PAGE
from .download import Journal
from .audio import run_audio_downloads
from .security import private_dir, write_json

console = Console()
logger = logging.getLogger("sdu_vod")


def setup_logging(cfg):
    logger.setLevel(logging.INFO)
    logger.propagate = False
    handler = RotatingFileHandler(cfg.home/"app.log",maxBytes=1024*1024,backupCount=2,encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    logger.handlers.clear()
    logger.addHandler(handler)


def parser():
    p = argparse.ArgumentParser(description="山东大学威海课堂回放音频批量保存（仅当前账号获准访问和保存的资源）")
    p.add_argument("--config", type=Path, default=Path("config.toml"))
    p.add_argument("--home", type=Path, help="本地私有会话/缓存/任务目录")
    sub = p.add_subparsers(dest="command")
    p.set_defaults(command="wizard")
    wizard = sub.add_parser("wizard",help="完整引导：登录、选课、选择全部或部分回放、保存音频")
    wizard.add_argument("--term")
    wizard.add_argument("--format",choices=["m4a","mp3"],default="m4a")
    wizard.add_argument("--start",type=date.fromisoformat)
    wizard.add_argument("--end",type=date.fromisoformat)
    wizard.add_argument("--output",type=Path)
    wizard.add_argument("--concurrency",type=int,choices=range(1,5))
    clean = sub.add_parser("logout", help="清除本机登录会话和专用浏览器配置，保留音频和下载记录")
    clean.add_argument("--legacy", action="store_true", help="仅清理当前项目 .sdu-vod 下的旧版会话和专用浏览器")
    sub.add_parser("doctor", help="检查依赖和目标站点连接")
    sub.add_parser("scout", help="重新收集公共入口、配置与未登录响应证据")
    for command in ("login", "diagnose"):
        b = sub.add_parser(command, help="手动 CAS 登录并保存本机会话" if command == "login" else "收集脱敏网络响应结构")
        b.add_argument("--channel", choices=["chrome", "msedge", "chromium"])
        b.add_argument("--seconds", type=int, default=900 if command == "login" else 180)
        b.add_argument("--url", default=VOD_PAGE)
        b.add_argument("--stop-file", type=Path, help="创建此文件可提前结束诊断")
    c = sub.add_parser("courses", help="列出当前账号在平台可见的课程点播目录")
    c.add_argument("--term", help="按学期ID筛选")
    c.add_argument("--catalog", action="store_true", help="列平台点播目录；目录展示不代表有权保存，每节仍核验权限")
    c.add_argument("--managed", action="store_true", help="教师课程管理视图；学生账号可能为空")
    sub.add_parser("terms", help="列出学期ID")
    choose = sub.add_parser("select", help="进入完整下载引导（兼容旧命令）")
    choose.add_argument("--term")
    choose.add_argument("--format",choices=["m4a","mp3"],default="m4a")
    choose.add_argument("--start",type=date.fromisoformat)
    choose.add_argument("--end",type=date.fromisoformat)
    v = sub.add_parser("videos", help="列出教学班全部回放")
    v.add_argument("--course-id", required=True)
    v.add_argument("--start", type=date.fromisoformat)
    v.add_argument("--end", type=date.fromisoformat)
    d = sub.add_parser("download", help="每节课只保存一份音频，默认无损AAC/M4A、并发1")
    group = d.add_mutually_exclusive_group(required=True)
    group.add_argument("--course-id", action="append", help="教学班ID；可重复传入下载多门课")
    group.add_argument("--video-id", help="单节回放ID，来自 videos 返回结果")
    group.add_argument("--url", help="单节详情URL，必须同时包含 id 与 courseId")
    group.add_argument("--all", action="store_true", help="保存当前账号可见课程目录的音频，逐节核验权限")
    d.add_argument("--term")
    d.add_argument("--start", type=date.fromisoformat)
    d.add_argument("--end", type=date.fromisoformat)
    d.add_argument("--concurrency", type=int, choices=range(1,5))
    d.add_argument("--retries", type=int, choices=range(0,11))
    d.add_argument("--output", type=Path)
    d.add_argument("--force", action="store_true", help="重新下载，覆盖相同回放画面的本地结果")
    d.add_argument("--view", type=int, help="指定音轨来自哪个 viewNum，默认自动选择一路")
    d.add_argument("--format", choices=["m4a","mp3"], default="m4a", help="默认保留原始音轨为M4A；MP3会转码")
    sub.add_parser("status", help="列出持久化下载任务状态")
    return p


def table(title, columns, rows):
    t = Table(title=title)
    for c in columns:
        t.add_column(c)
    for row in rows:
        t.add_row(*(str(x) for x in row))
    console.print(t)


def doctor(cfg):
    import importlib.metadata
    console.print(f"Python {sys.version.split()[0]}")
    for package in ("playwright", "httpx", "cryptography", "rich"):
        console.print(package, importlib.metadata.version(package))
    console.print("ffmpeg：", shutil.which(cfg.ffmpeg) or "未安装")
    console.print("ffprobe：", shutil.which(cfg.ffprobe) or "未安装")
    with httpx.Client(timeout=20, follow_redirects=False) as client:
        for name, url in (("录播入口", ORIGIN), ("CAS 入口", "https://pass.sdu.edu.cn/")):
            try:
                r = client.get(url)
                console.print(name, f"HTTP {r.status_code}")
            except httpx.HTTPError as exc:
                console.print(name, type(exc).__name__)
    console.print("会话文件：", "存在（不等于当前有效）" if (cfg.auth / "session.json").exists() else "未登录")


def scout(cfg):
    from hashlib import sha256
    from urllib.parse import urljoin
    import re
    output = cfg.home / "diagnostics" / "public"
    output.mkdir(parents=True, exist_ok=True)
    records = []
    with httpx.Client(timeout=45, follow_redirects=False) as client:
        for name, url in (("portal.html", ORIGIN + "/"), ("vod.html", VOD_PAGE), ("config.json", VOD_PAGE + "static/config/global-production.json")):
            r = client.get(url)
            records.append({"file": name, "url": url, "status": r.status_code, "sha256": sha256(r.content).hexdigest()})
            if r.status_code == 200:
                (output / name).write_bytes(r.content)
                if name.endswith("html"):
                    for index, src in enumerate(re.findall(r'<script[^>]+src=["\']?([^\s"\'>]+)', r.text)):
                        asset = urljoin(url, src)
                        if asset.startswith(ORIGIN + "/") and asset.endswith(".js"):
                            js = client.get(asset)
                            dest = name + f".{index}.js"
                            (output / dest).write_bytes(js.content)
                            records.append({"file": dest, "url": asset, "status": js.status_code, "sha256": sha256(js.content).hexdigest()})
    write_json(output / "index.json", records)
    console.print("公共证据已保存：", str(output))


def dispatch(args, cfg):
    if args.command == "logout":
        logout(cfg, legacy=args.legacy)
        console.print("已清理所选本机登录状态。音频和任务记录保留，学校端会话不受影响。")
        return 0
    if args.command in {"wizard","select"}:
        from .wizard import run_wizard
        cfg.output=getattr(args,"output",None) or cfg.output
        cfg.concurrency=getattr(args,"concurrency",None) or cfg.concurrency
        return run_wizard(cfg,term=getattr(args,"term",None),fmt=getattr(args,"format","m4a"),start=getattr(args,"start",None),end=getattr(args,"end",None))
    if args.command in {"login", "diagnose"}:
        if args.channel:
            cfg.channel = args.channel
        if not 10 <= args.seconds <= 7200:
            raise VodError("浏览器等待时间需为10–7200秒")
        if not args.url.startswith(VOD_PAGE) and args.url != ORIGIN + "/":
            raise VodError("浏览器起始URL必须是本平台地址；CAS 跳转由平台发起")
        return 0 if asyncio.run(browse(cfg, diagnose=args.command == "diagnose", seconds=args.seconds, url=args.url, stop_file=args.stop_file)) else 2
    if args.command == "doctor":
        doctor(cfg)
        return 0
    if args.command == "scout":
        scout(cfg)
        return 0
    if args.command == "status":
        table("音频下载任务", ["任务", "状态", "错误"], [row for row in Journal(cfg.home).summary() if row[0].startswith("audio:")])
        return 0
    platform = Platform(cfg)
    try:
        if args.command == "terms":
            data = platform.terms()
            table("学期", ["ID", "学年", "学期"], [(x["id"],x.get("acyeCode", ""),x.get("acteTerm", "")) for x in data])
        elif args.command == "courses":
            data = platform.courses(args.term, catalog=not args.managed)
            table("课程点播目录（保存权限逐节核验）" if not args.managed else "教师课程管理视图", ["课程ID", "课程", "教学班"], [(x.get("teclId",x.get("id")),course_name(x),x.get("teclName", "")) for x in data])
        elif args.command == "videos":
            data = filter_dates(platform.videos(args.course_id), args.start, args.end)
            table("回放列表", ["回放ID", "授课时间", "标题"], [(x["id"],x.get("courBeginTime", ""),x.get("courName") or x.get("subjName", "")) for x in data])
        elif args.command == "download":
            cfg.concurrency = args.concurrency or cfg.concurrency
            cfg.retries = cfg.retries if args.retries is None else args.retries
            cfg.output = args.output or cfg.output
            items = []
            video_id = args.video_id
            expected_course = None
            if args.url:
                expected_course, video_id = detail_ids(args.url)
                if video_id is None:
                    raise VodError("该URL只包含教学班id，未指定单节回放。使用 videos --course-id ID 查回放，或 download --course-id ID 下载整门课；单节URL需包含 courseId")
            if video_id:
                detail = platform.detail(video_id)
                if expected_course and str(detail["teclId"]) != expected_course:
                    raise VodError("详情页的回放与教学班不匹配，请重新选择")
                selected = filter_dates([detail], args.start, args.end)
                items = [(x, course_name(x)) for x in selected]
            else:
                courses = platform.courses(args.term) if args.all else [{"id": x, "teclName": ""} for x in args.course_id]
                for course in courses:
                    cid = str(course.get("id"))
                    videos = filter_dates(platform.videos(cid), args.start, args.end)
                    name = course_name(course) if course.get("subjName") or course.get("courName") else (course_name(videos[0]) if videos else f"课程_{cid}")
                    items.extend((row, str(name)) for row in videos)
            unique = {str(row["id"]): (row, name) for row, name in items}
            if not unique:
                console.print("没有符合条件的回放。")
                return 0
            console.print(f"发现 {len(unique)} 节回放，并发 {cfg.concurrency}；每节仅保存一份 {args.format.upper()} 音频。")
            failed = run_audio_downloads(cfg,list(unique.values()),args.force,args.view,args.format)
            return 1 if failed else 0
    finally:
        platform.close()
    return 0


def main():
    for stream in (sys.stdout,sys.stderr):
        if hasattr(stream,"reconfigure"):
            stream.reconfigure(encoding="utf-8",errors="replace")
    args = parser().parse_args()
    try:
        cfg = Config.load(args.config)
        if args.home:
            cfg.home = args.home.expanduser()
        if args.command == "logout":
            raise SystemExit(dispatch(args, cfg))
        private_dir(cfg.home)
        if (Path(".sdu-vod") / "session.json").exists():
            console.print("检测到旧版本机会话，已停止复用。可运行 python main.py logout --legacy 清理。", style="yellow")
        setup_logging(cfg)
        logger.info("command=%s started",args.command)
        code = dispatch(args, cfg)
    except LoginRequired as exc:
        logger.warning("command=%s needs_login",args.command)
        console.print(str(exc), style="yellow", markup=False)
        code = 2
    except (VodError, ValueError) as exc:
        logger.error("command=%s error_type=%s",args.command,type(exc).__name__)
        console.print(str(exc), style="red", markup=False)
        code = 1
    except (httpx.HTTPError, PlaywrightError, OSError, sqlite3.Error, subprocess.SubprocessError) as exc:
        logger.error("command=%s error_type=%s",args.command,type(exc).__name__)
        # Never print request exceptions, browser URLs, server bodies or FFmpeg stderr.
        console.print(f"运行失败（{type(exc).__name__}）。请检查网络、浏览器、目录权限或运行 diagnose；认证数据未输出。", style="red")
        code = 1
    except EOFError:
        console.print("输入已结束，退出引导。")
        code = 0
    except KeyboardInterrupt:
        logger.info("command=%s interrupted",args.command)
        console.print("已中断；下载断点和已完成任务会保留。")
        code = 130
    logger.info("command=%s exit_code=%d",args.command,code)
    raise SystemExit(code)
