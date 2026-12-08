# v1.2.1
"""config —— 运行期配置数据类、config.ini 读写，外加项目路径常量。

对外接口：
    Config / Config.load(path) / Config.save(path)
    ROOT_DIR VENDOR_DIR LOG_DIR CONFIG_PATH
    ffmpeg_path() ffprobe_path() ffmpeg_available()
    clamp_fps() clamp_saver_fps() clamp_volume() clamp_idle() clamp_seconds()
    normalize_path(raw) / same_path(a, b)

路径常量放这里是为了让 logger / probe / decoder 共用同一份。PyInstaller --onedir
打包后根目录是 exe 所在目录（vendor 由 build.bat 复制过去），其次才是 _MEIPASS，
优先级按「哪里真的有 vendor\\ffmpeg.exe」判定，避免打包后找不到解码器。

v1.1.0 新增：volume（0–100，默认 60）。auto_pause_fullscreen 从 v1.1.0 起真正生效。
v1.2.0 新增：[saver] 空闲屏保段（enabled / idle_seconds / start_fps / floor_fps /
downshift_after_sec / exit_on_input）。壁纸帧率按 clamp_fps 夹到 15–30；
屏保帧率按 clamp_saver_fps 夹到 1–30 —— 地板 6fps 必须能低于界面下限。
v1.2.1 新增：[saver] 段的 path —— 屏保槽（可选）。两个槽独立：桌面槽是 video_path，
屏保槽是 saver_path；屏保槽为空 = 空闲进屏保时沿用桌面片。

只做动态视频：这里不对路径后缀做白名单，能不能播交给 ffmpeg 判断。
"""

from __future__ import annotations

import configparser
import os
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

# 1080p 全屏壁纸：ffmpeg 软解 + 8.29MB/帧 的 BGRA 传输 + GDI 上屏，实测上限约 35fps，
# 所以界面只给到 30（24 是默认，留三分之一余量）；再往上要求超出老机器带宽。
FPS_MIN, FPS_MAX, FPS_DEFAULT = 15, 30, 24
VOLUME_DEFAULT = 60
# [saver] 屏保默认值（v1.2.0）
SAVER_ENABLED = False
IDLE_DEFAULT = 300           # 空闲多少秒进屏保
START_FPS_DEFAULT = 24       # 刚进屏保时的帧率
FLOOR_FPS_DEFAULT = 6        # 降频后的地板帧率，之后不再降（允许低于界面下限 15）
SAVER_FPS_MIN = 1            # 屏保帧率的合法下限
DOWNSHIFT_DEFAULT = 7200     # 屏保持续多久后降到地板帧率（秒，默认 2 小时）
IDLE_MIN, IDLE_MAX = 10, 86400
DOWNSHIFT_MIN, DOWNSHIFT_MAX = 1, 86400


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


def normalize_path(raw: Any) -> str:
    """把拖放/对话框/配置里的路径洗成规范串；空串或文件不存在一律返回空串。

    v1.2.1：两个槽都靠它做"坏路径置空"——素材被删/移走后，下次启动或切换时
    不会带着坏路径去起 ffmpeg，也不会崩。
    """
    text = str(raw or "").strip().strip('"').strip()
    if not text:
        return ""
    try:
        path = Path(os.path.normpath(text))
    except (OSError, ValueError):
        return ""
    try:
        if not path.is_file():
            return ""
    except OSError:
        return ""
    return str(path)


def same_path(a: str, b: str) -> bool:
    """两个素材是不是同一个文件（Windows 路径不区分大小写；任一为空返回 False）。"""
    if not a or not b:
        return False
    try:
        return os.path.normcase(os.path.normpath(a)) == os.path.normcase(os.path.normpath(b))
    except (OSError, ValueError):
        return a == b


def clamp_fps(value: Any) -> int:
    """壁纸帧率：任意输入夹成 [15, 30] 的整数，非法值回默认 24。"""
    try:
        fps = int(round(float(value)))
    except (TypeError, ValueError):
        return FPS_DEFAULT
    return max(FPS_MIN, min(FPS_MAX, fps))


def clamp_saver_fps(value: Any) -> int:
    """屏保帧率：允许低于界面下限（地板帧率默认 6），夹成 [1, 30]。"""
    try:
        fps = int(round(float(value)))
    except (TypeError, ValueError):
        return START_FPS_DEFAULT
    return max(SAVER_FPS_MIN, min(FPS_MAX, fps))


def clamp_volume(value: Any) -> int:
    """音量夹成 0–100 的整数，非法值回默认 60。"""
    try:
        level = int(round(float(value)))
    except (TypeError, ValueError):
        return VOLUME_DEFAULT
    return max(0, min(100, level))


def clamp_idle(value: Any) -> int:
    """空闲秒数夹成 10–86400，非法值回默认 300。"""
    return _clamp_int(value, IDLE_MIN, IDLE_MAX, IDLE_DEFAULT)


def clamp_seconds(value: Any) -> int:
    """降频等待秒数夹成 1–86400，非法值回默认 7200。"""
    return _clamp_int(value, DOWNSHIFT_MIN, DOWNSHIFT_MAX, DOWNSHIFT_DEFAULT)


def _clamp_int(value: Any, low: int, high: int, default: int) -> int:
    try:
        number = int(round(float(value)))
    except (TypeError, ValueError):
        return default
    return max(low, min(high, number))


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
    """可持久化设置。

    v1.2.1 双槽位：video_path = 桌面槽（WorkerW 壁纸），saver_path = 屏保槽（可选）。
    屏保槽为空时，空闲进屏保沿用桌面片（v1.2.0 行为）。
    """

    video_path: str = ""          # 桌面槽
    fps: int = FPS_DEFAULT
    loop: bool = True
    mute: bool = True
    volume: int = VOLUME_DEFAULT
    auto_pause_fullscreen: bool = False
    start_minimized: bool = True
    # --- v1.2.0：空闲屏保（[saver] 段）---
    saver_enabled: bool = SAVER_ENABLED
    saver_idle_seconds: int = IDLE_DEFAULT
    saver_start_fps: int = START_FPS_DEFAULT
    saver_floor_fps: int = FLOOR_FPS_DEFAULT
    saver_downshift_sec: int = DOWNSHIFT_DEFAULT
    saver_exit_on_input: bool = True
    # --- v1.2.1：屏保槽（可选）---
    saver_path: str = ""
    path: Optional[Path] = field(default=None, repr=False, compare=False)

    # --- 双槽辅助 -----------------------------------------------------------
    def saver_material(self) -> str:
        """屏保要播哪段素材：屏保槽有独立片就用它，否则沿用桌面片；都空返回 ""。"""
        return self.saver_path or self.video_path

    def saver_uses_own_material(self) -> bool:
        return bool(self.saver_path)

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
        # --- [saver] 空闲屏保（v1.2.0）---
        cfg.saver_enabled = _as_bool(
            parser.get("saver", "enabled", fallback=None), SAVER_ENABLED)
        cfg.saver_idle_seconds = clamp_idle(
            parser.get("saver", "idle_seconds", fallback=IDLE_DEFAULT))
        cfg.saver_start_fps = clamp_saver_fps(
            parser.get("saver", "start_fps", fallback=START_FPS_DEFAULT))
        cfg.saver_floor_fps = clamp_saver_fps(
            parser.get("saver", "floor_fps", fallback=FLOOR_FPS_DEFAULT))
        cfg.saver_downshift_sec = clamp_seconds(
            parser.get("saver", "downshift_after_sec", fallback=DOWNSHIFT_DEFAULT))
        cfg.saver_exit_on_input = _as_bool(
            parser.get("saver", "exit_on_input", fallback=None), True)
        # --- v1.2.1：屏保槽 ---
        cfg.saver_path = normalize_path(parser.get("saver", "path", fallback=""))
        # 坏路径（文件被删/移走）一律置空，两槽同一规则
        cfg.video_path = normalize_path(cfg.video_path)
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
        parser["saver"] = {"enabled": _flag(self.saver_enabled),
                           "idle_seconds": str(clamp_idle(self.saver_idle_seconds)),
                           "start_fps": str(clamp_saver_fps(self.saver_start_fps)),
                           "floor_fps": str(clamp_saver_fps(self.saver_floor_fps)),
                           "downshift_after_sec": str(clamp_seconds(self.saver_downshift_sec)),
                           "exit_on_input": _flag(self.saver_exit_on_input),
                           "path": self.saver_path}
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            with target.open("w", encoding="utf-8") as fp:
                parser.write(fp)
        except OSError:
            pass
