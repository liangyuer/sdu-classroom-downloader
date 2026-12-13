"""Terminal workflow: school login -> courses -> replay scope -> audio -> download."""
import asyncio
from datetime import date, datetime, timezone, timedelta
from pathlib import Path
import shutil
import sys

from rich.console import Console
from rich.prompt import Prompt, Confirm
from rich.table import Table

from .api import Platform, LoginRequired, VodError, course_name, filter_dates
from .audio import run_audio_downloads
from .browser import browse

console = Console()


class WizardCancelled(Exception):
    pass


def parse_selection(value, count):
    """One-based UI indices, comma lists and inclusive ranges; bounded by returned rows."""
    value = value.strip().lower().replace("，",",").replace("、",",").replace("～","-")
    if value in {"a","all","全部","*"}:
        return list(range(count))
    result=set()
    for part in value.split(","):
        if "-" in part:
            fields=part.split("-")
            if len(fields)!=2 or not all(x.strip().isdecimal() for x in fields):
                raise ValueError("范围示例：2-5")
            begin,end=(int(x.strip()) for x in fields)
        else:
            if not part.strip().isdecimal():
                raise ValueError("请输入序号或范围")
            begin=end=int(part.strip())
        if not 1 <= begin <= end <= count:
            raise ValueError(f"序号需在 1–{count} 之间")
        result.update(range(begin-1,end))
    if not result:
        raise ValueError("至少选择一项")
    return sorted(result)


def ask(text, **kwargs):
    answer=Prompt.ask(text,console=console,**kwargs).strip()
    if answer.lower() in {"q","quit","退出"}:
        raise WizardCancelled
    return answer


def choose_indices(text, count):
    while True:
        try:
            return parse_selection(ask(text),count)
        except ValueError as exc:
            console.print(str(exc),style="yellow",markup=False)


def login(cfg):
    console.print("请在弹出的浏览器里完成学校统一认证，登录成功后会自动回到这里。")
    if not asyncio.run(browse(cfg)):
        raise LoginRequired("登录尚未完成；重新运行引导即可继续")


def read_authenticated(cfg, operation):
    for attempt in range(2):
        platform=None
        try:
            platform=Platform(cfg)
            platform.check_login()
            return operation(platform)
        except LoginRequired:
            if attempt:
                raise
            console.print("需要登录或登录已过期，正在打开学校认证页面。",style="yellow")
            if platform:
                platform.close()
                platform=None
            login(cfg)
        finally:
            if platform:
                platform.close()


def show_courses(courses):
    table=Table(title="可选课程")
    for title in ("序号","课程","教学班"):
        table.add_column(title)
    for i,course in enumerate(courses,1):
        table.add_row(str(i),course_name(course),str(course.get("teclName") or ""))
    console.print(table)


def when_text(value):
    if isinstance(value,(int,float)):
        return datetime.fromtimestamp(value/1000,timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M")
    return str(value or "日期未知")


def show_videos(items):
    table=Table(title="回放列表（下载其音频）")
    for title in ("序号","课程","授课时间","回放标题"):
        table.add_column(title)
    for i,(row,name) in enumerate(items,1):
        table.add_row(str(i),name,when_text(row.get("courBeginTime")),str(row.get("courName") or row.get("subjName") or "课堂回放"))
    console.print(table)


def date_range(start=None,end=None):
    while True:
        try:
            first=ask("开始日期 YYYY-MM-DD（直接回车不限）",default=str(start or ""))
            last=ask("结束日期 YYYY-MM-DD（直接回车不限）",default=str(end or ""))
            first=date.fromisoformat(first) if first else None
            last=date.fromisoformat(last) if last else None
            if first and last and first>last:
                raise ValueError
            return first,last
        except ValueError:
            console.print("日期无效，或开始日期晚于结束日期，请重新输入。",style="yellow")


def select_replays(groups, start=None,end=None):
    items=[item for group in groups for item in group]
    console.print(f"[bold]第 3 步：下载范围[/bold]（共 {len(items)} 节）")
    console.print("1. 全部回放\n2. 选择部分回放\n3. 按日期范围\n4. 每门课最近几节")
    while True:
        mode=ask("选择范围",choices=["1","2","3","4","q"],default="3" if start or end else "1")
        if mode=="1":
            selected=items
        elif mode=="2":
            show_videos(items)
            indices=choose_indices("选择回放序号，如 1,3-5（a 全选，q 退出）",len(items))
            selected=[items[i] for i in indices]
        elif mode=="3":
            first,last=date_range(start,end)
            rows=filter_dates([row for row,_ in items],first,last)
            ids={str(row["id"]) for row in rows}
            selected=[item for item in items if str(item[0]["id"]) in ids]
        else:
            while True:
                value=ask("每门课最近几节",default="1")
                if value.isdecimal() and 1<=int(value)<=10000:
                    break
                console.print("请输入 1–10000 的整数。",style="yellow")
            selected=[]
            for group in groups:
                ordered=sorted(group,key=lambda item:(when_text(item[0].get("courBeginTime")),int(item[0]["id"])))
                selected.extend(ordered[-int(value):])
        if selected:
            return list({str(row["id"]):(row,name) for row,name in selected}.values())
        console.print("这个范围内没有回放，请重新选择。",style="yellow")


def download_queue(cfg, items, fmt):
    queue=items
    reauthenticated=False
    while True:
        failures=[]
        try:
            failed=run_audio_downloads(cfg,queue,fmt=fmt,failed_items=failures)
        except LoginRequired:
            if reauthenticated:
                raise LoginRequired("重新认证后会话仍无效，请检查学校认证状态") from None
            reauthenticated=True
            console.print("下载期间登录过期，重新认证后会跳过已完成的音频。",style="yellow")
            login(cfg)
            continue
        if not failed:
            console.print("音频已保存到：",str(cfg.output.resolve()),markup=False)
            return 0
        console.print("部分回放失败，已保留完成结果和下载检查点。",style="yellow")
        action=ask("1 重试失败任务；0 返回课程选择",choices=["1","0","q"],default="0")
        if action=="0":
            return 1
        queue=failures or queue
        reauthenticated=False


def run_wizard(cfg, *, term=None, fmt="m4a", start=None,end=None, require_tty=True):
    if require_tty and not sys.stdin.isatty():
        raise VodError("引导需要交互终端。请双击音频下载.cmd，或在终端运行 python main.py wizard")
    if not shutil.which(cfg.ffmpeg) or not shutil.which(cfg.ffprobe):
        raise VodError("请先安装 FFmpeg/ffprobe，或在 config.toml 配置路径，再进入引导")
    console.print("[bold cyan]山东大学课堂回放 · 音频下载引导[/bold cyan]")
    console.print("按提示输入序号；序号选择时可输入 q 退出。每节课保存一份音频。")
    try:
        console.print("[bold]第 1 步：账户登录[/bold]")
        if (cfg.auth/"session.json").exists():
            action=ask("1 使用已保存的登录；2 重新打开学校认证；0 退出",choices=["1","2","0","q"],default="1")
            if action=="0":
                return 0
            if action=="2":
                login(cfg)
        read_authenticated(cfg,lambda platform:None)
        console.print("学校账户登录有效。",style="green")
        while True:
            console.print("[bold]第 2 步：选择课程[/bold]")
            courses=read_authenticated(cfg,lambda platform:platform.courses(term))
            if not courses:
                console.print("当前账户没有可见课程。")
                return 0
            show_courses(courses)
            indices=choose_indices("选择课程序号，如 1,3 或 1-3（a 全选，q 退出）",len(courses))
            chosen=[courses[i] for i in indices]
            def load(platform):
                groups=[]
                for course in chosen:
                    videos=platform.videos(course["id"])
                    name=course_name(course)
                    console.print(f"{name}：{len(videos)} 节回放",markup=False)
                    groups.append([(row,name) for row in videos])
                return groups
            groups=read_authenticated(cfg,load)
            if not any(groups):
                console.print("所选课程没有回放，请选择其他课程。",style="yellow")
                continue
            items=select_replays(groups,start,end)
            console.print("[bold]第 4 步：保存设置[/bold]")
            kind=ask("1 M4A（原始音质，推荐）；2 MP3",choices=["1","2","q"],default="2" if fmt=="mp3" else "1")
            selected_format="mp3" if kind=="2" else "m4a"
            fmt=selected_format
            while True:
                output=Path(ask("保存目录（直接回车使用默认）",default=str(cfg.output))).expanduser()
                if output.exists() and not output.is_dir():
                    console.print("这个路径是文件，请选择文件夹。",style="yellow")
                    continue
                cfg.output=output
                break
            console.print("[bold]第 5 步：下载[/bold]")
            count=len({str(row.get("teclId") or name) for row,name in items})
            console.print(f"本次 {count} 门课、{len(items)} 节回放 → {selected_format.upper()}；并发 {cfg.concurrency}。")
            console.print("保存目录：",str(cfg.output.resolve()),markup=False)
            console.print("已完成的音频会校验后跳过；中断后重新运行可续传。")
            if not Confirm.ask("开始下载",default=True,console=console):
                continue
            result=download_queue(cfg,items,selected_format)
            if result==1:
                continue
            if not Confirm.ask("继续选择其他课程或回放",default=False,console=console):
                return 0
    except WizardCancelled:
        console.print("已退出下载引导。")
        return 0
