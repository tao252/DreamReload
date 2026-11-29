# v1.1.0
"""main —— DreamReload 入口。

启动顺序（固定，不能调换）：
    set_dpi_aware() → 单实例互斥量 → setup_logging() → Config.load()
    → renderer/player/gui/tray → 启动（start_minimized 为真就不弹窗）→ 自动续播

退出顺序见 App._finish()：停播放（含音频管道）→ 确认 ffmpeg 子进程 poll() 非 None
→ 存配置 → 释放渲染 → 关窗口 → 移除托盘 → 主线程退出。

v1.1.0：把主窗口句柄交给 player，全屏自动暂停判定时要排除自己。
"""

from __future__ import annotations

import logging
import sys
import threading
import traceback
from typing import Callable

from app import (APP_NAME, README_HINT, __version__)
from app import config as cfg_mod
from app import win32
from app.gui import MainWindow
from app.logger import setup_logging
from app.player import Player
from app.renderer import WallpaperRenderer
from app.tray import Tray

MUTEX_GLOBAL = r"Global\DreamReload"
MUTEX_LOCAL = r"Local\DreamReload"

_log = logging.getLogger("root")        # main() 里会被 setup_logging() 换成带文件的版本
_mutex_handle = 0


def _safe(what: str, fn: Callable[[], None]) -> None:
    """退出流程里每一步都不许把进程卡住：失败只写日志。"""
    try:
        fn()
    except Exception:                    # noqa: BLE001
        _log.exception(what)


def _excepthook(exc_type, exc, tb) -> None:
    """兜底：非启动阶段的异常只写日志，不弹 traceback 窗口。"""
    text = "".join(traceback.format_exception(exc_type, exc, tb)).strip()
    if _log:
        _log.error("未捕获异常：%s", text)
    else:
        sys.__excepthook__(exc_type, exc, tb)


def acquire_single_instance() -> bool:
    """拿命名互斥量。Global\\ 需要跨会话权限，失败就退回 Local\\，至少保证同一
    用户只跑一份。返回 False = 已有实例在跑。"""
    global _mutex_handle
    for name in (MUTEX_GLOBAL, MUTEX_LOCAL):
        handle, already = win32.acquire_mutex(name)
        if handle is None:
            continue
        _mutex_handle = handle
        if already:
            _log.info("已有实例在运行（%s），本进程退出", name)
            return False
        _log.info("单实例锁已持有：%s", name)
        return True
    _log.warning("互斥量创建失败，跳过单实例检查")
    return True


def release_lock() -> None:
    global _mutex_handle
    if _mutex_handle:
        _safe("释放互斥量失败", lambda: win32.release_mutex(_mutex_handle))
        _mutex_handle = 0


class App:
    def __init__(self) -> None:
        self.config = cfg_mod.Config.load(cfg_mod.CONFIG_PATH)
        self.renderer = WallpaperRenderer()
        self.player = Player(self.config, self.renderer, _log, self._on_state)
        self.gui = MainWindow(self.player, self.config, _log, self.on_quit)
        self.gui.notifier = self.tray_notify
        self.tray = Tray(self.player, self.gui, self.config, self.on_quit)
        self.gui.tray_available = self.tray.available    # 没托盘时关窗口改为最小化
        self.player.on_windows(self.gui.window_handles())  # 全屏判定时排除自己的窗口
        self._cleanup = threading.Event()
        self._quitting = False
        self._ffmpeg_ok = cfg_mod.ffmpeg_available()

    def run(self) -> int:
        self.tray.start()
        if not self.tray.available:
            self.gui.warn("提示：未安装 pystray/Pillow，托盘不可用，关闭窗口会最小化到任务栏")
        if not self._ffmpeg_ok:
            msg = f"未找到 {cfg_mod.ffmpeg_path()}，请放入 ffmpeg 静态版后重试"
            _log.error(msg)
            self.gui.warn("⚠ " + msg)
            self.tray_notify("DreamReload 缺少 ffmpeg", msg)
        if not cfg_mod.ffprobe_path().is_file():
            self.gui.warn(f"提示：{README_HINT}")
        # 没有可续播的壁纸时即使配了最小化也要把窗口弹出来，否则用户找不到入口；
        # 托盘不可用时同理，藏起来就再也点不回来
        if (not self.config.start_minimized or not self.config.video_path
                or not self.tray.available):
            self.gui.show()
        if self.config.video_path:
            if not self._ffmpeg_ok:
                self.gui.set_status("缺少 ffmpeg.exe，无法续播")
            elif self.player.play(self.config.video_path):
                _log.info("已自动续播上次壁纸：%s", self.config.video_path)
                self.gui.set_status("续播上次壁纸中")
            else:
                _log.warning("续播失败：%s", self.player.message)
                self.gui.set_status(f"续播失败：{self.player.message}")
        _log.info("%s v%s 已就绪：音频=%s 音量=%d 全屏自动暂停=%s", APP_NAME, __version__,
                  "静音" if self.config.mute else "开启", self.config.volume,
                  self.config.auto_pause_fullscreen)
        self.gui.run()
        # 主线程等清理线程把子进程和托盘处理完，别提前把守护线程带走
        self._cleanup.wait(timeout=8.0)
        return 0

    def _on_state(self, state: str) -> None:
        """Player 的状态回调（可能来自播放线程，gui 内部已切回主线程）。"""
        self.tray.refresh()
        if state.startswith("error"):
            self.gui.set_status(state.split(": ", 1)[-1])
        elif state in ("playing", "paused", "stopped", "idle"):
            self.gui.set_status({"playing": "播放中", "paused": "已暂停",
                                 "stopped": "已停止", "idle": "就绪"}[state])

    def tray_notify(self, title: str, msg: str) -> None:
        self.tray.notify(title, msg)

    def on_quit(self) -> None:
        """托盘「退出」触发，可在任意线程调用。"""
        if self._quitting:
            return
        self._quitting = True
        _log.info("收到退出请求")
        threading.Thread(target=self._finish, name="dr-quit", daemon=True).start()

    def _finish(self) -> None:
        _safe("停止播放失败", self.player.stop)      # 里面已含音频 stop（杀管道、关 waveOut）
        left = self.player.lingering_pids()
        if left:
            _log.warning("仍有 ffmpeg 子进程未退出：%s", left)
        else:
            _log.info("ffmpeg 子进程已全部退出")
        self.config.video_path = self.player.current_path or self.config.video_path
        _safe("保存配置失败", lambda: self.config.save(cfg_mod.CONFIG_PATH))
        _safe("释放渲染资源失败", self.renderer.release)
        _safe("关闭窗口失败", self.gui.shutdown)
        _safe("移除托盘图标失败", self.tray.stop)
        _log.info("=== DreamReload 已退出 ===")
        release_lock()
        self._cleanup.set()


def main() -> int:
    global _log
    win32.set_dpi_aware()
    _log = setup_logging(cfg_mod.LOG_DIR)
    sys.excepthook = _excepthook
    _log.info("=== DreamReload v%s 启动 === python=%s frozen=%s root=%s", __version__,
              sys.version.split()[0], getattr(sys, "frozen", False), cfg_mod.ROOT_DIR)
    if not acquire_single_instance():
        return 0
    try:
        return App().run()
    except Exception:                    # noqa: BLE001 - 启动阶段致命错误
        _log.error("启动失败：%s", "".join(traceback.format_exception(*sys.exc_info())))
        return 1
    finally:
        release_lock()




if __name__ == "__main__":
    raise SystemExit(main())