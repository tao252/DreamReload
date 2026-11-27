"""player —— 播放线程：取帧 → 上屏 → 节流 → 循环，把 decoder 和 renderer 串起来。

对外接口：
    Player(config, renderer, logger, on_state)
        .play(video_path) -> bool / .pause() / .resume() / .toggle() / .stop()
        .set_fps(fps) / .is_playing() / .lingering_pids()
        .state / .current_path / .media / .message

节流用 perf_counter 的绝对时间基准 + 补偿 sleep，不用「固定睡 1/fps」：后者会把
每帧处理耗时累加进去，跑久了必然掉帧。落后超过 2 帧就把基准重置到当前时刻，
宁肯丢帧也不堆积。暂停走 threading.Event 等待，不空转。

v0.2 接口位：config.auto_pause_fullscreen 已持久化，_fullscreen_hold() 目前恒 False。
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Callable, Optional

from . import config as cfg_mod
from .decoder import FFmpegDecoder, lingering_pids
from .probe import MediaInfo, probe

STATE_IDLE, STATE_PLAYING, STATE_PAUSED = "idle", "playing", "paused"
STATE_STOPPED, STATE_ERROR = "stopped", "error"
STATS_INTERVAL = 60.0        # 每 60 秒写一行性能日志
LATE_FRAMES = 2              # 落后超过 2 帧 → 丢帧并重置基准
ACQUIRE_RETRY = 3.0          # 壁纸窗口没找到时的重试间隔
POLL_EMPTY = 0.004           # 队列空时的小睡，避免空转占满一个核
POLL_WAIT = 0.20             # 暂停时的等待片长
GUARD_INTERVAL = 0.12        # 自愈巡检间隔：桌面被系统重绘后最多这么久就补回画面
REPAINT_LOG_GAP = 15.0       # 自愈日志限流，免得每 0.12 秒刷一行
STALL_GAP = 0.30             # 超过这么久没画上新帧就算"断档"，断档期间持续保画面


class Player:
    def __init__(self, config: cfg_mod.Config, renderer, logger: Optional[logging.Logger],
                 on_state: Optional[Callable[[str], None]] = None) -> None:
        self.config = config
        self.renderer = renderer
        self.log = (logger or logging.getLogger("dr")).getChild("player")
        self.on_state = on_state or (lambda _s: None)
        self.current_path = ""
        self.state = STATE_IDLE
        self.media: Optional[MediaInfo] = None
        self.message = ""
        self._decoder: Optional[FFmpegDecoder] = None
        self._thread: Optional[threading.Thread] = None
        self._stop = threading.Event()
        self._resume = threading.Event()
        self._resume.set()
        self._lock = threading.RLock()
        self._fps = cfg_mod.clamp_fps(config.fps)
        self._drawn = 0
        self._lost = 0
        self._held = None            # 最近一次画上去的那一帧（memoryview，自愈用）
        self._last_draw_at = 0.0     # 最近一次成功上屏的时刻（断档保画面用）
        self._guard: Optional[threading.Thread] = None
        self._guard_stop = threading.Event()
        self._guard_stop.set()
        self._repaints = 0
        self._last_repaint_log = 0.0
        self._last_stats = time.perf_counter()

    # --- 对外控制 -----------------------------------------------------------
    def play(self, video_path: str) -> bool:
        """探测 → 接管壁纸窗口 → 起解码 → 起播放线程。失败返回 False 并回调原因。"""
        path = str(video_path or "").strip().strip('"')
        if not path:
            return self._fail("未选择视频文件")
        if not cfg_mod.ffmpeg_available():
            return self._fail(f"未找到 {cfg_mod.ffmpeg_path()}，请放入 ffmpeg 静态版后重试")
        info = probe(path)
        if not info.ok and info.error.startswith("文件不存在"):
            return self._fail(info.error)
        if not info.ok:
            # ffprobe 缺失或探测不出来都不拦路：尺寸按屏幕算，能不能解交给 ffmpeg 判断
            self.log.warning("探测未成功（仍尝试播放）：%s", info.error)

        self._teardown()                      # 旧画面先干净退出（阻塞操作全在锁外）
        if not self.renderer.acquire():
            self.log.warning("壁纸窗口暂不可用，播放线程会持续重试接管")
        fps = cfg_mod.clamp_fps(self.config.fps)
        size = self._target_size()
        decoder = FFmpegDecoder(path, size[0], size[1], fps, loop=self.config.loop,
                                ffmpeg_exe=str(cfg_mod.ffmpeg_path()))
        decoder.start()
        if decoder.error:
            return self._fail(decoder.error)
        with self._lock:
            self._fps = fps
            self.media = info
            self.current_path = path
            self.message = ""
            self._drawn = self._lost = 0
            self._held = None
            self._last_stats = time.perf_counter()
            self._stop.clear()
            self._resume.set()
            self._decoder = decoder
            self._thread = threading.Thread(target=self._loop, name="dr-player", daemon=True)
            self._thread.start()
            self._guard_stop.clear()
            self._guard = threading.Thread(target=self._guard_loop, name="dr-guard", daemon=True)
            self._guard.start()
        self.config.video_path = path
        self._set_state(STATE_PLAYING)
        self.log.info("开始播放 %s（%dx%d @%dfps 循环=%s）", path, size[0], size[1],
                      fps, self.config.loop)
        return True

    def pause(self) -> None:
        self._resume.clear()
        if self.state == STATE_PLAYING:
            self._set_state(STATE_PAUSED)
            self.log.info("已暂停")

    def resume(self) -> None:
        if self._decoder is None:
            if self.current_path:
                self.play(self.current_path)     # stop 之后重新起
            return
        if not self._resume.is_set():
            self._resume.set()
            if self._decoder:
                self._held = None            # drain() 会把所有缓冲收回去，旧引用作废
                self._decoder.drain()
            self._set_state(STATE_PLAYING)
            self.log.info("已继续")

    def toggle(self) -> str:
        """托盘「暂停/继续」用，返回切换后的状态。"""
        if self.state == STATE_PAUSED:
            self.resume()
        else:
            self.pause()
        return self.state

    def stop(self) -> None:
        self._teardown()
        if hasattr(self.renderer, "release"):
            self.renderer.release()       # 让资源管理器重绘原壁纸，桌面才算交还系统
        with self._lock:
            self.current_path = ""
            self.media = None
        self._set_state(STATE_STOPPED)
        self.log.info("已停止播放")

    def set_fps(self, fps: int) -> None:
        """运行中改帧率：立即作用于节流，不重开解码器对象。"""
        self._fps = cfg_mod.clamp_fps(fps)
        self.config.fps = self._fps
        if self._decoder is not None:
            self._decoder.set_fps(self._fps)

    def is_playing(self) -> bool:
        thread = self._thread
        return self.state == STATE_PLAYING and bool(thread and thread.is_alive())


    def lingering_pids(self) -> list[int]:
        """退出流程用：确认没有 ffmpeg 残留。"""
        return lingering_pids()

    # --- 播放线程 -----------------------------------------------------------
    def _loop(self) -> None:
        next_at = time.perf_counter()
        last_acquire = 0.0
        warned = False
        while not self._stop.is_set():
            if not self._resume.wait(timeout=POLL_WAIT):
                continue                                   # 暂停中，不空转
            decoder = self._decoder
            if decoder is None:
                break
            if not self.renderer.is_ready:
                now = time.perf_counter()
                if now - last_acquire >= ACQUIRE_RETRY:
                    last_acquire = now
                    self.renderer.acquire()
                else:
                    self._stop.wait(0.1)
                continue
            frame = decoder.get_frame()
            if frame is None:
                if not decoder.is_alive():
                    if not warned:
                        warned = True
                        self.message = decoder.error or "解码已结束"
                        self.log.warning("解码异常：%s（播放线程继续等待恢复）", self.message)
                        self.on_state(f"{STATE_ERROR}: {self.message}")
                    self._stop.wait(0.5)
                else:
                    self._stop.wait(POLL_EMPTY)
                continue
            warned = False
            # BITMAPINFO 必须和帧缓冲真实尺寸一致，所以按解码器尺寸画，
            # 由 StretchDIBits 缩放到客户区（正常情况下两者本来就相同）。
            self._held = frame              # 先挂上引用，重绘/自愈都以这一帧为准
            try:
                if self.renderer.draw(frame, (decoder.width, decoder.height)):
                    self._drawn += 1
                    self._last_draw_at = time.perf_counter()
                else:
                    self._lost += 1
            finally:
                # 只还"更旧的"那几帧，最新这一帧留着：桌面被系统重绘时能原样糊回去
                decoder.release_frames(keep_last=True)
            next_at = self._pace(next_at)
            self._maybe_log_stats(decoder)
        # 线程自己退出时不再持锁清理：stop() / play() 会在锁外统一收尾。
        # 这里要是去抢 self._lock，就会和正在 join 本线程的调用方互等到超时。

    def _guard_loop(self) -> None:
        """自愈：桌面被资源管理器重绘成原壁纸时，把手上这一帧原样补回去。

        WorkerW 上的像素不是"永久贴纸"：切主题、刷新桌面、壁纸幻灯片换图、
        explorer 重建 WorkerW，都会让它退回原壁纸。没有巡检时只能等下一帧，
        而真正卡住（解码重启、系统抢占 CPU、超大素材解不动）时可能一两秒都没有
        下一帧，用户看到的就是"视频变回默认壁纸，过会儿又变回来"。

        两种情况都管：
          1) 像素被人改过（GetPixel 采样点与上一帧不符）→ 立刻重画；
          2) 正在播放却超过 STALL_GAP 没有新帧（解码跟不上）→ 每轮都重画一次。
             第 2 种必须有，因为解码卡住时桌面上那帧可能是很久以前的画面，
             而系统随时可能把它擦回原壁纸。
        暂停时不重画（画面本来就该停住），但像素被改照样补回。
        """
        stall_logged = 0.0
        while not self._guard_stop.wait(GUARD_INTERVAL):
            frame = self._held
            decoder = self._decoder
            if frame is None or decoder is None or not self.renderer.is_ready:
                continue
            try:
                stalled = (self.state == STATE_PLAYING
                           and time.perf_counter() - self._last_draw_at > STALL_GAP)
                if stalled:
                    if not self.renderer.draw(frame, (decoder.width, decoder.height)):
                        continue
                    now = time.perf_counter()
                    if now - stall_logged >= REPAINT_LOG_GAP:
                        stall_logged = now
                        self.log.warning("帧断档超过 %.1fs，已用上一帧保持画面（解码跟不上？）",
                                         STALL_GAP)
                    continue
                if not self.renderer.repaint_if_repainted(frame, (decoder.width, decoder.height)):
                    continue
            except (ValueError, OSError):   # 缓冲刚被别人收回，下一轮重来
                self._held = None
                continue
            self._repaints += 1
            now = time.perf_counter()
            if now - self._last_repaint_log >= REPAINT_LOG_GAP:
                self._last_repaint_log = now
                self.log.warning("桌面被系统重绘，已补回画面（累计 %d 次）", self._repaints)

    def _pace(self, next_at: float) -> float:
        """按绝对时间基准推进；落后超过 LATE_FRAMES 就重置基准（等效丢帧）。"""
        interval = 1.0 / max(1, self._fps)
        next_at += interval
        now = time.perf_counter()
        if next_at < now:
            if now - next_at > interval * LATE_FRAMES:
                self._lost += 1
                next_at = now + interval
        else:
            time.sleep(next_at - now)
        return next_at

    def _maybe_log_stats(self, decoder: FFmpegDecoder) -> None:
        now = time.perf_counter()
        window = now - self._last_stats
        if window < STATS_INTERVAL:
            return
        self._last_stats = now
        self.log.info("fps=实际%.1f/目标%d 丢帧=%d 解码丢弃=%d 帧字节=%d 自愈=%d",
                      self._drawn / window, self._fps, self._lost,
                      decoder.frames_dropped(), decoder.frame_size, self._repaints)
        self._drawn = 0

    # --- 内部 ---------------------------------------------------------------
    def _target_size(self) -> tuple[int, int]:
        """解码目标尺寸 = 虚拟桌面；拿不到就退回 1920x1080，保证 ffmpeg 参数合法。"""
        w, h = getattr(self.renderer, "size", (0, 0)) or (0, 0)
        return (w or 1920, h or 1080)

    def _teardown(self, join_timeout: float = 2.0) -> None:
        """停播放线程与解码器。杀子进程、join 线程这些阻塞动作全部在锁外做。

        旧写法在持有 self._lock 的同时 join 播放线程，而播放线程退出时又要拿同一把
        锁——两边互等，只能走满 6 秒超时，于是每次「停止」和退出都白卡 6 秒。
        现在只把引用在锁内交换出来，之后在锁外收尾，两边互不相等。
        """
        with self._lock:
            self._stop.set()
            self._resume.set()
            decoder, thread = self._decoder, self._thread
            self._decoder = None
            self._thread = None
            self._held = None
        self._guard_stop.set()
        guard, self._guard = self._guard, None
        if guard is not None and guard.is_alive() and guard is not threading.current_thread():
            guard.join(timeout=1.0)
        if decoder is not None:
            decoder.stop()
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=join_timeout)

    def _fail(self, reason: str) -> bool:
        self.message = reason
        self.state = STATE_ERROR
        self.log.error(reason)
        self.on_state(f"{STATE_ERROR}: {reason}")
        return False

    def _set_state(self, state: str) -> None:
        self.state = state
        self.on_state(state)

    def _fullscreen_hold(self) -> bool:
        """v0.2：检测到独占全屏应用时返回 True，播放线程据此自动挂起。"""
        return False
