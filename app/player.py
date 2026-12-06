# v1.1.0
"""player —— 播放线程：取帧 → 上屏 → 节流 → 循环，把 decoder 和 renderer 串起来。

对外接口：
    Player(config, renderer, logger, on_state)
        .play(video_path) -> bool / .pause() / .resume() / .toggle() / .stop()
        .set_fps(fps) / .set_volume(v) / .set_mute(b) / .set_auto_pause_fullscreen(b)
        .on_windows(hwnds) / .is_playing() / .lingering_pids()
        .state / .current_path / .media / .message / .audio

节流用 perf_counter 的绝对时间基准 + 补偿 sleep，不用「固定睡 1/fps」：后者会把
每帧处理耗时累加进去，跑久了必然掉帧。落后超过 2 帧就把基准重置到当前时刻，
宁肯丢帧也不堆积。暂停走 threading.Event 等待，不空转。

v1.1.0：
- 音频（audio.AudioPlayer）。对齐只用两样东西：播放线程的帧计数（÷素材帧率 =
  视频位置）和音频自己的起播时刻，偏差超过 50ms 才让音频重排。循环边界由音频播完
  自己重开对齐 —— 视频按自己的实际帧数回到片头，不依赖 -stream_loop。
- 全屏自动暂停（config.auto_pause_fullscreen）：独立 1 秒巡检线程；判定成立就只停
  贴图、不停解码器（回来时手上永远是最近一帧，不会黑屏）。
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Callable, Iterable, Optional

from . import config as cfg_mod
from .audio import AudioPlayer, lingering_pids as audio_lingering
from .decoder import FFmpegDecoder, lingering_pids
from .probe import MediaInfo, probe

STATE_IDLE, STATE_PLAYING, STATE_PAUSED = "idle", "playing", "paused"
STATE_STOPPED, STATE_ERROR = "stopped", "error"
STATS_INTERVAL = 60.0        # 每 60 秒写一行性能日志
LATE_FRAMES = 2              # 落后超过 2 帧 → 丢帧并重置基准（v1.1.0 不变）
ACQUIRE_RETRY = 3.0          # 壁纸窗口没找到时的重试间隔
POLL_EMPTY = 0.004           # 队列空时的小睡，避免空转占满一个核
POLL_WAIT = 0.20             # 暂停时的等待片长
GUARD_INTERVAL = 0.12        # 自愈巡检间隔：桌面被系统重绘后最多这么久就补回画面
REPAINT_LOG_GAP = 15.0       # 自愈日志限流，免得每 0.12 秒刷一行
STALL_GAP = 0.30             # 超过这么久没画上新帧就算"断档"，断档期间持续保画面
FULLSCREEN_INTERVAL = 1.0    # 全屏巡检间隔：1 秒，别塞进 0.12 秒的自愈线程
FPS_HINT_GAP = 0.35          # 两帧间隔超过这个数（丢帧/卡顿）就不拿它估素材帧率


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
        self.audio = AudioPlayer(cfg_mod.clamp_fps(config.fps), self.log)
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
        # --- v1.1.0 新增 ---
        self._fullscreen = False          # 当前是否因全屏应用而停画
        self._fs_thread: Optional[threading.Thread] = None   # 全屏巡检（1 秒间隔）
        self._audio_logged = False
        self._avg_interval = 0.0          # 平滑后的实际帧间隔（只在播放中算）
        self._forced_fps = 0              # 探测失败时按实测节奏推出来的素材帧率
        self._hwnds: list[int] = []       # 本程序自己的窗口（全屏判定要排除）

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
        # 不循环时让解码器按素材自己的节奏出帧（-r 只决定"多快画"，内容本身仍是
        # 素材自己那么快），音频对齐要的是真实播放时长，不是被拉到界面帧率后的速度。
        rate = fps if self.config.loop else 0
        decoder = FFmpegDecoder(path, size[0], size[1], fps, loop=self.config.loop,
                                ffmpeg_exe=str(cfg_mod.ffmpeg_path()), rate=rate)
        decoder.start()
        if decoder.error:
            return self._fail(decoder.error)
        self.audio.stop()                     # 先静下来：换片时不能带着上一段的声音
        self.audio = AudioPlayer(fps, self.log)
        self.audio.adopt(info.duration_ms, 0)
        with self._lock:
            self._fps = fps
            self.media = info
            self.current_path = path
            self.message = ""
            self._drawn = self._lost = 0
            self._held = None
            self._last_stats = time.perf_counter()
            self._audio_logged = False
            self._avg_interval = 0.0
            self._forced_fps = 0
            self._stop.clear()
            self._resume.set()
            self._decoder = decoder
            self._thread = threading.Thread(target=self._loop, name="dr-player", daemon=True)
            self._thread.start()
            self._guard_stop.clear()
            self._guard = threading.Thread(target=self._guard_loop, name="dr-guard", daemon=True)
            self._guard.start()
        if self.config.auto_pause_fullscreen:
            self._ensure_fs_thread()
        self.config.video_path = path
        self._set_state(STATE_PLAYING)
        self.log.info("开始播放 %s（%dx%d @%dfps 循环=%s）", path, size[0], size[1],
                      fps, self.config.loop)
        return True

    def pause(self) -> None:
        self._resume.clear()
        self.audio.pause()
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
            self.audio.resume()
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
        self.audio.stop()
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
        self.audio.set_fps(self._fps)

    def set_volume(self, volume: int) -> None:
        """音量 0–100，立即生效（写进配置由调用方负责）。"""
        self.config.volume = max(0, min(100, int(volume)))
        self.audio.set_volume(self.config.volume)
        self.log.info("音量=%d", self.config.volume)

    def set_mute(self, mute: bool) -> None:
        """静音开关：开静音直接停音频管道（省 CPU），关静音按当前视频重新起。"""
        self.config.mute = bool(mute)
        if self.media is not None:
            self.audio.adopt(self.media.duration_ms,
                             self._decoder.frames_total() if self._decoder else 0)
        self.audio.set_mute(self.config.mute, self.current_path)

    def set_auto_pause_fullscreen(self, enabled: bool) -> None:
        """全屏自动暂停：勾上立刻生效（起巡检线程），取消则马上恢复贴图。"""
        self.config.auto_pause_fullscreen = bool(enabled)
        if enabled:
            self._ensure_fs_thread()
        elif self._fullscreen:
            self._fullscreen = False
            self.log.info("全屏自动暂停已关闭，恢复贴图")

    def on_windows(self, hwnds: Iterable[int]) -> None:
        """主程序把自己（和托盘等）的窗口句柄登记进来，全屏判定时排除它们。"""
        self._hwnds = [int(h) for h in hwnds if h]

    def is_playing(self) -> bool:
        thread = self._thread
        return self.state == STATE_PLAYING and bool(thread and thread.is_alive())

    def lingering_pids(self) -> list[int]:
        """退出流程用：确认没有 ffmpeg 残留（视频解码 + 音频两条管道）。"""
        return lingering_pids() + audio_lingering()

    # --- 播放线程 -----------------------------------------------------------
    def _loop(self) -> None:
        next_at = time.perf_counter()
        last_acquire = 0.0
        last_frame_at = 0.0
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
                    if self.renderer.is_ready:
                        self._maybe_start_audio(decoder)   # 窗口就绪后才起声音
                else:
                    self._stop.wait(0.1)
                continue
            if self._fullscreen:
                # 全屏应用盖住了桌面：只停贴图，解码器照跑。占位小睡，别空转。
                self._stop.wait(0.05)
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
            self._maybe_start_audio(decoder)   # 第一帧到手且壁纸窗口就绪 → 起音频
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
            now = time.perf_counter()
            # 估素材的真实帧间隔：被我们丢掉的间隔不算，免得把丢帧算成慢素材
            if last_frame_at and now - last_frame_at <= FPS_HINT_GAP:
                gap = now - last_frame_at
                self._avg_interval = gap if not self._avg_interval \
                    else self._avg_interval * 0.9 + gap * 0.1
            last_frame_at = now
            if not self._fullscreen:
                self.audio.attach(decoder.frames_total(), self._video_pos(decoder))
                next_at = self._pace(next_at)
            else:
                self._stop.wait(0.05)
                next_at = time.perf_counter()   # 不拖进度：回来时不会瞬间"追帧"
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
        全屏自动暂停时不贴图（看不见），但像素真被改了要把桌面"认账"成我们的画面，
        免得退出全屏后系统原壁纸一直盖在上面。
        """
        stall_logged = 0.0
        while not self._guard_stop.wait(GUARD_INTERVAL):
            frame = self._held
            decoder = self._decoder
            if frame is None or decoder is None or not self.renderer.is_ready:
                continue
            try:
                if self._fullscreen:
                    self.renderer.note_passive_repaint()
                    continue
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

    def _fullscreen_loop(self) -> None:
        """全屏巡检：每秒一次。判定成立就停贴图，不成立就恢复（墙纸层本来就是
        实时画的，回来时下一帧立刻可见，不需要额外补画）。"""
        from . import win32            # 放函数内：模块导入期不碰 Win32
        while not self._guard_stop.wait(FULLSCREEN_INTERVAL):
            try:
                hold = False
                if self.config.auto_pause_fullscreen and self._decoder is not None:
                    hold = win32.fullscreen_window(self._hwnds) is not None
                if hold != self._fullscreen:
                    self._fullscreen = hold
                    if hold:
                        self.log.info("检测到全屏应用，自动暂停贴图（解码继续）")
                        # v1.1.0-fix：画面暂停了声音也得停，否则看电影/游戏时壁纸声音还在响
                        try:
                            self.audio.pause()
                        except Exception:            # noqa: BLE001
                            pass
                    else:
                        self.log.info("全屏应用已退出，恢复贴图")
                        try:
                            if self.state == STATE_PLAYING:
                                self.audio.resume()
                        except Exception:            # noqa: BLE001
                            pass
            except Exception:                    # noqa: BLE001 - 巡检线程不能把播放带崩
                self.log.debug("全屏巡检异常", exc_info=True)

    def _ensure_fs_thread(self) -> None:
        thread = self._fs_thread
        if thread is None or not thread.is_alive():
            self._guard_stop.clear()            # 与自愈线程共用停止信号，两者一起退出
            self._fs_thread = threading.Thread(target=self._fullscreen_loop,
                                               name="dr-fullscreen", daemon=True)
            self._fs_thread.start()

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
        if self.audio.active:
            self.log.info("音频：音量=%d 静音=%s 状态=%s", self.config.volume,
                          self.config.mute, "暂停" if self.audio.paused else "播放")
        self._drawn = 0

    # --- 内部 ---------------------------------------------------------------
    def _target_size(self) -> tuple[int, int]:
        """解码目标尺寸 = 虚拟桌面；拿不到就退回 1920x1080，保证 ffmpeg 参数合法。"""
        w, h = getattr(self.renderer, "size", (0, 0)) or (0, 0)
        return (w or 1920, h or 1080)

    def _material_fps(self) -> int:
        """素材的真实帧率：优先探测结果，其次实测节奏推算，最后退回界面帧率。"""
        info = self.media
        if info is not None and info.ok and info.fps > 0:
            return max(1, int(round(info.fps)))
        if self._forced_fps:
            return self._forced_fps
        if self._avg_interval > 0.005:
            guess = max(1, int(round(1.0 / self._avg_interval)))
            if 5 <= guess <= 120:            # 离谱的估计不要，免得音频被带偏
                self._forced_fps = guess
                return guess
        return max(1, int(self._fps))

    def _video_pos(self, decoder: FFmpegDecoder) -> float:
        """播放线程眼里的"视频播到第几秒"：产出帧数 ÷ 管道每秒产出帧数。

        v1.1.0-fix：以前除以"猜出来的素材帧率"，猜错（19 vs 24）就让位置虚高 1.26 倍，
        音频永远追不上、只能反复重排。管道用 -r N 时一帧恒等于 1/N 秒，用它最准；
        画面走 -stream_loop 循环时位置要按素材时长取模，否则第二个循环起就一路虚增。
        """
        pos = decoder.frames_total() / float(decoder.active_rate)
        if self.config.loop:
            span = 0.0
            info = self.media
            if info is not None and info.ok and info.duration_ms > 0:
                span = info.duration_ms / 1000.0
            if span > 0.5:
                pos %= span
        return pos

    def _maybe_start_audio(self, decoder: FFmpegDecoder) -> None:
        """首次上屏那一刻才起音频：这时 _video_pos 已经稳稳地是零点多秒。

        静音时不启动管道（config.mute = True 直接跳过，不浪费 CPU）。
        """
        if self._audio_logged or not self.current_path:
            return
        if self.config.mute:
            self._audio_logged = True
            return
        info = self.media
        self.audio.adopt(info.duration_ms if info else 0, decoder.frames_total())
        self._audio_logged = True            # 成功失败都只试一次，免得反复起进程
        if self.audio.open(self.current_path):
            self.log.info("音频已开始：音量=%d", self.config.volume)
        else:
            self.log.info("无音轨或音频不可用，本次无声播放")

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
            self._fullscreen = False
        self._guard_stop.set()
        guard, self._guard = self._guard, None
        if guard is not None and guard.is_alive() and guard is not threading.current_thread():
            guard.join(timeout=1.0)
        fs, self._fs_thread = self._fs_thread, None
        if fs is not None and fs.is_alive() and fs is not threading.current_thread():
            fs.join(timeout=1.0)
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
        """兼容旧调用：全屏自动暂停判定成立时返回 True（判定在 1 秒巡检线程里做）。"""
        return bool(self._fullscreen and self.config.auto_pause_fullscreen)

    def _mode(self) -> str:   
        pass

