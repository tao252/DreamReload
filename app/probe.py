# v1.2.1
"""probe —— 用 vendor\\ffprobe.exe 探测视频信息，供界面显示与格式判定。

对外接口：
    MediaInfo（数据类，含 .describe() 一行摘要）
    probe(path) -> MediaInfo
    probe_info(info, path="") -> MediaInfo   # v1.2.1：界面已有结果时直接用，不再重复探测

探测失败绝不抛异常，一律 ok=False + error 原因。ffprobe 不存在时 Player 只记
警告、仍会起 ffmpeg 播放，所以「没放 ffprobe」不影响拖入即用。

v1.1.0：多读出素材真实帧率（fps），音频对齐要用它把帧数换算成秒。
v1.2.1：双槽——玩家那边有时已经拿到界面探测结果（ffprobe 或 ffmpeg -i 兜底），
这里只负责在同一套规则下补齐缺的字段，不用再起一次 ffprobe。
"""

from __future__ import annotations

import json
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from . import config as cfg_mod
from .win32 import CREATE_NO_WINDOW

TIMEOUT_SEC = 8.0
RAW_MPEG2_EXTS = (".m2v", ".m1v", ".mpv", ".m2s")   # 裸流：没有容器头，只有 MPEG-2 帧序列
# .vob/.ps 这类是有容器的 MPEG-PS，不算裸流，别在界面上误标成 DreamScene 裸流
NO_PROBE = "未找到 vendor\\ffprobe.exe（可选，影响分辨率/时长/音轨显示）"


@dataclass
class MediaInfo:
    width: int = 0
    height: int = 0
    duration_ms: int = 0
    vcodec: str = ""
    fps: float = 0.0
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
        rate = f"{self.fps:.0f}fps·" if self.fps >= 1 else ""
        return (f"{size} · {dur} · {rate}{self.vcodec or '?'} · "
                f"{'有声' if self.has_audio else '无声'}"
                f"{'，DreamScene 裸流' if self.is_raw_mpeg2 else ''}")


def probe_info(info: Optional[MediaInfo], path: str = "") -> MediaInfo:
    """按界面已探测到的结果补齐：ok 且有时长就原样返回；否则按 path 真正探测一次。

    v1.2.1：两个槽共用这一份判定，避免同一文件在切换时重复起 ffprobe / ffmpeg。
    从不抛异常（probe 本身保证）；info 为 None 或路径为空时返回 ok=False 的结果。
    """
    if info is not None and info.ok and info.duration_ms > 0:
        return info
    return probe(path or "")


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
    if exe.is_file():
        info = _probe_ffprobe(info, src, exe)
        if info.ok:
            return info
    # v1.1.0-fix：没有 ffprobe 就用 ffmpeg -i 的头部兜底（不装任何东西也能拿到时长/帧率）
    return _probe_ffmpeg(info, src)


def _probe_ffprobe(info: MediaInfo, src: Path, exe: Path) -> MediaInfo:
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
            info.fps = _as_rate(stream.get("avg_frame_rate")) or _as_rate(
                stream.get("r_frame_rate"))
    fmt = payload.get("format") or {}
    info.duration_ms = max(info.duration_ms, _as_ms(fmt.get("duration")))
    if not info.is_raw_mpeg2:
        # 裸 MPEG-2 流：ffprobe 报 format_name=mpeg、编码 mpeg2video，没有容器头
        info.is_raw_mpeg2 = (info.vcodec.startswith("mpeg2")
                             and "mpeg" in str(fmt.get("format_name") or "").lower())


def _probe_ffmpeg(info: MediaInfo, src: Path) -> MediaInfo:
    """没有 ffprobe 时的兜底：跑 `ffmpeg -i` 让它把流信息打到 stderr 再解析。

    只需要读文件头，不解码，毫秒级返回。ffmpeg 没给输出文件时会返回 1，属正常。
    """
    exe = cfg_mod.ffmpeg_path()
    if not exe.is_file():
        info.error = NO_PROBE
        return info
    cmd = [str(exe), "-hide_banner", "-i", str(src)]
    try:
        done = subprocess.run(cmd, capture_output=True, timeout=TIMEOUT_SEC,
                              creationflags=CREATE_NO_WINDOW, text=True,
                              encoding="utf-8", errors="replace")
    except subprocess.TimeoutExpired:
        info.error = "探测超时"
        return info
    except OSError as exc:
        info.error = f"ffmpeg 启动失败：{exc}"
        return info
    text = (done.stderr or "") + (done.stdout or "")
    if "Input #0" not in text:
        info.error = f"无法读取该文件：{text.strip().splitlines()[-1][:160] if text.strip() else '空输出'}"
        return info
    dur = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", text)
    if dur:
        info.duration_ms = int((int(dur.group(1)) * 3600 + int(dur.group(2)) * 60
                                + float(dur.group(3))) * 1000)
    for line in text.splitlines():
        low = line.lower()
        if "stream #" not in low:
            continue
        if "audio:" in low:
            info.has_audio = True
        elif "video:" in low and not info.width:
            codec = line.split("Video:", 1)[1].strip().split()[0]
            info.vcodec = codec.split("(")[0].strip().lower()
            size = re.search(r"(?<![0-9])(\d{2,5})x(\d{2,5})(?![0-9])", line)
            if size:
                info.width, info.height = int(size.group(1)), int(size.group(2))
            rate = re.search(r"([\d.]+)\s*(?:fps|tbr)", line)
            if rate:
                info.fps = _as_rate(rate.group(1))
    if not info.width:
        info.error = "未找到视频流"
        return info
    if not info.is_raw_mpeg2:
        info.is_raw_mpeg2 = (info.vcodec.startswith("mpeg2") and not info.duration_ms)
    info.ok = True
    info.error = ""
    return info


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


def _as_rate(value: object) -> float:
    """ffprobe 的帧率是 "30000/1001" 这种分数字符串；解析失败或 0/0 返回 0。"""
    text = str(value or "").strip()
    if not text:
        return 0.0
    try:
        if "/" in text:
            num, den = text.split("/", 1)
            rate = float(num) / float(den)
        else:
            rate = float(text)
    except (TypeError, ValueError, ZeroDivisionError):
        return 0.0
    return rate if 0 < rate < 1000 else 0.0

