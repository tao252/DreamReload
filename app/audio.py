# v1.1.0
"""audio —— 视频音轨播放：第二条 ffmpeg 输出 WAV（去掉文件头后就是裸 PCM）→ waveOut 出声。

对外接口（方法可在任意线程调用，内部串行化）：
    AudioPlayer(fps, logger=None)
        .open(path)                        # 打开并开始出声；任何失败都只降级为无声
        .start() / .pause() / .resume() / .stop()
        .set_volume(0..100) / .set_mute(True|False) / .set_fps(fps)
        .adopt(duration_ms, total_frames)  # 素材时长、整段帧数（探测/解码器给的）
        .attach(frame_id, video_pos)       # 播放线程每画一帧调一次：推进时钟 + 对齐
        .sync_frames(frames, video_pos)    # 换片/暂停恢复后按播放线程帧数重建时钟
        .active / .silent / .paused / .volume / .rate
    audio_available() -> bool              # 本机 waveOut 是否可用（失败过一次就记牢）
    lingering_pids() -> list[int]          # 退出流程用来确认没有残留的音频 ffmpeg

要点（都是坑）：
- 只用 ctypes 调 winmm 的 waveOut 系列，不引入任何第三方包。
- 让 ffmpeg 输出 WAV 容器再当裸 PCM 用：pcm_s16le / 44100 / 立体声 是 ffmpeg
  保证的，不用猜；`-ss` 定位在 WAV 下也比 raw 可靠。
- 4 个约 48ms 的缓冲轮转。waveOut 回调里只做两件事：标闲置 + 唤醒 io 线程。
  只要还有一块挂在系统里，宿主线程就不能 join 本对象的线程（waveOut 回调跑在宿主
  线程的消息循环上），所以读管道这种阻塞动作全在 io 线程，宿主线程只调 reset/close
  这类立即返回的 API。
- 音画对齐只用两样东西：播放线程的帧计数（÷素材帧率 = 视频位置）和起播那一刻。
  不拿"音频自己播到哪"去估计 —— 系统混音时钟不准时后者会一路跑偏。
- 循环：视频回到片头后，音频照常播到自己的结尾，再按视频位置重开（-ss）。
  这样边界天然对齐，也不依赖 -stream_loop。
"""

from __future__ import annotations

import ctypes
import logging
import struct
import subprocess
import threading
import time
from ctypes import wintypes
from typing import Optional

from . import config as cfg_mod
from .win32 import CREATE_NO_WINDOW

SAMPLE_RATE = 44100
CHANNELS = 2
BYTES_PER_SAMPLE = 2
BYTES_PER_MS = SAMPLE_RATE * CHANNELS * BYTES_PER_SAMPLE // 1000   # 176 字节/毫秒
BLOCK_BYTES = 48 * BYTES_PER_MS            # 每块 8448 字节 ≈ 48ms
SUBMIT_BYTES = 24 * BYTES_PER_MS           # 回调里一次补写 24ms，足够用满 4 个块
BLOCKS = 4
RESPAWN_GAP = 0.05                         # 管道自然播完 → 重开的间隔
DRIFT_TOLERANCE = 0.25                     # 音画偏差 ±250ms 内不校正（50ms 会导致每 0.2s 重开一次）
DRIFT_COOLDOWN = 5.0                       # 两次重排之间至少隔 5 秒，别把 ffmpeg 反复重启
DRIFT_SUSPECT = 0.60                       # 差出 600ms 且画面在片头 → 先怀疑时间戳
TICK_GAP = 0.10                            # 播放线程最快 100ms 做一次判断
WAIT_FRAMES = 15                           # 起播/重排后最多挂起多少帧等声音到位
MAX_EMPTY_RUNS = 25                        # 连续这么多次读不到数据 → 认为管道坏了
WAVE_FORMAT_PCM, WAVE_FORMAT_EXTENSIBLE = 1, 0xFFFE
WAVE_MAPPER, CALLBACK_FUNCTION = 0, 0x00030000
WHDR_DONE = 0x1
WAVERR_BADFORMAT = 32
WOM_DONE = 0x3BD
MMSYSERR_NOERROR = 0
MAX_VOLUME, WAVE_VOLUME_MAX = 100, 0xFFFF

# 自动测试用的开关（正式跑一律保持 None / 空串，全部不生效）
_TEST_EXE: Optional[str] = None     # 换掉 ffmpeg 可执行文件
_TEST_SOURCE = ""                   # 追加在 -i 之前的输入参数，如 "-f lavfi"
_TEST_INPUT = ""                    # 换掉输入文件，如 "anoisesrc=d=5"
_TEST_SEEK_PREFIX = ""              # 假设源从第几秒开始（lavfi 源没有"开头"）

_AVAILABLE: Optional[bool] = None      # None = 还没试过；False = 本机没有 waveOut
_TRACKED: list[subprocess.Popen] = []  # 本进程起过的音频 ffmpeg 子进程


def audio_available() -> bool:
    """本机 waveOut 能不能用。第一次失败（比如没装音频驱动）之后就记牢。"""
    global _AVAILABLE
    if _AVAILABLE is None:
        try:
            # v1.1.0-fix：原来写 int(wintypes.HWAVE)，wintypes 里根本没有 HWAVE，
            # 必然抛 AttributeError → 任何机器都被判成“没有声卡”。改成问驱动真实设备数。
            _AVAILABLE = int(_winmm().waveOutGetNumDevs()) > 0
        except (AttributeError, OSError, ValueError, TypeError):
            _AVAILABLE = False
    return bool(_AVAILABLE)


def lingering_pids() -> list[int]:
    """仍在运行的音频 ffmpeg pid，顺便把已退出的从登记表里摘掉。"""
    alive = []
    for proc in list(_TRACKED):
        if proc.poll() is None:
            alive.append(proc.pid)
        else:
            _TRACKED.remove(proc)
    return alive


class WAVEFORMATEX(ctypes.Structure):
    _fields_ = [("wFormatTag", wintypes.WORD), ("nChannels", wintypes.WORD),
                ("nSamplesPerSec", wintypes.DWORD), ("nAvgBytesPerSec", wintypes.DWORD),
                ("nBlockAlign", wintypes.WORD), ("wBitsPerSample", wintypes.WORD),
                ("cbSize", wintypes.WORD)]


class WAVEFORMATEXTENSIBLE(ctypes.Structure):
    _fields_ = [("Format", WAVEFORMATEX), ("wValidBitsPerSample", wintypes.WORD),
                ("dwChannelMask", wintypes.DWORD), ("SubFormat", ctypes.c_ubyte * 16)]


class WAVEHDR(ctypes.Structure):
    _fields_ = [("lpData", ctypes.c_void_p), ("dwBufferLength", wintypes.DWORD),
                ("dwBytesRecorded", wintypes.DWORD), ("dwUser", ctypes.c_size_t),
                ("dwFlags", wintypes.DWORD), ("dwLoops", wintypes.DWORD),
                ("lpNext", ctypes.c_void_p), ("reserved", ctypes.c_size_t)]


WAVEOUTCALLBACK = ctypes.WINFUNCTYPE(None, wintypes.HANDLE, wintypes.UINT,
                                     ctypes.c_size_t, ctypes.c_size_t, ctypes.c_size_t)


def _winmm():
    """winmm 句柄 + 每个入口的 argtypes；只算一次，重复调用拿缓存。"""
    lib = getattr(_winmm, "_dll", None)
    if lib is not None:
        return lib
    lib = ctypes.WinDLL("winmm", use_last_error=True)
    P_MP = ctypes.POINTER(WAVEFORMATEX)
    P_HDR = ctypes.POINTER(WAVEHDR)

    def proto(name, restype, argtypes):
        func = getattr(lib, name)
        func.restype = restype
        func.argtypes = argtypes
        return func

    proto("waveOutOpen", wintypes.UINT,
          [ctypes.POINTER(wintypes.HANDLE), wintypes.UINT, P_MP, ctypes.c_size_t,
           ctypes.c_size_t, wintypes.DWORD])
    proto("waveOutPrepareHeader", wintypes.UINT, [wintypes.HANDLE, P_HDR, wintypes.UINT])
    proto("waveOutUnprepareHeader", wintypes.UINT, [wintypes.HANDLE, P_HDR, wintypes.UINT])
    proto("waveOutWrite", wintypes.UINT, [wintypes.HANDLE, P_HDR, wintypes.UINT])
    proto("waveOutReset", wintypes.UINT, [wintypes.HANDLE])
    proto("waveOutClose", wintypes.UINT, [wintypes.HANDLE])
    proto("waveOutPause", wintypes.UINT, [wintypes.HANDLE])
    proto("waveOutRestart", wintypes.UINT, [wintypes.HANDLE])
    proto("waveOutSetVolume", wintypes.UINT, [wintypes.HANDLE, wintypes.DWORD])
    proto("waveOutGetDevCapsW", wintypes.UINT,
          [ctypes.c_size_t, ctypes.c_void_p, wintypes.UINT])
    proto("waveOutGetNumDevs", wintypes.UINT, [])
    _winmm._dll = lib
    return lib


def _err_text(code: int) -> str:
    """把 waveOut 的 MMSYSERR 翻译成人话，翻不了就带上错误码。"""
    known = {
        1: "内存分配失败", 2: "设备不支持该功能（没有音频设备或驱动）", 4: "设备已被占用",
        5: "向设备发送消息失败", 6: "句柄无效", 7: "系统没有音频驱动", 8: "没有音频设备",
        WAVERR_BADFORMAT: "设备不支持该音频格式（声音输出格式与程序要求的不一致）",
        33: "缓冲头未准备", 34: "缓冲头已准备", 35: "缓冲仍在使用中",
    }
    return known.get(code) or f"MMSYSERR={code}"


def _volume_level(percent: int) -> int:
    """0–100 → 0–0xFFFF。平方曲线：人耳对响度接近对数，线性滑杆开一半太轻。"""
    level = max(0, min(MAX_VOLUME, int(percent)))
    if level <= 0:
        return 0
    return (level * level * WAVE_VOLUME_MAX + 5000) // 10000


def _as_float(value) -> float:
    """测试开关的宽松解析：空串/非法一律 0。"""
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _format_blob(rate: int, channels: int, extensible: bool):
    """返回 (可以交给 waveOutOpen 的格式结构, 需要一直活着的保活对象)。"""
    block_align = channels * BYTES_PER_SAMPLE
    base = WAVEFORMATEX(WAVE_FORMAT_PCM, channels, int(rate), int(rate) * block_align,
                        block_align, BYTES_PER_SAMPLE * 8, 0)
    if not extensible:
        return base, base
    ext = WAVEFORMATEXTENSIBLE()
    ext.Format = base
    ext.Format.wFormatTag = WAVE_FORMAT_EXTENSIBLE
    ext.Format.cbSize = ctypes.sizeof(WAVEFORMATEXTENSIBLE) - ctypes.sizeof(WAVEFORMATEX)
    ext.wValidBitsPerSample = BYTES_PER_SAMPLE * 8
    ext.dwChannelMask = 0x3 if channels == 2 else 0
    ksd = (0x01, 0x00, 0x00, 0x00, 0x00, 0x00, 0x10, 0x00,
           0x80, 0x00, 0x00, 0xAA, 0x00, 0x38, 0x9B, 0x71)   # KSDATAFORMAT_SUBTYPE_PCM
    ext.SubFormat = (ctypes.c_ubyte * 16)(*ksd)
    return ext, ext


class _WaveOut:
    """一次 waveOutOpen + 4 块缓冲。只能在 AudioPlayer._lock 里用（waveOut 回调除外）。"""

    def __init__(self, rate: int) -> None:
        self.rate = int(rate)
        self.handle: Optional[int] = None
        self.buffers: list = []
        self.headers: list = []
        self.queued: list = []             # 已 waveOutWrite、还没收到 WOM_DONE
        self.queued_bytes = 0
        self.paused = False
        self.volume = 0
        self._keep = []                    # 格式对象必须保活到 Close

    def open(self) -> Optional[int]:
        """成功返回 None，失败返回 MMSYSERR 错误码（调用方负责降级）。"""
        lib = _winmm()
        last = WAVERR_BADFORMAT
        for extensible in (False, True):
            fmt, keep = _format_blob(self.rate, CHANNELS, extensible)
            handle = wintypes.HANDLE()
            last = lib.waveOutOpen(ctypes.byref(handle), WAVE_MAPPER,
                                   ctypes.cast(ctypes.byref(fmt),
                                               ctypes.POINTER(WAVEFORMATEX)),
                                   0, 0, CALLBACK_FUNCTION)
            if last == MMSYSERR_NOERROR and handle.value:
                self.handle = int(handle.value)
                self._keep.append(keep)
                self._alloc_buffers()
                return None
            if last != WAVERR_BADFORMAT:
                break                      # 设备本身有问题，换格式也没用
        return last or WAVERR_BADFORMAT

    def _alloc_buffers(self) -> None:
        lib = _winmm()
        self.buffers = [ctypes.create_string_buffer(BLOCK_BYTES + 1) for _ in range(BLOCKS)]
        self.headers = [WAVEHDR() for _ in range(BLOCKS)]
        self.queued = [False] * BLOCKS
        self.queued_bytes = 0
        for i, (buf, hdr) in enumerate(zip(self.buffers, self.headers)):
            ctypes.memset(buf, 0, BLOCK_BYTES + 1)
            hdr.lpData = ctypes.cast(buf, ctypes.c_void_p).value
            hdr.dwBufferLength = BLOCK_BYTES
            hdr.dwUser = i                 # 回调靠它找回是哪一块
            lib.waveOutPrepareHeader(self.handle, ctypes.byref(hdr), ctypes.sizeof(WAVEHDR))

    def free_index(self) -> Optional[int]:
        for i, busy in enumerate(self.queued):
            if not busy:
                return i
        return None

    def submit(self, data: bytes) -> bool:
        """找一块闲置缓冲写入 data 并交给系统；没有闲置块或被拒返回 False。"""
        index = self.free_index()
        if index is None or not data or self.handle is None:
            return False
        if len(data) > BLOCK_BYTES:
            data = data[:BLOCK_BYTES]
        buf = self.buffers[index]
        ctypes.memmove(ctypes.addressof(buf), data, len(data))
        hdr = self.headers[index]
        hdr.dwBufferLength = len(data)
        hdr.dwFlags &= ~WHDR_DONE          # 清掉上次留下的完成标记
        code = _winmm().waveOutWrite(self.handle, ctypes.byref(hdr), ctypes.sizeof(WAVEHDR))
        if code != MMSYSERR_NOERROR:
            return False
        self.queued[index] = True
        self.queued_bytes += len(data)
        return True

    def mark_done(self, index: int, size: int) -> None:
        if 0 <= index < len(self.queued) and self.queued[index]:
            self.queued[index] = False
            self.queued_bytes = max(0, self.queued_bytes - size)

    def play_pause(self) -> None:
        if self.handle:
            _winmm().waveOutPause(self.handle)
            self.paused = True

    def play_resume(self) -> None:
        if self.handle:
            _winmm().waveOutRestart(self.handle)
            self.paused = False

    def apply_volume(self, percent: int) -> None:
        self.volume = _volume_level(percent)
        if self.handle:
            _winmm().waveOutSetVolume(self.handle, self.volume | (self.volume << 16))

    def close(self) -> None:
        """reset → 逐块 unprepare → close。任何一步失败都只忽略，不抛。"""
        lib = _winmm()
        handle = self.handle
        self.handle = None
        self.queued = [False] * BLOCKS
        self.queued_bytes = 0
        if not handle:
            return
        try:
            lib.waveOutReset(handle)
        except (OSError, ValueError):
            pass
        keep = list(self.headers)
        self.headers = []
        for hdr in keep:
            try:
                lib.waveOutUnprepareHeader(handle, ctypes.byref(hdr), ctypes.sizeof(WAVEHDR))
            except (OSError, ValueError):
                pass
        try:
            lib.waveOutClose(handle)
        except (OSError, ValueError):
            pass
        self.paused = False


class AudioPlayer:
    """一个视频对应一个实例；重复 open() 会先把旧的彻底停掉。"""

    def __init__(self, fps: int, logger: Optional[logging.Logger] = None) -> None:
        self.log = (logger or logging.getLogger("dr")).getChild("audio")
        self._lock = threading.RLock()
        self._out: Optional[_WaveOut] = None
        self._proc: Optional[subprocess.Popen] = None
        self._path = ""
        self._fps = max(1, int(cfg_mod.clamp_fps(fps)))
        self._volume = 0
        self._muted = False
        self._paused = False
        self._silent = False
        self._waiting = False          # 起播/重排后，等第一批声音数据到位再出声
        self._session = 0              # 每次重排 +1，用来作废旧管道、旧线程
        self._thread: Optional[threading.Thread] = None
        self._halt = threading.Event()       # io 线程该退出了
        self._wake = threading.Event()       # 有闲置缓冲了 / 暂停状态变了
        self._head_done = False        # 当前管道的 WAV 文件头是否已经吃掉
        self._offset = 0.0             # 音频起点对应的视频秒数
        self._stamp: Optional[float] = None   # 本次起播/重排的时刻
        self._duration = 0.0           # 素材时长（秒），0 = 不知道
        self._total_frames = 0         # 整段素材在 fps 下共多少帧，0 = 不知道
        self._frame_id = 0             # 播放线程画过的总帧数
        self._last_check = 0.0
        self._last_correct = 0.0           # 上次重排时刻（冷却用）
        self._callback = WAVEOUTCALLBACK(self._on_done)   # 必须一直持有

    # --- 属性 ---------------------------------------------------------------
    @property
    def active(self) -> bool:
        return self._out is not None and not self._silent

    @property
    def silent(self) -> bool:
        return self._silent

    @property
    def paused(self) -> bool:
        return self._paused

    @property
    def volume(self) -> int:
        return self._volume

    @property
    def rate(self) -> int:
        out = self._out
        return out.rate if out is not None else SAMPLE_RATE

    # --- 生命周期 -----------------------------------------------------------
    def open(self, video_path: str) -> bool:
        """打开并开始出声。返回是否有声音；任何异常都只降级，不冒泡。"""
        path = str(video_path or "").strip().strip('"')
        self._hard_stop(join=True)
        if not path or self._muted:
            self._silent = bool(self._muted)
            return False
        exe = self._exe()
        if not _TEST_SOURCE and not exe.is_file():
            self.log.warning("未找到 %s，音频静音", exe)
            self._silent = True
            return False
        try:
            out = self._open_device()
        except Exception:                          # noqa: BLE001 - 音频坏不能带崩播放
            self.log.exception("waveOutOpen 异常，音频静音")
            self._silent = True
            return False
        if out is None:
            self._silent = True
            return False
        with self._lock:
            self._path = path
            self._out = out
            self._silent = False
            self._paused = False
            self._waiting = True
            self._offset = 0.0
            self._stamp = None
            self._frame_id = 0
            self._last_check = 0.0
            self._halt.clear()
            self._session += 1
            session = self._session
            out.apply_volume(self._volume)
            out.play_pause()               # 先挂起：第一帧画面出来之前不出声
            self._proc = self._spawn_pipe(out.rate, 0.0)
            self._thread = threading.Thread(target=self._io_loop, args=(session,),
                                            name="dr-audio", daemon=True)
            self._thread.start()
        self.log.info("开始音频 %.1fkHz 立体声", out.rate / 1000.0)
        return True

    def _open_device(self, rate: int = SAMPLE_RATE) -> Optional[_WaveOut]:
        """先按 44.1kHz 开，被拒再按系统混音采样率开。返回 None = 放弃出声。"""
        candidates = [rate]
        for extra in (48000, self._mixer_rate()):
            if extra and extra not in candidates:
                candidates.append(extra)
        last = WAVERR_BADFORMAT
        for candidate in candidates:
            out = _WaveOut(candidate)
            last = out.open()
            if last is None:
                return out
            out.close()
            if last != WAVERR_BADFORMAT:
                break
        self.log.warning("waveOutOpen 失败：%s", _err_text(int(last or WAVERR_BADFORMAT)))
        return None

    def _mixer_rate(self) -> int:
        """默认播放设备的采样率（WAVEOUTCAPS.dwFormats 低 15 位 = 采样率）。"""
        try:
            caps = ctypes.create_string_buffer(128)
            if _winmm().waveOutGetDevCapsW(0, ctypes.addressof(caps), 128) != MMSYSERR_NOERROR:
                return 0
            formats = struct.unpack_from("<I", caps.raw, 44)[0] & 0x7FFF
            rates = {0x1: 11025, 0x2: 22050, 0x4: 44100, 0x8: 48000}
            return rates.get(formats, 0)
        except (OSError, ValueError, struct.error, AttributeError):
            return 0

    def start(self) -> None:
        """开始播放：撤掉"等画面"的挂起。"""
        with self._lock:
            out = self._out
            if out is None:
                return
            self._paused = False
            if not self._waiting:
                out.play_resume()

    def pause(self) -> None:
        with self._lock:
            self._paused = True
            self._stamp = None           # 时钟作废，恢复时由首帧重建
            if self._out is not None:
                self._out.play_pause()
            self._wake.set()

    def resume(self) -> None:
        with self._lock:
            self._paused = False
            self._stamp = None
            if self._out is not None and not self._waiting:
                self._out.play_resume()
            self._wake.set()

    def stop(self) -> None:
        """停止：设备立刻关掉、管道杀掉，io 线程最多等 2 秒。不留 ffmpeg。"""
        self._hard_stop(join=True)
        self._silent = False

    def _hard_stop(self, join: bool) -> None:
        with self._lock:
            self._session += 1
            out, self._out = self._out, None
            self._paused = False
            self._waiting = False
            self._stamp = None
            self._halt.set()
        self._wake.set()
        if out is not None:
            try:
                out.close()                # reset 立即让回调停下，不会卡住
            except Exception:              # noqa: BLE001
                self.log.debug("关闭 waveOut 失败", exc_info=True)
        proc, self._proc = self._proc, None
        if proc is not None:
            _kill(proc)
        thread, self._thread = self._thread, None
        if join and thread is not None and thread.is_alive() \
                and thread is not threading.current_thread():
            thread.join(timeout=2.0)
        if join:
            # v1.1.0-fix：io 线程可能在 stop 的间隙里又 respawn 了一个管道，
            # 那个进程没被上面的 proc 引用到，会在停止后残留。这里兜底清扫登记表。
            _kill_leftovers()

    def set_volume(self, volume: int) -> None:
        with self._lock:
            self._volume = max(0, min(MAX_VOLUME, int(volume)))
            if self._out is not None:
                self._out.apply_volume(self._volume)

    def set_mute(self, mute: bool, path: str = "") -> None:
        """静音：停止音频管道（省 CPU）；取消静音再按旧文件重新打开。

        v1.1.0-fix：一开始就是静音时音频从没打开过，self._path 是空的；
        这时靠调用方把当前视频路径带进来（path），否则取消静音会什么都不做。
        """
        mute = bool(mute)
        with self._lock:
            if mute == self._muted:
                return
            self._muted = mute
            if path:
                self._path = path
            p = self._path
        if mute:
            self._hard_stop(join=True)
            self._silent = True
            self.log.info("静音：已停止音频管道")
        elif p:
            self.open(p)
            self.log.info("取消静音，已恢复音频")

    def set_fps(self, fps: int) -> None:
        """帧率一变，视频时钟推进速度就变：强制下一次 attach 重新对齐。"""
        with self._lock:
            self._fps = max(1, int(cfg_mod.clamp_fps(fps)))
            self._last_check = 0.0

    def adopt(self, duration_ms: int, total_frames: int) -> None:
        """告诉它素材时长与整段帧数（探测/解码器给的），用于循环边界判断。"""
        with self._lock:
            self._duration = max(0.0, (duration_ms or 0) / 1000.0)
            self._total_frames = max(1, int(total_frames)) if total_frames else 0

    def sync_frames(self, frames: int, video_pos: float) -> None:
        """播放线程已画 frames 帧、当前画面在 video_pos 秒处：按它重建音频时钟。"""
        with self._lock:
            self._frame_id = max(0, int(frames))
            if self._stamp is not None:
                self._stamp = time.perf_counter()
                self._offset = float(video_pos)

    # --- 与视频时钟对齐（播放线程每帧调一次）--------------------------------
    def attach(self, frame_id: int, video_pos: float) -> None:
        """推进帧时钟并做偏差校正。不碰管道、不阻塞；重排只打标记，由 io 线程执行。"""
        with self._lock:
            frame_id = int(frame_id)
            if frame_id > self._frame_id:
                self._frame_id = frame_id
            out = self._out
            if out is None or self._silent:
                return
            if self._waiting:
                if frame_id >= WAIT_FRAMES:         # 15 帧还没等到声音就不等了
                    self._waiting = False
                    if not self._paused:
                        out.play_resume()
                    self._stamp = time.perf_counter()
                    self._offset = float(video_pos)
                return
            if self._paused:
                return
            now = time.perf_counter()
            if now - self._last_check < TICK_GAP:
                return
            self._last_check = now
            if self._stamp is None:
                self._stamp = now
                self._offset = float(video_pos)
                return
            # v1.1.0-fix：手上还有没播出去的数据（最多 4×48ms），那部分还没"响"，要减掉
            latency = out.queued_bytes / float(BYTES_PER_MS) / 1000.0
            drift = self._offset + (now - self._stamp) - latency - float(video_pos)
            if abs(drift) <= DRIFT_TOLERANCE:
                return
            if abs(drift) >= DRIFT_SUSPECT and abs(video_pos) < 0.2:
                # 画面在片头却差出几百毫秒：更像换了时长不同的文件 → 重建时钟即可
                self._stamp = now
                self._offset = float(video_pos)
                return
            if now - self._last_correct < DRIFT_COOLDOWN:
                return                       # 刚重排过，先让它跑一会儿，别连环重启
            self._last_correct = now
            self.log.info("音画偏差 %+.0fms 超出 %dms，音频重排到 %.2fs",
                          drift * 1000.0, int(DRIFT_TOLERANCE * 1000), max(0.0, video_pos))
            self._waiting = True
            self._stamp = None
            self._offset = max(0.0, float(video_pos))
            self._wake.set()

    # --- io 线程：补写 / 重排 / 循环重开 ------------------------------------
    def _io_loop(self, session: int) -> None:
        empty_runs = 0
        while not self._halt.is_set() and session == self._session:
            try:
                if self._seek_requested():
                    self._do_seek(session)
                    empty_runs = 0
                    continue
                state = self._fill(session)
                if state is None:
                    self._wake.wait(0.05)
                    self._wake.clear()
                    continue
                if state:
                    empty_runs = 0
                    continue
                empty_runs += 1
                if empty_runs == 1:
                    self.log.info("音频管道退出")
                if empty_runs >= MAX_EMPTY_RUNS:
                    with self._lock:
                        if session == self._session:
                            self._silent = True
                    self.log.warning("音频管道连续读不到数据，本次静音")
                    return
                if self._halt.wait(RESPAWN_GAP):
                    return
                self._respawn(session)
                empty_runs = 0
            except Exception:                        # noqa: BLE001 - 音频线程绝不带崩播放
                self.log.exception("音频线程异常，停止音频")
                with self._lock:
                    if session == self._session:
                        self._silent = True
                return

    def _seek_requested(self) -> bool:
        with self._lock:
            return self._out is not None and self._stamp is None and not self._paused

    def _fill(self, session: int):
        """读一块 PCM 交给系统。True=成功，False=读不到数据，None=在等。"""
        with self._lock:
            out = self._out
            if out is None or session != self._session:
                return False
            paused = self._paused
            if out.paused and not paused:
                out.play_resume()
            elif not out.paused and paused:
                out.play_pause()
            if paused or out.queued_bytes >= BLOCK_BYTES or out.free_index() is None:
                return None                   # 暂停或手上还有没播完的：先别读（背压）
        if self._read_head():
            return False
        data = self._read_exact(SUBMIT_BYTES)
        if not data:
            return False
        with self._lock:
            if session != self._session or self._out is None:
                return False
            if self._waiting and not self._paused:
                self._waiting = False
                self._stamp = time.perf_counter()
                self._out.play_resume()
            return self._out.submit(data)

    def _read_head(self) -> bool:
        """每条管道只读一次 WAV 文件头。返回 True = 读失败了（管道里没声音）。"""
        if self._head_done:
            return False
        self._head_done = True
        proc = self._proc
        stream = proc.stdout if proc is not None else None
        if stream is None:
            return True
        try:
            head = b""
            while len(head) < 12:
                chunk = stream.read(12 - len(head))
                if not chunk:
                    return True
                head += chunk
            if not head.startswith(b"RIFF"):
                return True                    # 输出不是 WAV（多半把报错写进了 stdout）
            while True:
                hdr = b""
                while len(hdr) < 8:
                    chunk = stream.read(8 - len(hdr))
                    if not chunk:
                        return True
                    hdr += chunk
                cid, size = hdr[:4], struct.unpack("<I", hdr[4:])[0]
                if cid == b"data":
                    return False
                left = size + (size & 1)       # 块按偶数字节对齐
                while left > 0:
                    chunk = stream.read(min(left, 64 * 1024))
                    if not chunk:
                        return True
                    left -= len(chunk)
        except (OSError, ValueError, struct.error):
            return True

    def _read_exact(self, need: int) -> bytes:
        """定长读：readinto 直接进预分配缓冲；读不齐就把已有的返回。"""
        proc = self._proc
        stream = proc.stdout if proc is not None else None
        if stream is None:
            return b""
        buf = bytearray(need)
        mv = memoryview(buf)
        got = 0
        try:
            while got < need:
                n = stream.readinto(mv[got:])
                if not n:
                    break
                got += n
        except (OSError, ValueError):
            pass
        return bytes(mv[:got])

    def _do_seek(self, session: int) -> None:
        """按 _offset 重开管道：旧设备立刻关掉，等新数据到了再出声。"""
        with self._lock:
            if session != self._session or self._out is None:
                return
            target = self._offset
            old = self._out
            try:
                fresh = self._open_device(old.rate)
            except Exception:                  # noqa: BLE001
                self.log.exception("waveOutOpen 异常，音频静音")
                fresh = None
            if fresh is None:
                self._silent = True
                return
            self._out = fresh
            fresh.apply_volume(self._volume)
            fresh.play_pause()
            proc, self._proc = self._proc, None
            self._head_done = False
        old.close()
        if proc is not None:
            _kill(proc)
        proc = self._spawn_pipe(fresh.rate, max(0.0, target))
        with self._lock:
            if session == self._session:
                self._proc = proc

    def _respawn(self, session: int) -> None:
        """整段播完：重新起管道接上视频画面当前位置（循环边界对齐）。"""
        with self._lock:
            if session != self._session or self._out is None:
                return
            out = self._out
            target = self._offset
            if self._stamp is not None:
                target = self._offset + (time.perf_counter() - self._stamp)
            if self._duration > 0.0:
                target %= self._duration
            self._offset = max(0.0, target)
            self._stamp = None
            self._waiting = True
            self._head_done = False
            out.play_pause()
            proc, self._proc = self._proc, None
        if proc is not None:
            _kill(proc)
        proc = self._spawn_pipe(out.rate, max(0.0, target))
        with self._lock:
            if session == self._session:
                self._proc = proc
        self.log.info("音频重新开始（接视频 %.2fs）", max(0.0, target))

    @staticmethod
    def _exe():
        return _TEST_EXE or cfg_mod.ffmpeg_path()

    def _spawn_pipe(self, rate: int, seek: float) -> Optional[subprocess.Popen]:
        """起第二条 ffmpeg，把音轨转成 WAV 写到管道。"""
        exe = str(self._exe())
        try:
            proc = subprocess.Popen(
                self._build_cmd(exe, rate, seek), stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL, bufsize=0,
                creationflags=CREATE_NO_WINDOW)
        except OSError as exc:
            self.log.warning("音频管道启动失败：%s", exc)
            with self._lock:
                self._silent = True
            return None
        _TRACKED.append(proc)
        self._head_done = False
        return proc

    def _build_cmd(self, exe: str, rate: int, seek: float) -> list[str]:
        cmd = [exe, "-hide_banner", "-loglevel", "error", "-nostdin"]
        skip = max(0.0, float(seek) - _as_float(_TEST_SEEK_PREFIX))
        if skip > 0.001:
            cmd += ["-ss", f"{skip:.3f}"]     # 放在 -i 之前：快速定位
        if _TEST_SOURCE:
            cmd += _TEST_SOURCE.split()
        cmd += ["-i", _TEST_INPUT or self._path]
        cmd += ["-vn", "-acodec", "pcm_s16le", "-ar", str(rate), "-ac", str(CHANNELS),
                "-f", "wav", "-"]
        return cmd

    # --- waveOut 回调 -------------------------------------------------------
    def _on_done(self, handle, msg: int, instance, _param1, _param2) -> None:
        """WOM_DONE：把这块标成闲置并唤醒 io 线程。绝不能在这里读管道或阻塞。"""
        if msg != WOM_DONE or not instance:
            return
        out = self._out
        if out is None or out.handle != int(handle or 0):
            return
        try:
            hdr = ctypes.cast(int(instance), ctypes.POINTER(WAVEHDR))[0]
            index = int(hdr.dwUser)
            size = int(hdr.dwBufferLength)
        except (TypeError, ValueError):
            return
        out.mark_done(index, size)
        self._wake.set()


def _kill_leftovers() -> None:
    """兜底清扫：登记表里还有活着就用 _kill 收掉，已退出的直接摘掉。"""
    for proc in list(_TRACKED):
        if proc.poll() is None:
            _kill(proc)
        elif proc in _TRACKED:
            _TRACKED.remove(proc)


def _kill(proc: subprocess.Popen) -> None:
    """terminate → 等 1s → kill，确认退出后关管道、从登记表摘掉（v1.1.0）。"""
    try:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=1.0)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=1.0)
    except (OSError, subprocess.TimeoutExpired):
        pass
    if proc.stdout is not None:
        try:
            proc.stdout.close()
        except OSError:
            pass
    if proc in _TRACKED:
        _TRACKED.remove(proc)

