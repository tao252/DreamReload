# v1.2.1
"""saver —— 空闲触发屏保的状态机（不做系统 .scr 注册，只是本程序内置的全屏播放）。

对外接口：
    Saver(config, logger=None, on_change=None)
        .worker = player             # 外部把渲染/音频/窗口接进去（协议见下）
        .configure_from_config()     # 装配 config.saver_*；启用就起巡检，不启用就收
        .start() / .stop()           # 起停 1 秒空闲巡检线程
        .request_exit(why)           # 请屏保窗口退出（幂等）
        .begin(why)                  # 立刻退出屏保并同步收尾（换片/停止/托盘用）
        .notify_stopped()            # 视频被停止/换片时调用
        .state                       # SAVER_OFF / SAVER_ACTIVE
    worker 协议（player 实现）：
        .saver_enter(old_fps)        # 记下壁纸帧率、暂停音频、必要时切到屏保素材
        .saver_window(hwnd)          # 全屏窗口建好：切渲染目标 + 记窗口句柄
        .saver_exit()                # 关窗后恢复渲染目标/帧率/音频，必要时切回桌面素材
        .set_saver_fps(fps)          # 降频到地板
        .current_fps() -> int
        .is_active() -> bool
        .saver_poke()                # 叫醒播放线程立刻画一帧

线程：
    "dr-saver-idle"  常驻（启用屏保时），每秒一次 GetLastInputInfo，状态机在这里跑；
                     降频判定也复用这个每秒节拍，不另起线程。
    "dr-saver"       只在屏保期间：建无边框置顶全屏窗口、泵消息、看光标。

"有人动了鼠标/键盘"怎么判（任一成立就退出屏保）：
    1. 屏保窗口收到键盘消息 —— 窗口不抢前台，键盘多半收不到，主要靠下面两条兜底；
    2. GetCursorPos 前后变化 —— 置顶非激活窗会补发光标静止的合成 WM_MOUSEMOVE，
       所以鼠标消息不直接采信，只认光标坐标真的变了（B2）；
    3. 系统空闲时间归零（idle < 0.5s）—— 由 idle 线程兜底，锁屏/切窗口后回来也有效。
    进屏保后有 1 秒宽限期，并把建窗期间排队的合成消息先排空（B2）。

只动自己可控的东西：解码帧率、自愈间隔、渲染刷新、音频暂停。后台程序、系统服务、
系统设置一律不碰。
"""

from __future__ import annotations

import ctypes
import logging
import threading
import time
from typing import Callable, Optional

from . import config as cfg_mod
from . import win32

SAVER_OFF, SAVER_ACTIVE = "off", "active"
IDLE_INTERVAL = 1.0          # 空闲巡检间隔（秒）
PUMP_MS = 50                 # 屏保消息泵一次醒多久（毫秒）
IDLE_INPUT_SEC = 0.5         # 系统空闲时间小于它就当"刚有人操作过"
WINDOW_READY_TIMEOUT = 1.5   # 等屏保全屏窗口建好的上限（秒）
SAVER_THREAD_TIMEOUT = 3.0   # 退出时等 "dr-saver" 线程收尾的上限（秒）
SAVER_GRACE_SEC = 1.0        # 进屏保后的输入宽限期：窗口弹出时系统补发的合成消息不计入
_DRAIN_ROUNDS = 4            # 建窗后排空排队消息的最大轮次


def _system_saver_timeout() -> Optional[tuple[bool, int]]:
    """读系统屏幕保护设置：返回 (是否启用, 等待秒数)；读不到返回 None。

    SPI_GETSCREENSAVEACTIVE = 16，SPI_GETSCREENSAVETIMEOUT = 15 —— 只读，不改。
    """
    active = win32.wintypes.BOOL(0)
    timeout = win32.wintypes.UINT(0)
    try:
        ok1 = win32.user32.SystemParametersInfoW(16, 0, ctypes.byref(active), 0)
        ok2 = win32.user32.SystemParametersInfoW(15, 0, ctypes.byref(timeout), 0)
    except (OSError, ValueError, AttributeError):
        return None
    if not (ok1 or ok2):
        return None
    return bool(active.value), int(timeout.value)


class Saver:
    def __init__(self, config: cfg_mod.Config,
                 logger: Optional[logging.Logger] = None,
                 on_change: Optional[Callable[[str], None]] = None) -> None:
        self.config = config
        self.log = (logger or logging.getLogger("dr")).getChild("saver")
        self.on_change = on_change or (lambda _state: None)
        self.worker = None                  # 由 player 注入
        self.state = SAVER_OFF
        self.entered_at = 0.0
        self.downshifted = False
        self.last_idle = 0.0
        self._idle_need = float(cfg_mod.IDLE_DEFAULT)
        self._halt = threading.Event()
        self._halt.set()
        self._thread: Optional[threading.Thread] = None
        self._window: Optional[_SaverWindow] = None
        self._lock = threading.RLock()

    # --- 配置 ---------------------------------------------------------------
    def configure_from_config(self) -> None:
        """把 config.saver_* 装进来；启用就起巡检线程，不启用就收。可重复调用。"""
        with self._lock:
            enabled = bool(self.config.saver_enabled)
            self._idle_need = float(cfg_mod.clamp_idle(self.config.saver_idle_seconds))
        if not enabled:
            self.request_exit("已关闭屏保")
            self._halt.set()
            thread, self._thread = self._thread, None
            if thread and thread.is_alive() and thread is not threading.current_thread():
                thread.join(timeout=2.0)
            if self.state == SAVER_ACTIVE:
                self._leave("已关闭屏保")
            return
        if self.worker is not None:
            self._ensure_thread()

    @property
    def active(self) -> bool:
        return self.state == SAVER_ACTIVE

    @property
    def idle_need(self) -> int:
        return int(self._idle_need)

    def check_config(self) -> str:
        """启用屏保却比系统的屏幕保护先触发 / 更晚触发时，给出提示（不阻断）。"""
        if not self.config.saver_enabled:
            return ""
        try:
            info = _system_saver_timeout()
        except Exception:                           # noqa: BLE001
            return ""
        if info is None:
            return ""
        enable, timeout = info
        if not enable:
            return ""                               # 系统屏保关闭：我们的屏保可以正常触发
        if timeout > 0 and timeout <= self.config.saver_idle_seconds:
            self.log.warning("系统屏保在 %ds 就接管（本程序设置为 %ds），可能先看到系统屏保",
                             timeout, self.config.saver_idle_seconds)
            return (f"系统屏幕保护在 {timeout} 秒空闲时就启动了，会先于本程序的屏保接管桌面；"
                    f"想用本程序屏保，请把系统的屏幕保护设为「无」或调长。")
        return ""

    # --- 生命周期 -----------------------------------------------------------
    def start(self) -> None:
        """主程序开始运行后调一次；没有启用就什么都不做。"""
        if self.config.saver_enabled and self.worker is not None:
            self._ensure_thread()

    def stop(self) -> None:
        """退出流程：让屏保窗口先关，再收线程。幂等。"""
        self.request_exit("程序退出")
        with self._lock:
            window, self._window = self._window, None
        if window is not None:
            window.stop(join=True)                  # 先等窗口线程收尾，它会关窗、交还焦点
        self._halt.set()
        thread, self._thread = self._thread, None
        if thread and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=SAVER_THREAD_TIMEOUT)
        self._restore()
        self.state = SAVER_OFF
        self.entered_at = 0.0
        self.downshifted = False

    def notify_stopped(self) -> None:
        """换片/停止这类外部动作：屏保中就先退出来（真正收尾在 _leave/stop 里）。"""
        if self.state == SAVER_ACTIVE:
            self.request_exit("播放状态变化")

    def exit_now(self, why: str) -> None:
        """立刻退出屏保并同步收尾（GUI 点「停止」、托盘操作这类调用方用）。幂等。"""
        self.begin(why)

    def request_exit(self, why: str) -> None:
        with self._lock:
            window = self._window
        if window is not None:
            window.request_close(why)

    def _ensure_thread(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._halt.clear()
            self._thread = threading.Thread(target=self._idle_loop,
                                            name="dr-saver-idle", daemon=True)
            self._thread.start()
            self.log.debug("空闲巡检已启动（%.0fs 进屏保）", self._idle_need)

    # --- 空闲巡检（状态机）-------------------------------------------------
    def _idle_loop(self) -> None:
        while not self._halt.wait(IDLE_INTERVAL):
            try:
                self._tick()
            except Exception:                       # noqa: BLE001
                self.log.exception("屏保巡检异常")

    def _tick(self) -> None:
        if self.worker is None or not self.config.saver_enabled:
            return
        idle = win32.idle_seconds()
        self.last_idle = idle
        with self._lock:
            need = self._idle_need
            window = self._window
        if self.state == SAVER_OFF:
            if idle >= need and self._can_enter():
                self._enter(idle)
            return
        # --- 屏保中 ---
        if window is not None and window.finished:
            self._leave(window.exit_reason or "窗口已结束")
            return
        if self.config.saver_exit_on_input and idle < IDLE_INPUT_SEC:
            self.request_exit("检测到输入")
            return
        downshift_after = max(1, int(self.config.saver_downshift_sec))
        if not self.downshifted and time.monotonic() - self.entered_at >= downshift_after:
            self.downshifted = True
            floor = cfg_mod.clamp_saver_fps(self.config.saver_floor_fps)
            try:
                self.worker.set_saver_fps(floor)
            except Exception:                       # noqa: BLE001
                self.log.exception("屏保降频失败")
            self.log.info("屏保降频到地板 %d fps", floor)

    def _can_enter(self) -> bool:
        # v1.2.1：两槽都空 → 不进屏保（没有素材可放）
        if not self.config.video_path and not self.config.saver_path:
            self.log.debug("不进屏保：桌面槽与屏保槽都为空")
            return False
        try:
            # v1.2.2：光屏保（桌面槽空、只配了屏保片、桌面在待机）也算可播——
            # 这条由 Player.is_active() 兜底分支回答，这里不再单独特判，免得两处规则漂移。
            if not self.worker.is_active():
                self.log.debug("不进屏保：没有可播素材（桌面待机且屏保槽为空）")
                return False
        except Exception as exc:                    # noqa: BLE001
            self.log.debug("不进屏保：is_active 异常 %s", exc)
            return False
        try:
            if win32.system_saver_running():
                self.log.debug("系统屏保正在运行，暂不进我们的屏保")
                return False
        except Exception:                           # noqa: BLE001
            pass
        return True

    def _enter(self, idle: float) -> None:
        try:
            old_fps = int(self.worker.current_fps())
            self.worker.saver_enter(old_fps)
        except Exception:                           # noqa: BLE001
            # v1.2.1：切屏保素材失败（文件被删/解不开）时 worker 已经回滚到壁纸态，
            # 这里只记日志、不再调 _restore()，避免对"本来就在壁纸态"的播放器再动一次。
            self.log.exception("进入屏保失败（保持壁纸态）")
            return
        window = _SaverWindow(self)
        with self._lock:
            self._window = window
        self.state = SAVER_ACTIVE
        self.entered_at = time.monotonic()
        self.downshifted = False
        window.start()
        if not window.wait_ready(WINDOW_READY_TIMEOUT) or not window.hwnd:
            self.log.warning("屏保全屏窗口没建起来，保持壁纸态")
            self._leave("窗口创建失败")
            return
        self.log.info("进入屏保（空闲 %ds）", int(idle))
        self._on_state()

    def _leave(self, why: str) -> None:
        with self._lock:
            window, self._window = self._window, None
        if window is not None:
            window.stop(join=True)
        self._restore()
        self.state = SAVER_OFF
        self.entered_at = 0.0
        self.downshifted = False
        self.log.info("退出屏保，恢复壁纸（%s）", why)
        self._on_state()

    def begin(self, why: str) -> None:
        """外部动作（换片/停止/托盘）要求退出屏保：立刻收尾，不等下一跳巡检。
        幂等；不在屏保态时什么都不做。"""
        if self.state == SAVER_ACTIVE:
            self._leave(why)

    def _restore(self) -> None:
        try:
            if self.worker is not None:
                self.worker.saver_exit()
        except Exception:                           # noqa: BLE001
            self.log.exception("恢复壁纸态失败")

    def _on_state(self) -> None:
        try:
            self.on_change(self.state)
        except Exception:                           # noqa: BLE001
            pass


class _SaverWindow:
    """屏保期间的全屏窗口 + 消息泵（跑在 "dr-saver" 线程里）。"""

    def __init__(self, owner: Saver) -> None:
        self.owner = owner
        self.log = owner.log.getChild("window")
        self.hwnd = 0
        self.finished = False
        self.exit_reason: Optional[str] = None
        self._close = threading.Event()
        self._ready = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name="dr-saver", daemon=True)
        self._thread.start()

    def wait_ready(self, timeout: float) -> bool:
        return bool(self._ready.wait(timeout=max(0.0, float(timeout))))

    def request_close(self, why: str) -> None:
        if self.exit_reason is None:
            self.exit_reason = why
        self._close.set()

    def stop(self, join: bool = True) -> None:
        self.request_close(self.exit_reason or "退出屏保")
        if self.hwnd:
            try:
                win32.saver_window_hide(self.hwnd)
            except Exception:                       # noqa: BLE001
                pass
        thread, self._thread = self._thread, None
        if thread is not None and thread.is_alive() \
                and thread is not threading.current_thread():
            try:
                thread.join(timeout=SAVER_THREAD_TIMEOUT if join else 0.001)
            except RuntimeError:                    # 线程还没真正启动：忽略
                pass

    # --- 线程体 -------------------------------------------------------------
    def _run(self) -> None:
        hwnd = 0
        try:
            hwnd = win32.saver_window_new()
            if not hwnd:
                self.exit_reason = "创建全屏窗口失败"
                self._ready.set()
                return
            self.hwnd = hwnd
            try:
                self.owner.worker.saver_window(hwnd)      # 切渲染目标 + 记窗口句柄
            except Exception:                             # noqa: BLE001
                self.log.exception("切到屏保渲染目标失败")
                self.exit_reason = "渲染目标切换失败"
                return
            try:
                self.owner.worker.saver_poke()            # 立刻画第一帧进来
            except Exception:                             # noqa: BLE001
                pass
            self._ready.set()
            # 全屏窗置顶弹出时，系统会给盖住光标的窗口补发一条合成 WM_MOUSEMOVE；
            # 先把创建期间排队的消息排空、再定准光标位置，避免一进屏保就被自己弹出的窗口
            # 触发退出。宽限期内的输入同样忽略，兜住残留的合成消息。
            for _ in range(_DRAIN_ROUNDS):
                drained = win32.pump_messages(hwnd, 0)
                if not drained:
                    break
            last_cursor = win32.cursor_pos()
            entered_at = time.monotonic()
            while not self._close.is_set():
                events = win32.pump_messages(hwnd, PUMP_MS)
                if "close" in events:
                    self.exit_reason = self.exit_reason or "窗口被关闭"
                    break
                in_grace = time.monotonic() - entered_at < SAVER_GRACE_SEC
                if self.owner.config.saver_exit_on_input and not in_grace:
                    if "key" in events:
                        self.exit_reason = self.exit_reason or "检测到键盘输入"
                        break
                    # mouse 消息不直接退出：置顶、非激活窗会因自身逐帧重绘 / 悬停跟踪
                    # 补发光标静止的 WM_MOUSEMOVE；鼠标是否真动过，以光标坐标变化为准。
                    cur = win32.cursor_pos()
                    if cur != last_cursor:
                        last_cursor = cur
                        self.exit_reason = self.exit_reason or "鼠标移动"
                        break
                if not win32.saver_window_alive(hwnd):
                    self.exit_reason = self.exit_reason or "窗口已不存在"
                    break
        except Exception:                           # noqa: BLE001 - 崩了也要回壁纸
            self.log.exception("屏保窗口线程异常")
            self.exit_reason = self.exit_reason or "内部异常"
        finally:
            if hwnd:
                try:
                    win32.saver_window_hide(hwnd)
                    win32.saver_window_destroy(hwnd)
                except Exception:                   # noqa: BLE001
                    pass
            self.hwnd = 0
            self.finished = True
            self._ready.set()
            self.log.info("屏保窗口已关闭（%s）", self.exit_reason or "正常退出")
