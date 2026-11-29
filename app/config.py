# v1.1.0
"""config —— 运行期配置数据类、config.ini 读写，外加项目路径常量。

对外接口：
    Config / Config.load(path) / Config.save(path)
    ROOT_DIR VENDOR_DIR LOG_DIR CONFIG_PATH
    ffmpeg_path() ffprobe_path() ffmpeg_available() clamp_fps() clamp_volume()

路径常量放这里是为了让 logger / probe / decoder 共用同一份。PyInstaller --onedir
打包后根目录是 exe 所在目录（vendor 由 build.bat 复制过去），其次才是 _MEIPASS，
优先级按「哪里真的有 vendor\\ffmpeg.exe」判定，避免打包后找不到解码器。

v1.1.0 新增：volume（0–100，默认 60）。auto_pause_fullscreen 从 v1.1.0 起真正生效。
"""

from __future__ import annotations

import configparser
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

# 1080p 全屏壁纸：ffmpeg 软解 + 8.29MB/帧 的 BGRA 传输 + GDI 上屏，实测上限约 35fps，
# 所以界面只给到 30（24 是默认，留三分之一余量）；再往上要求超出老机器带宽。
FPS_MIN, FPS_MAX, FPS_DEFAULT = 15, 30, 24
VOLUME_DEFAULT = 60


def _root_dir() -> Path:
    if not getattr(sys, "frozen", False):
        return Path(__file__).resolve().parent.parent
    exe_dir = Path(sys.executable).resolve().parent
    bundle = Path(getattr(sys, "_MEIPASS", str(exe_dir)))
    for base in (exe_dir, bundle):
        if (base / "vendor" / "ffmpeg.exe").is_file():
            return base
    return exe_dir


ROOT_DIR: Path = _root_dir()
VENDOR_DIR: Path = ROOT_DIR / "vendor"
LOG_DIR: Path = ROOT_DIR / "logs"
CONFIG_PATH: Path = ROOT_DIR / "config.ini"


def ffmpeg_path() -> Path:
    return VENDOR_DIR / "ffmpeg.exe"


def ffprobe_path() -> Path:
    return VENDOR_DIR / "ffprobe.exe"


def ffmpeg_available() -> bool:
    return ffmpeg_path().is_file()


def clamp_fps(value: Any) -> int:
    """任意输入夹成 [15, 60] 的整数，非法值回默认 24。"""
    try:
        fps = int(round(float(value)))
    except (TypeError, ValueError):
        return FPS_DEFAULT
    return max(FPS_MIN, min(FPS_MAX, fps))


def clamp_volume(value: Any) -> int:
    """音量夹成 0–100 的整数，非法值回默认 60。"""
    try:
        level = int(round(float(value)))
    except (TypeError, ValueError):
        return VOLUME_DEFAULT
    return max(0, min(100, level))


def _as_bool(raw: Any, default: bool) -> bool:
    """ini 布尔宽容解析：1/true/yes/on 为真，0/false/no/off 为假，其余用默认。"""
    if raw is None:
        return default
    text = str(raw).strip().lower()
    if text in ("1", "true", "yes", "on"):
        return True
    if text in ("0", "false", "no", "off", ""):
        return False
    return default


def _flag(value: bool) -> str:
    return "1" if value else "0"


@dataclass
class Config:
    """可持久化设置。auto_pause_fullscreen 从 v1.1.0 起真正生效（T3）。"""

    video_path: str = ""
    fps: int = FPS_DEFAULT
    loop: bool = True
    mute: bool = True
    volume: int = VOLUME_DEFAULT
    auto_pause_fullscreen: bool = False
    start_minimized: bool = True
    path: Optional[Path] = field(default=None, repr=False, compare=False)

    @classmethod
    def load(cls, path: Path) -> "Config":
        """读 ini。文件不存在、字段缺失或非法一律回落默认值，绝不抛异常。"""
        cfg = cls(path=Path(path))
        parser = configparser.ConfigParser()
        try:
            if not Path(path).is_file():
                return cfg
            parser.read(str(path), encoding="utf-8")
        except (OSError, configparser.Error):
            return cfg
        cfg.video_path = parser.get("video", "path", fallback="").strip()
        cfg.fps = clamp_fps(parser.get("video", "fps", fallback=FPS_DEFAULT))
        cfg.loop = _as_bool(parser.get("video", "loop", fallback=None), True)
        cfg.mute = _as_bool(parser.get("video", "mute", fallback=None), True)
        cfg.volume = clamp_volume(parser.get("video", "volume", fallback=VOLUME_DEFAULT))
        cfg.auto_pause_fullscreen = _as_bool(
            parser.get("render", "auto_pause_fullscreen", fallback=None), False)
        cfg.start_minimized = _as_bool(
            parser.get("app", "start_minimized", fallback=None), True)
        if cfg.video_path and not Path(cfg.video_path).is_file():
            cfg.video_path = ""          # 上次那个文件已被删/移走，别带着坏路径启动
        return cfg

    def save(self, path: Optional[Path] = None) -> None:
        """写 ini。失败直接忽略——配置文件坏了也不该让壁纸退出。"""
        target = Path(path) if path is not None else self.path
        if target is None:
            return
        parser = configparser.ConfigParser()
        parser["video"] = {"path": self.video_path, "fps": str(self.fps),
                           "loop": _flag(self.loop), "mute": _flag(self.mute),
                           "volume": str(clamp_volume(self.volume))}
        parser["render"] = {"auto_pause_fullscreen": _flag(self.auto_pause_fullscreen)}
        parser["app"] = {"start_minimized": _flag(self.start_minimized)}
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            with target.open("w", encoding="utf-8") as fp:
                parser.write(fp)
        except OSError:
            pass

