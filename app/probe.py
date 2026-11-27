"""probe —— 用 vendor\\ffprobe.exe 探测视频信息，供界面显示与格式判定。

对外接口：
    MediaInfo（数据类，含 .describe() 一行摘要）
    probe(path) -> MediaInfo

探测失败绝不抛异常，一律 ok=False + error 原因。ffprobe 不存在时 Player 只记
警告、仍会起 ffmpeg 播放，所以「没放 ffprobe」不影响拖入即用。
"""

from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass
from pathlib import Path

from . import config as cfg_mod
from .win32 import CREATE_NO_WINDOW

TIMEOUT_SEC = 8.0
RAW_MPEG2_EXTS = (".m2v", ".m1v", ".mpv", ".m2s")   # 裸流：没有容器头，只有 MPEG-2 帧序列
# .vob/.ps 这类是有容器的 MPEG-PS，不算裸流，别在界面上误标成 DreamScene 裸流
NO_PROBE = "未找到 vendor\\ffprobe.exe（可选，仅影响信息展示）"


@dataclass
class MediaInfo:
    width: int = 0
    height: int = 0
    duration_ms: int = 0
    vcodec: str = ""
    has_audio: bool = False
    is_raw_mpeg2: bool = False
    ok: bool = False
    error: str = ""

    def describe(self) -> str:
        """一行人类可读摘要，直接显示在主窗口信息行里。"""
        if not self.ok:
            return self.error or "无法探测"
        size = f"{self.width}x{self.height}" if self.width else "?"
        dur = f"{self.duration_ms // 60000:d}:{self.duration_ms // 1000 % 60:02d}s" \
            if self.duration_ms else "?"
        return (f"{size} · {dur} · {self.vcodec or '?'} · "
                f"{'有声' if self.has_audio else '无声'}"
                f"{'，DreamScene 裸流' if self.is_raw_mpeg2 else ''}")


def probe(path: str) -> MediaInfo:
    """探测媒体文件。文件不存在 / ffprobe 缺失 / 解析失败都返回 ok=False。"""
    info = MediaInfo()
    src = Path(path or "")
    info.is_raw_mpeg2 = src.suffix.lower() in RAW_MPEG2_EXTS
    if not str(path):
        info.error = "未选择文件"
        return info
    if not src.is_file():
        info.error = f"文件不存在：{src.name}"
        return info
    exe = cfg_mod.ffprobe_path()
    if not exe.is_file():
        info.error = NO_PROBE
        return info
    cmd = [str(exe), "-v", "error", "-show_streams", "-show_format", "-of", "json", str(src)]
    try:
        done = subprocess.run(cmd, capture_output=True, timeout=TIMEOUT_SEC,
                              creationflags=CREATE_NO_WINDOW, text=True,
                              encoding="utf-8", errors="replace")
    except subprocess.TimeoutExpired:
        info.error = "探测超时"
        return info
    except OSError as exc:
        info.error = f"ffprobe 启动失败：{exc}"
        return info
    if done.returncode != 0:
        info.error = f"ffprobe 报错：{(done.stderr or '').strip()[:180] or done.returncode}"
        return info
    try:
        payload = json.loads(done.stdout or "{}")
    except ValueError as exc:
        info.error = f"ffprobe 输出无法解析：{exc}"
        return info
    _fill(info, payload)
    if not info.width:
        info.error = "未找到视频流"
        return info
    info.ok = True
    return info


def _fill(info: MediaInfo, payload: dict) -> None:
    """把 ffprobe 的 json 摊平进 MediaInfo。"""
    for stream in payload.get("streams") or []:
        if stream.get("codec_type") == "audio":
            info.has_audio = True
        elif stream.get("codec_type") == "video" and not info.width:
            info.width = _as_int(stream.get("width"))
            info.height = _as_int(stream.get("height"))
            info.vcodec = str(stream.get("codec_name") or "")
            info.duration_ms = max(info.duration_ms, _as_ms(stream.get("duration")))
    fmt = payload.get("format") or {}
    info.duration_ms = max(info.duration_ms, _as_ms(fmt.get("duration")))
    if not info.is_raw_mpeg2:
        # 裸 MPEG-2 流：ffprobe 报 format_name=mpeg、编码 mpeg2video，没有容器头
        info.is_raw_mpeg2 = (info.vcodec.startswith("mpeg2")
                             and "mpeg" in str(fmt.get("format_name") or "").lower())


def _as_int(value: object) -> int:
    try:
        return int(value)                       # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0


def _as_ms(value: object) -> int:
    try:
        seconds = float(value)                  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0
    return int(seconds * 1000) if seconds > 0 else 0
