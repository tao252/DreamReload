# v1.2.1
"""player —— 播放线程：取帧 → 上屏 → 节流 → 循环，把 decoder 和 renderer 串起来。

对外接口：
    Player(config, renderer, logger, on_state)
        .play(video_path) -> bool / .pause() / .resume() / .toggle() / .stop()
        .set_fps(fps) / .set_volume(v) / .set_mute(b) / .set_auto_pause_fullscreen(b)
        .on_windows(hwnds) / .is_playing() / .is_active() / .slots() / .lingering_pids()
        .state / .current_path / .media / .message / .audio
    v1.2.0 屏保接口（saver.Saver 的 worker 协议）：
        .saver_enter(old_fps) / .saver_window(hwnd) / .saver_exit()
        .set_saver_fps(fps) / .current_fps() / .saver_poke() / .saver_material()

节流用 perf_counter 的绝对时间基准 + 补偿 sleep，不用「固定睡 1/fps」：后者会把
每帧处理耗时累加进去，跑久了必然掉帧。落后超过 2 帧就把基准重置到当前时刻，
宁肯丢帧也不堆积。暂停走 threading.Event 等待，不空转。

v1.1.0：
- 音频（audio.AudioPlayer）。对齐只用两样东西：播放线程的帧计数（÷管道帧率 =
  视频位置）和音频自己的起播时刻，偏差超过 250ms 才让音频重排。
- 全屏自动暂停（config.auto_pause_fullscreen）：独立 1 秒巡检线程；判定成立就只停
  贴图、不停解码器。

v1.2.0 屏保（单素材）：屏保 = 同一套解码/渲染链路换绘制目标，进出不重建管道。

v1.2.1 双槽位：
- 桌面槽 video_path、屏保槽 saver_path（可选）。
- **任意时刻只跑一条解码管道**。进屏保时如果屏保槽有独立素材，先按现有 _teardown
  收尾撤掉桌面解码器，再按屏保素材起一条新解码器画到屏保窗；屏保槽为空就沿用现有
  管道、只换画布。退出屏保再按桌面素材重启解码器，画回缓存的 WorkerW。
- 切素材都走 _switch_decoder：先 audio.stop()，再按新素材 adopt，音频规则不变
  （屏保中始终暂停）。切素材失败（文件被删/解不开）只回到"暂停待机"，不崩。
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Callable, Iterable, Optional

from . import config as cfg_mod
from .audio import AudioPlayer, lingering_pids as audio_lingering
from .decoder import FFmpegDecoder, lingering_pids
from .probe import MediaInfo, probe, probe_info

STATE_IDLE, STATE_PLAYING, STATE_PAUSED = "idle", "playing", "paused"
STATE_STOPPED, STATE_ERROR = "stopped", "error"
SLOT_EMPTY, SLOT_PLAYING, SLOT_PAUSED = "待机", "播放中", "已暂停"
STATS_INTERVAL = 60.0        # 每 60 秒写一行性能日志
LATE_FRAMES = 2              # 落后超过 2 帧 → 丢帧并重置基准
ACQUIRE_RETRY = 3.0          # 壁纸窗口没找到时的重试间隔
POLL_EMPTY = 0.004           # 队列空时的小睡，避免空转占满一个核
POLL_WAIT = 0.20             # 暂停时的等待片长
GUARD_INTERVAL = 0.12        # 自愈巡检间隔：桌面被系统重绘后最多这么久就补回画面
GUARD_INTERVAL_SAVER = 0.50  # 屏保期间的自愈间隔：屏保是常驻的，没必要 0.12s 一次
REPAINT_LOG_GAP = 15.0       # 自愈日志限流，免得每 0.12 秒刷一行
STALL_GAP = 0.30             # 超过这么久没画上新帧就算"断档"，断档期间持续保画面
FULLSCREEN_INTERVAL = 1.0    # 全屏巡检间隔：1 秒，别塞进 0.12 秒的自愈线程
FPS_HINT_GAP = 0.35          # 两帧间隔超过这个数（丢帧/卡顿）就不拿它估素材帧率
SAVER_POLL = 0.05            # 屏保期间播放线程一圈占位多久


def _display_name(path: str) -> str:
    """日志/信息行里用的短名字（只取文件名，别把整条路径刷进日志）。"""
    if not path:
        return "（空）"
    try:
        return path.replace("\\", "/").rsplit("/", 1)[-1]
    except (AttributeError, ValueError):
        return str(path)


class Player:
    def __init__(self, config: cfg_mod.Config, renderer, logger: Optional[logging.Logger],
                 on_state: Optional[Callable[[str], None]] = None) -> None:
        self.config = config
        self.renderer = renderer
        self.log = (logger or logging.getLogger("dr")).getChild("player")
        self.on_state = on_state or (lambda _s: None)
        self.current_path = ""        # 当前解码管道正在播的素材（= 当前槽的 path）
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
        # --- v1.1.0 ---
        self._fullscreen = False          # 当前是否因全屏应用而停画
        self._fs_thread: Optional[threading.Thread] = None   # 全屏巡检（1 秒间隔）
        self._audio_logged = False
        self._avg_interval = 0.0          # 平滑后的实际帧间隔（只在播放中算）
        self._forced_fps = 0              # 探测失败时按实测节奏推出来的素材帧率
        self._hwnds: list[int] = []       # 本程序自己的窗口（全屏判定要排除）
        # --- v1.2.0 屏保 ---
        self._saver_active = False        # 当前是否处于屏保态
        self._saver_window = 0            # 屏保窗口句柄（saver 线程建的）
        self._saver_fps = 0               # 屏保期间目标帧率
        self._wall_fps = self._fps        # 进屏保前壁纸的帧率，退出时恢复
        self._audio_was_paused = False    # 进屏保前音频是不是自己就暂停着
        self._poke = threading.Event()    # 叫醒播放线程立刻画一帧
        # --- v1.2.1 双槽 ---
        self._desktop_playing = False     # 桌面槽当前是否在播（桌面态下驱动播放线程）
        self._saver_playing = False       # 屏保槽/沿用素材当前是否在播（屏保态下驱动线程）
        self._slots_key = (config.video_path, config.saver_path)
        self._slots_note_signature = ()
        self._slots_note_at = 0.0

    # --- 对外控制 -----------------------------------------------------------
    def play(self, video_path: str = "") -> bool:
        """启用 / 应用桌面槽。

        v1.2.1：不传参数时按 config 里的两个槽决定要不要播——
        「应用」按钮没有桌面片但填了屏保片时，这里只负责把屏保槽标记为可播。
        """
        path = cfg_mod.normalize_path(video_path) if video_path else self.config.video_path
        if video_path and not path:
            return self._fail("视频文件不存在或已被移走")
        if not cfg_mod.ffmpeg_available():
            return self._fail(f"未找到 {cfg_mod.ffmpeg_path()}，请放入 ffmpeg 静态版后重试")
        if not path:
            # 桌面槽空：清掉桌面侧的播放（若有），屏保触发条件交给 Saver 判定
            if self._decoder is not None and not self._saver_active:
                self._teardown()
                self.audio.stop()
                self.current_path = ""
                self.media = None
                self._desktop_playing = False
                self._set_state(STATE_IDLE)
                self.log.info("桌面槽为空，保持待机；屏保槽可播放")
            self.config.video_path = ""
            self._note_slots()
            return True

        info = probe(path)
        if not info.ok and info.error.startswith("文件不存在"):
            return self._fail(info.error)
        if not info.ok:
            self.log.warning("探测未成功（仍尝试播放）：%s", info.error)

        self._teardown()                      # 旧画面先干净退出（阻塞操作全在锁外）
        self._saver_reset_state()             # 换片时如果还在屏保态，先回到壁纸态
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
            self._desktop_playing = True
            self._thread = threading.Thread(target=self._loop, name="dr-player", daemon=True)
            self._thread.start()
            self._guard_stop.clear()
            self._guard = threading.Thread(target=self._guard_loop, name="dr-guard", daemon=True)
            self._guard.start()
        if self.config.auto_pause_fullscreen:
            self._ensure_fs_thread()
        self.config.video_path = path
        self._note_slots()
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
        self._saver_reset_state()
        with self._lock:
            self.current_path = ""
            self.media = None
            self._desktop_playing = False
            self._saver_playing = False
        self._set_state(STATE_STOPPED)
        self.log.info("已停止播放")

    def set_fps(self, fps: int) -> None:
        """运行中改帧率：立即作用于节流，不重开解码器对象。"""
        target = cfg_mod.clamp_fps(fps)
        self.config.fps = target
        self._wall_fps = target               # 记成"壁纸帧率"，退出屏保时恢复它
        if self._decoder is not None:
            self._decoder.set_fps(target)
        self.audio.set_fps(target)
        if self._saver_active:
            self._saver_fps = target          # 屏保中也立即生效（用户主动改的）
        else:
            self._fps = target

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

    def is_active(self) -> bool:
        """任意一个槽当前"可播"：Saver 用它决定能否进屏保。

        - 屏保态：有解码器且在播素材就算（不要求已画出第一帧，避免刚切完素材自相矛盾）；
        - 桌面态：桌面槽在播 → 可播；
        - 桌面待机（光屏保）：桌面槽为空、屏保槽已配独立素材 → 也可播。
          缺这条就是 v1.2.2 修的 bug：光屏保时 `_desktop_playing=False`、`state=IDLE`，
          以前一律返回 False，巡检把它拦在门外，屏保永远弹不出来。
        两槽都空仍返回 False（Saver 开头也有同样的判断，两边一致）。
        只做只读判定：这里不起管道、不改状态。
        """
        if self._saver_active:
            return self._decoder is not None and self.saver_material() != ""
        if self._desktop_playing and self.state == STATE_PLAYING:
            return True
        # 光屏保待机：桌面槽为空、屏保槽已配独立素材，同样允许空闲触发屏保
        return bool(self.config.saver_path)

    def slots(self) -> tuple[str, str]:
        """(桌面槽状态, 屏保槽状态)：待机 / 播放中 / 已暂停。给界面状态行用。"""
        if self._saver_active:
            # 屏保中：桌面侧按"暂停"算，屏保侧按当前解码管道在不在播算
            desk = SLOT_PAUSED if self.config.video_path else SLOT_EMPTY
            shr = SLOT_PLAYING if self._saver_playing else SLOT_PAUSED
            if not self.config.saver_material():
                shr = SLOT_EMPTY
            return desk, shr
        if self.config.video_path:
            if self._desktop_playing and self.state == STATE_PLAYING:
                # 屏保槽未在屏保态：无论是否已选好独立片，都算待命（待机）；
                # 有没有独立片由界面屏保信息行区分，这里不显示"已暂停"。
                return SLOT_PLAYING, SLOT_EMPTY
            return SLOT_PAUSED, SLOT_EMPTY
        # 桌面不铺：只填了屏保片时，桌面空、屏保等待触发（同样待机）
        return SLOT_EMPTY, SLOT_EMPTY

    def _note_slots(self) -> None:
        """槽位素材变化时记一笔：素材被删/换掉后，下次进屏保重新判定，不再沿用旧结论。

        v1.2.1：切素材（_switch_decoder）会顺带调到这里，而此时 config 还没写入新的
        槽值——同一秒里重复调只打一次日志，避免进/出屏保刷两行重复的"槽位素材"。
        """
        key = (self.config.video_path, self.config.saver_path)
        now = time.monotonic()
        signature = (key, self.current_path)
        if key != self._slots_key or (
                signature != self._slots_note_signature and now - self._slots_note_at > 1.0):
            self.log.info("槽位素材：桌面=%s 屏保=%s 当前管道=%s", _display_name(key[0]),
                          _display_name(key[1]) if key[1] else "沿用桌面",
                          _display_name(self.current_path))
            self._slots_key = key
            self._slots_note_signature = signature
            self._slots_note_at = now

    # --- v1.2.0：屏保（saver.Saver 的 worker 协议）---------------------------
    def current_fps(self) -> int:
        """当前实际在用的目标帧率（屏保中返回屏保帧率）。"""
        return int(self._saver_fps if self._saver_active else self._fps)

    def saver_material(self) -> str:
        """屏保要用的素材：屏保槽有独立片就用它，否则沿用桌面片（可能为空）。"""
        return self.config.saver_material()

    def saver_enter(self, old_fps: int) -> None:
        """进入屏保：记下壁纸帧率、暂停音频、切到屏保开始帧率。

        素材选择（v1.2.1）：
        - 屏保槽有独立素材且与桌面不是同一个文件 → 这里先把桌面解码器按现有
          _teardown 收尾撤掉、按屏保素材重新起一条（任何时刻仍只有一条管道）；
        - 否则沿用现有管道，只换画布。真正的画布切换在 saver_window(hwnd) 里做。
        """
        if self._saver_active:
            return
        material = self.saver_material()
        if not material:
            self.log.warning("屏保素材为空，进屏保后保持黑屏待命")
        self._wall_fps = cfg_mod.clamp_fps(old_fps or self._fps)
        self._audio_was_paused = bool(self.audio.paused)
        start = cfg_mod.clamp_saver_fps(self.config.saver_start_fps)
        self._saver_fps = start
        self._saver_active = True
        self._fps = start
        need_switch = bool(material) and not cfg_mod.same_path(material, self.current_path)
        self._saver_playing = False
        self._note_slots()
        if need_switch:
            if not self._switch_decoder(material, start, from_saver=True):
                # 切素材失败：不硬闯，退回壁纸态；Saver 会按"没进成"处理
                self._saver_active = False
                self._saver_fps = 0
                self._fps = self._wall_fps
                raise RuntimeError(f"屏保素材无法解码：{_display_name(material)}")
            self.log.info("屏保切换到独立素材 %s", _display_name(material))
        else:
            if self._decoder is not None:
                self._decoder.set_fps(start)
            self._saver_playing = bool(material)
            if material:
                self.log.info("屏保沿用桌面素材 %s", _display_name(material))
        try:
            self.audio.pause()                # 屏保出声会吵醒用户，暂停音频
        except Exception:                     # noqa: BLE001
            self.log.debug("屏保暂停音频失败", exc_info=True)
        if not self._audio_was_paused:
            self.log.info("屏保期间音频已暂停")
        self._poke.set()

    def saver_window(self, hwnd: int) -> None:
        """屏保全屏窗口已建好：把绘制目标切过去，并叫醒播放线程立刻画第一帧。"""
        self._saver_window = int(hwnd or 0)
        if not self._saver_active or not hwnd:
            return
        try:
            self.renderer.set_target(int(hwnd))
        except Exception:                     # noqa: BLE001
            self.log.exception("切换屏保渲染目标失败")
        self._last_draw_at = time.perf_counter()
        self._poke.set()
        self.log.info("屏保帧率 %d fps（%ds 后降到 %d fps）", self._saver_fps,
                      int(self.config.saver_downshift_sec),
                      cfg_mod.clamp_saver_fps(self.config.saver_floor_fps))

    def set_saver_fps(self, fps: int) -> None:
        """屏保降频到地板：只调解码目标帧率，不重开管道（低于供给速率时即时生效）。"""
        if not self._saver_active:
            return
        target = cfg_mod.clamp_saver_fps(fps)
        self._saver_fps = target
        self._fps = target
        if self._decoder is not None:
            self._decoder.set_fps(target)
        self.log.info("屏保目标帧率 %d fps", target)

    def saver_poke(self) -> None:
        """叫醒播放线程跑一圈（切目标后立刻出画面用）。"""
        self._poke.set()

    def saver_exit(self) -> None:
        """退出屏保：绘制目标切回 WorkerW 缓存句柄，恢复壁纸帧率/音频/巡检间隔。

        v1.2.1：如果屏保播的是独立素材（当前管道 ≠ 桌面槽），先把屏保解码器收掉，
        再按桌面槽素材起一条新解码器画回 WorkerW；桌面槽为空就回到待机（不黑屏卡死，
        Saver 已经把全屏窗口关掉了）。
        """
        if not self._saver_active:
            return
        wanted = self.config.video_path
        switching = self._decoder is not None and not cfg_mod.same_path(self.current_path, wanted)
        self._saver_active = False
        self._saver_window = 0
        self._saver_fps = 0
        self._saver_playing = False
        self._fps = cfg_mod.clamp_fps(self._wall_fps or self.config.fps)
        try:
            self.renderer.set_target(0)        # 先切回桌面画布（复用缓存 WorkerW）
        except Exception:                      # noqa: BLE001
            self.log.exception("恢复壁纸渲染目标失败")
        if switching:
            if wanted:
                if self._switch_decoder(wanted, self._fps, from_saver=False):
                    self.log.info("退出屏保，切回桌面素材 %s", _display_name(wanted))
                else:
                    self._stop_decoder_only()
                    self.current_path = ""
                    self.media = None
                    self.message = "桌面素材无法解码"
                    self.log.warning("桌面素材无法解码：%s（保持待机）", _display_name(wanted))
            else:
                self._stop_decoder_only()
                self.current_path = ""
                self.media = None
                self.log.info("退出屏保：桌面槽为空，回到待机")
        else:
            if self._decoder is not None:
                self._decoder.set_fps(self._fps)
        try:
            if not self._audio_was_paused and self.state == STATE_PLAYING \
                    and not self._fullscreen and self.current_path:
                self.audio.resume()
        except Exception:                      # noqa: BLE001
            self.log.debug("屏保退出恢复音频失败", exc_info=True)
        self._last_draw_at = time.perf_counter()
        self._poke.set()
        self.log.debug("恢复壁纸帧率 %d fps", self._fps)

    def _saver_reset_state(self) -> None:
        """停止/换片时的兜底：把屏保相关的内部状态清干净，避免下次误判。"""
        self._saver_active = False
        self._saver_window = 0
        self._saver_fps = 0
        self._audio_was_paused = False
        self._wall_fps = cfg_mod.clamp_fps(self.config.fps)
        self._saver_playing = False

    def lingering_pids(self) -> list[int]:
        """退出流程用：确认没有 ffmpeg 残留（视频解码 + 音频两条管道）。"""
        return lingering_pids() + audio_lingering()

    # --- v1.2.1：单管道切换 -------------------------------------------------
    def _switch_decoder(self, path: str, fps: int, from_saver: bool) -> bool:
        """把唯一的解码管道换成 path 对应的素材。返回是否成功。

        顺序固定：停音频 → 按现有 _teardown 收掉旧解码（含播放线程）→ 探测 →
        起新解码器 → 起播放线程/自愈线程。任何一步失败都保证不留下孤儿管道。
        """
        path = cfg_mod.normalize_path(path)
        if not path:
            self.log.warning("切换素材失败：文件不存在或已被移走")
            return False
        info = probe(path)
        if not info.ok and info.error.startswith("文件不存在"):
            self.log.warning("切换素材失败：%s", info.error)
            return False
        if not info.ok:
            self.log.warning("切换素材探测未成功（仍尝试播放）：%s", info.error)
        fps = cfg_mod.clamp_saver_fps(fps) if from_saver else cfg_mod.clamp_fps(fps)
        size = self._target_size()
        rate = fps if self.config.loop else 0
        try:
            self.audio.stop()                  # 旧素材的声音先停干净
        except Exception:                      # noqa: BLE001
            self.log.debug("切换素材停音频失败", exc_info=True)
        self._teardown()
        decoder = FFmpegDecoder(path, size[0], size[1], fps, loop=self.config.loop,
                                ffmpeg_exe=str(cfg_mod.ffmpeg_path()), rate=rate)
        decoder.start()
        if decoder.error:
            self.log.warning("切换素材解码失败：%s", decoder.error)
            decoder.stop()
            return False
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
            self._audio_logged = True          # 屏保中不起音频；桌面切回来的由调用方决定
            self._avg_interval = 0.0
            self._forced_fps = 0
            self._stop.clear()
            self._resume.set()
            self._decoder = decoder
            self._desktop_playing = not from_saver
            self._saver_playing = bool(from_saver)
            self._thread = threading.Thread(target=self._loop, name="dr-player", daemon=True)
            self._thread.start()
            self._guard_stop.clear()
            self._guard = threading.Thread(target=self._guard_loop, name="dr-guard", daemon=True)
            self._guard.start()
        if from_saver:
            self.audio.pause()
        else:
            # 回到桌面素材：按常规规则恢复音频（静音时不启动管道）
            self._audio_logged = False
            if self._state_playing():
                try:
                    self.audio.resume()
                except Exception:              # noqa: BLE001
                    pass
        self.log.info("解码管道切换到 %s（%dx%d @%dfps）", _display_name(path),
                      size[0], size[1], fps)
        self._note_slots()
        return True

    def _stop_decoder_only(self) -> None:
        """只收解码器与播放线程（退出屏保且桌面槽为空时用），不碰桌面画布。"""
        self.audio.stop()
        self._teardown()
        self._desktop_playing = False
        self._saver_playing = False

    def _state_playing(self) -> bool:
        return self.state == STATE_PLAYING

    # --- 播放线程 -----------------------------------------------------------
    def _loop(self) -> None:
        next_at = time.perf_counter()
        last_acquire = 0.0
        last_frame_at = 0.0
        warned = False
        while not self._stop.is_set():
            if self._saver_active:
                # 屏保态：屏保窗口由独立线程泵消息，这里只管"有新帧就画到它上面"。
                if self._pump_saver_frame() is None:
                    self._poke.wait(SAVER_POLL)
                    self._poke.clear()
                continue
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

    def _pump_saver_frame(self):
        """屏保态的一圈：有帧就画到屏保窗口并留着给自愈用，没有就返回 None。"""
        decoder = self._decoder
        if decoder is None or not self._saver_window:
            return None
        frame = decoder.get_frame()
        if frame is None:
            return None
        self._held = frame
        try:
            if self.renderer.draw(frame, (decoder.width, decoder.height)):
                self._drawn += 1
                self._last_draw_at = time.perf_counter()
                self._saver_playing = True
            else:
                self._lost += 1
        finally:
            decoder.release_frames(keep_last=True)
        return frame

    def _guard_loop(self) -> None:
        """自愈：桌面被资源管理器重绘成原壁纸时，把手上这一帧原样补回去。

        WorkerW 上的像素不是"永久贴纸"：切主题、刷新桌面、壁纸幻灯片换图、
        explorer 重建 WorkerW，都会让它退回原壁纸。没有巡检时只能等下一帧，
        而真正卡住（解码重启、系统抢占 CPU、超大素材解不动）时可能一两秒都没有
        下一帧，用户看到的就是"视频变回默认壁纸，过会儿又变回来"。

        两种情况都管：
          1) 像素被人改过（GetPixel 采样点与上一帧不符）→ 立刻重画；
          2) 正在播放却超过 STALL_GAP 没有新帧（解码跟不上）→ 每轮都重画一次。
        暂停时不重画（画面本来就该停住），但像素被改照样补回。
        全屏自动暂停时不贴图（看不见），但像素真被改了要把桌面"认账"成我们的画面。
        v1.2.0：屏保期间自愈间隔拉长到 0.5s，且不做像素比对。
        """
        stall_logged = 0.0
        while True:
            interval = GUARD_INTERVAL_SAVER if self._saver_active else GUARD_INTERVAL
            if self._guard_stop.wait(interval):
                return
            if self._saver_active:
                continue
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
        """全屏巡检：每秒一次。判定成立就停贴图，不成立就恢复。"""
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

        管道用 -r N 时一帧恒等于 1/N 秒媒体时间，与素材原始帧率无关；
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
        if self._audio_logged or not self.current_path or self._saver_active:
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
        锁——两边互等，只能走满超时，于是每次「停止」和退出都白卡好几秒。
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
