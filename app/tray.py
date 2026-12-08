# v1.2.0
"""tray —— 系统托盘（pystray + Pillow，独立守护线程）。

对外接口：
    Tray(player, gui, config, on_quit).start() / .notify(title, msg)
                                          .refresh() / .stop()

图标是 Pillow 现场画的 64×64（深色圆角底 + 屏幕边框 + 播放三角 / 暂停双竖条），
不引入 .ico 资源文件。菜单固定五项：暂停/继续、更换壁纸…、显示窗口、关于、退出。
pystray 或 Pillow 没装时整个类降级成空壳：只写日志、不影响主程序启动。

v1.1.0：菜单里「暂停/继续」不动，暂停时音频也会一起停（player.pause 已处理）。
"""

from __future__ import annotations

import logging
import threading
from typing import Callable, Optional

ICON_SIZE = 64
BG = (24, 26, 32, 255)
ACCENT = (86, 190, 255, 255)
MUTED = (150, 156, 168, 255)

try:                                     # 可选依赖：缺了不影响核心播放链路
    from PIL import Image, ImageDraw
    from pystray import Icon, Menu, MenuItem
    TRAY_AVAILABLE = True
    TRAY_IMPORT_ERROR = ""
except ImportError as exc:               # pragma: no cover - 取决于用户环境
    Image = ImageDraw = Icon = Menu = MenuItem = None
    TRAY_AVAILABLE = False
    TRAY_IMPORT_ERROR = str(exc)


def make_icon(playing: bool):
    """绘制托盘图标：playing=True 是播放三角，False 是暂停双竖条。"""
    if not TRAY_AVAILABLE:
        return None
    img = Image.new("RGBA", (ICON_SIZE, ICON_SIZE), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle((2, 2, ICON_SIZE - 3, ICON_SIZE - 3), radius=14, fill=BG,
                        outline=ACCENT, width=3)
    if playing:
        d.polygon([(25, 19), (25, 45), (47, 32)], fill=ACCENT)
    else:
        d.rectangle((23, 21, 29, 43), fill=MUTED)
        d.rectangle((35, 21, 41, 43), fill=MUTED)
    return img


class Tray:
    def __init__(self, player, gui, config: object, on_quit: Callable[[], None]) -> None:
        self.player = player
        self.gui = gui
        self.config = config
        self.on_quit = on_quit
        self.log = logging.getLogger("dr.tray")
        self.available = TRAY_AVAILABLE
        self._icon = None
        self._thread: Optional[threading.Thread] = None
        self._ready = threading.Event()

    def start(self) -> None:
        """在独立守护线程里跑 pystray 消息循环；依赖缺失只记日志。"""
        if not self.available:
            self.log.warning("未安装 pystray/Pillow，托盘不可用（%s）", TRAY_IMPORT_ERROR)
            return
        self._icon = Icon(name="DreamReload", icon=make_icon(True),
                          title="DreamReload 动态壁纸", menu=self._menu())
        self._thread = threading.Thread(target=self._run, name="dr-tray", daemon=True)
        self._thread.start()
        if not self._ready.wait(timeout=5.0):
            self.log.warning("托盘图标未在 5 秒内就绪，可能被系统隐藏了")

    def _run(self) -> None:
        try:
            # 传了自定义 setup 后，pystray 不会自动把图标置可见，必须在这里
            # 显式 visible=True；否则线程正常、无报错，但托盘图标不上栏。
            def _setup(icon):
                self._ready.set()
                icon.visible = True
            self._icon.run(setup=_setup)
        except Exception:                # noqa: BLE001 - 托盘线程崩了不能带崩主程序
            self.log.exception("托盘线程异常退出")

    def stop(self) -> None:
        """移除托盘图标。"""
        icon, self._icon = self._icon, None
        if icon is not None:
            try:
                icon.stop()
            except Exception:            # noqa: BLE001
                self.log.exception("移除托盘图标失败")

    def notify(self, title: str, msg: str) -> None:
        """气泡提示。部分 Win11 上 pystray 会失败，失败只写日志。"""
        self.log.info("通知：%s | %s", title, msg)
        if self._icon is None:
            return
        try:
            self._icon.notify(msg, title)
        except Exception:                # noqa: BLE001
            self.log.warning("气泡通知发送失败：%s", title)

    def refresh(self) -> None:
        """播放状态变化后更新图标与「暂停/继续」文字。"""
        if self._icon is None:
            return
        try:
            self._icon.icon = make_icon(self.player.state == "playing")
            self._icon.update_menu()
        except Exception:                # noqa: BLE001
            self.log.debug("托盘刷新失败", exc_info=True)

    def _menu(self):
        if not TRAY_AVAILABLE:
            return None
        return Menu(
            MenuItem(lambda _i: "继续" if self.player.state == "paused" else "暂停",
                     self._toggle, default=True),
            MenuItem("更换壁纸…", lambda _i=None: self.gui and self.gui.pick_file()),
            MenuItem("显示窗口", lambda _i=None: self.gui and self.gui.show()),
            MenuItem("关于 DreamReload", lambda _i=None: self.gui and self.gui.about()),
            MenuItem("退出", lambda _i=None: self.on_quit()),
        )

    def _toggle(self, _icon=None) -> None:
        saver = getattr(self.gui, "saver", None)          # v1.2.0：屏保中先退屏保
        if saver is not None and getattr(saver, "active", False):
            try:
                saver.begin("托盘操作")
            except Exception:            # noqa: BLE001
                self.log.debug("退出屏保失败", exc_info=True)
        state = self.player.toggle()
        self.refresh()
        self.notify("DreamReload", "已暂停" if state == "paused" else "已继续播放")

