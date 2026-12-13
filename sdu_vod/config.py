from dataclasses import dataclass, field
from pathlib import Path
import os
import tomllib
import sys

ORIGIN = "https://kdzdb.wh.sdu.edu.cn"
VOD_PAGE = ORIGIN + "/jy-application-vod-he-ui/"
API = ORIGIN + "/jy-application-vod-he"


def default_home():
    if os.name == "nt":
        base = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support"
    else:
        base = Path.home() / ".local" / "state"
    if not base.is_absolute():
        raise ValueError("本机用户目录必须为绝对路径")
    return base / "sdu-vod"


@dataclass
class Config:
    home: Path = field(default_factory=default_home)
    output: Path = Path("downloads")
    channel: str = "chrome"
    concurrency: int = 1
    retries: int = 3
    ffmpeg: str = "ffmpeg"
    ffprobe: str = "ffprobe"

    @property
    def auth(self):
        # Older config.toml files pin the journal to the project directory.
        # Keep those download records but never silently import old credentials.
        base = default_home() if self.home.resolve() == Path(".sdu-vod").resolve() else self.home
        return base / ".sdu-vod-auth"

    @classmethod
    def load(cls, path: Path | None = None):
        values = {}
        if path and path.exists():
            values = tomllib.loads(path.read_text(encoding="utf-8")).get("sdu_vod", {})
        for key in ("home", "output"):
            if key in values:
                values[key] = Path(values[key]).expanduser()
        if os.getenv("SDU_VOD_HOME"):
            values["home"] = Path(os.environ["SDU_VOD_HOME"]).expanduser()
        cfg = cls(**values)
        if not 1 <= cfg.concurrency <= 4 or not 0 <= cfg.retries <= 10:
            raise ValueError("并发需为 1–4，重试次数需为 0–10")
        return cfg
