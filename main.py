# v1.2.1
"""main —— DreamReload 入口。

启动顺序（固定，不能调换）：
    set_dpi_aware() → 单实例互斥量 → setup_logging() → Config.load()
    → renderer/player/saver/gui/tray → 启动（start_minimized 为真就不弹窗）→ 自动续播

退出顺序见 App._finish()：停屏保 → 停播放（含音频管道）→ 确认 ffmpeg 子进程 poll()
非 None → 存配置 → 释放渲染 → 关窗口 → 移除托盘 → 主线程退出。

v1.1.0：把主窗口句柄交给 player，全屏自动暂停判定时要排除自己。
v1.2.0：空闲屏保（app\\saver.py）。Saver 与 Player 通过 worker 协议对接，程序全程常驻，
        进/出屏保不结束进程、不杀自己的 ffmpeg、也不碰后台第三方程序。
v1.2.1：双素材槽。只填了屏保槽时桌面保持待机、窗口也要弹出来（否则用户找不到入口）；
        屏保触发时的槽切换全部在 player 内部完成，这里不做特判。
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
from app.saver import SAVER_ACTIVE, Saver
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
        self.saver = Saver(self.config, _log, self._on_saver_state)
        self.saver.worker = self.player          # v1.2.0：Saver 通过 worker 协议指挥播放
        warning = self.saver.check_config()
        if warning:
            self.gui.warn("⚠ " + warning)
        self.saver.configure_from_config()
        self.gui.on_saver_toggle = self.saver.configure_from_config
        self.gui.saver = self.saver              # 托盘"暂停/继续"在屏保中先退屏保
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
        # 托盘不可用时同理，藏起来就再也点不回来。v1.2.1：桌面槽为空（哪怕只填了
        # 屏保槽）也算没有可续播壁纸，照样弹窗；屏保槽是否为空不影响这个判断。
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
        elif self.config.saver_path:
            _log.info("桌面槽为空，屏保槽已配置：%s（空闲后播放）", self.config.saver_path)
            self.gui.set_status("桌面槽为空，等空闲时播屏保素材")
        _log.info("%s v%s 已就绪：音频=%s 音量=%d 全屏自动暂停=%s 屏保=%s（素材 %s）",
                  APP_NAME, __version__, "静音" if self.config.mute else "开启",
                  self.config.volume, self.config.auto_pause_fullscreen,
                  f"启用（{self.config.saver_idle_seconds}s 空闲）"
                  if self.config.saver_enabled else "关闭",
                  "独立屏保片" if self.config.saver_path else "沿用桌面")
        self._safe_saver_start()
        self.gui.run()
        # 主线程等清理线程把子进程和托盘处理完，别提前把守护线程带走
        self._cleanup.wait(timeout=8.0)
        return 0

    def _safe_saver_start(self) -> None:
        """续播成功后再起屏保巡检：没有播放中的视频时 Saver 本来也不会进屏保。"""
        try:
            self.saver.start()
        except Exception:                    # noqa: BLE001
            _log.exception("启动屏保巡检失败")

    def _on_saver_state(self, state: str) -> None:
        """屏保状态变化（来自屏保巡检/窗口线程，gui 内部已切回主线程）。"""
        if state == SAVER_ACTIVE:
            self.gui.set_status("屏保中：动鼠标或按键盘即回到壁纸")
        elif self.player.state == "playing":
            self.gui.set_status("播放中")
        else:
            self.gui.set_status("就绪")

    def _on_state(self, state: str) -> None:
        """Player 的状态回调（可能来自播放线程，gui 内部已切回主线程）。"""
        self.tray.refresh()
        if state.startswith("error"):
            self.gui.set_status(state.split(": ", 1)[-1])
        elif state in ("playing", "paused", "stopped", "idle"):
            self.gui.set_status({"playing": "播放中", "paused": "已暂停",
                                 "stopped": "已停止", "idle": "桌面待机"}[state])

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
        _safe("停止屏保失败", self.saver.stop)        # 先关屏保全屏窗口，再停播放
        _safe("停止播放失败", self.player.stop)      # 里面已含音频 stop（杀管道、关 waveOut）
        left = self.player.lingering_pids()
        if left:
            _log.warning("仍有 ffmpeg 子进程未退出：%s", left)
        else:
            _log.info("ffmpeg 子进程已全部退出")
        # v1.2.1：存盘前只保留真实存在的素材，两槽同一规则。
        # 桌面槽只在"当前管道确实在播桌面片"时才回写，避免屏保态退出把桌面槽写成屏保片。
        if self.player.current_path and cfg_mod.same_path(self.config.video_path,
                                                          self.player.current_path):
            self.config.video_path = self.player.current_path
        self.config.video_path = cfg_mod.normalize_path(self.config.video_path)
        self.config.saver_path = cfg_mod.normalize_path(self.config.saver_path)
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
        # 已有实例常驻后台：二次双击启动时把旧主窗口唤到前台，而不是静默退出
        # 导致用户以为程序打不开。找不到旧窗口也不影响新进程退出。
        if win32.activate_existing_window(APP_NAME, "DreamReloadSaver"):
            _log.info("已有实例在运行，已唤起其主窗口")
        else:
            _log.info("已有实例在运行，但未定位到其主窗口")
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