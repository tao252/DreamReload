# v1.2.0
"""renderer —— 找到壁纸窗口（WorkerW），用 GDI StretchDIBits 把 BGRA 帧铺上去。

对外接口：
    WallpaperRenderer().acquire() / .draw(frame_bgra, (w, h)) -> bool
                             .release(restore=True) / .is_ready / .size / .hwnd
                             .was_repainted() / .repaint_if_repainted(frame, size) -> bool
                             .note_passive_repaint()
                             .set_target(hwnd)                  # v1.2.0 屏保画布
    TARGET_WALLPAPER / TARGET_SAVER            # 画到桌面壁纸层 / 画到屏保全屏窗口

画面直接画进资源管理器自己的壁纸窗口，不用 Layered 透明窗口、也不用 Tk 全屏盖桌面，
所以不额外占窗口、不挡鼠标、不碰 GPU。连续 3 帧绘制失败即认定句柄失效（典型场景
是 explorer.exe 被重启），自动 release + acquire 重建，无需人工干预。

如果资源管理器自己把那几块像素重绘成原壁纸（切主题、刷新桌面、幻灯片换图、
explorer 重建 WorkerW 都会发生），播放侧会看到画面变成静态壁纸一两秒。draw() 成功后
会记下几个采样点应有的颜色，was_repainted() 用 GetPixel 读回来比对，一旦不符就由
播放侧把最近一帧原样糊回去 —— 不依赖「等下一帧」，因为卡住时可能根本没有下一帧。

v1.1.0：新增 note_passive_repaint（全屏自动暂停时自愈线程要在背后悄悄补一帧，把桌面
交还系统）。补画时按像素真实尺寸画、且不刷新采样点 —— 采样点跟着补画一起变回"我们画的"，
下一轮也就不会再判成"被重绘"，不会和全屏程序来回抢。

v1.2.0：新增屏保画布 set_target(hwnd)。屏保 = 同一份解码与帧缓冲，换个窗口画：
切到屏保时缓存 WorkerW 句柄（不重新查找、不重建解码），退出时用缓存句柄切回桌面壁纸层。
屏保窗口下的像素采样判据同样有效：谁把"桌面"重绘了，自愈逻辑照样顶上去。
"""

from __future__ import annotations

import logging
import threading
from typing import Optional

from . import win32

FAIL_LIMIT = 3
BPP = 32
TARGET_WALLPAPER = "wallpaper"
TARGET_SAVER = "saver"
# 采样点用客户区比例表示，必须在未缩放（1:1）时才有意义
GUARD_POINTS = ((0.20, 0.25), (0.50, 0.55), (0.78, 0.32), (0.35, 0.78))
log = logging.getLogger("dr.render")


class WallpaperRenderer:
    """由播放线程和自愈线程共同调用，内部用 _lock 串行化 GDI 操作。"""

    def __init__(self) -> None:
        self.target = TARGET_WALLPAPER
        self.hwnd: Optional[int] = None
        self.size: tuple[int, int] = (0, 0)                  # 虚拟桌面物理尺寸
        self._wallpaper_hwnd: Optional[int] = None           # WorkerW 句柄（切屏保时缓存）
        self._dst: tuple[int, int, int, int] = (0, 0, 0, 0)  # 客户区绘制矩形
        self._bmi = None
        self._src: tuple[int, int] = (0, 0)                  # 当前 BITMAPINFO 描述的帧尺寸
        self._fails = 0
        self._rebuilt = 0
        self._expect: Optional[list[tuple[int, int, int]]] = None   # (x, y, COLORREF)
        self._lock = threading.RLock()

    def acquire(self) -> bool:
        """定位 WorkerW 并取虚拟桌面尺寸。失败返回 False，交给上层提示。"""
        hwnd = win32.find_wallpaper_hwnd()
        if not hwnd:
            log.error("未找到壁纸窗口 WorkerW（资源管理器未就绪？稍后自动重试）")
            return False
        with self._lock:
            self._wallpaper_hwnd = int(hwnd)
            _, _, w, h = win32.virtual_screen_rect()
            self.size = (w, h)
            if self.target == TARGET_WALLPAPER:
                self.hwnd = int(hwnd)
                self._dst = win32.client_rect(self.hwnd)
                self._bmi = None
                self._src = (0, 0)
                self._fails = 0
                self._expect = None
        if self.target == TARGET_WALLPAPER:
            log.info("已接管壁纸窗口 hwnd=0x%X 虚拟桌面=%dx%d 客户区=%dx%d",
                     self.hwnd, w, h, self._dst[2], self._dst[3])
        return True

    def set_target(self, hwnd: int) -> None:
        """切换绘制目标（v1.2.0）：hwnd>0 = 屏保全屏窗口；hwnd=0 = 回到桌面壁纸层。

        屏保窗口由外面的屏保线程创建，这里只登记"画到哪"，不抢焦点。
        切回壁纸层时优先用缓存的 WorkerW 句柄，不重新查找（屏保退出要秒回）。
        """
        if hwnd:
            with self._lock:
                if self.target == TARGET_WALLPAPER and self.hwnd:
                    self._wallpaper_hwnd = self.hwnd      # 记住 WorkerW，退出时直接用
                self.target = TARGET_SAVER
                self.hwnd = int(hwnd)
                self._dst = win32.client_rect(self.hwnd)
                self._bmi = None
                self._src = (0, 0)
                self._fails = 0
                self._expect = None
            log.info("绘制目标 → 屏保窗口 hwnd=0x%X 客户区=%dx%d",
                     int(hwnd), self._dst[2], self._dst[3])
            return
        saved = None
        with self._lock:
            self.target = TARGET_WALLPAPER
            saved = self._wallpaper_hwnd
            self.hwnd = None
            self._dst = (0, 0, 0, 0)
            self._bmi = None
            self._src = (0, 0)
            self._fails = 0
            self._expect = None
        if saved and win32.saver_window_alive(saved):
            with self._lock:
                if self.target == TARGET_WALLPAPER and self.hwnd is None:
                    self.hwnd = int(saved)
                    self._dst = win32.client_rect(int(saved))
                    self._bmi = None
                    self._src = (0, 0)
            log.info("绘制目标 → 桌面壁纸层（复用 WorkerW 0x%X）", int(saved))
            return
        self.acquire()

    def release(self, restore: bool = True) -> None:
        """把桌面还给资源管理器，再丢弃句柄缓存。

        restore=True：触发资源管理器重绘原壁纸（停止播放 / 退出时用）。
        restore=False：不碰桌面 —— 句柄失效后的内部重建必须走这个，否则重建瞬间
        会把原壁纸糊上来，用户看到的就是「视频变默认壁纸再变回来」的闪屏。
        """
        with self._lock:
            hwnd = self.hwnd
            if hwnd and restore:
                win32.refresh_desktop(hwnd)
            self.target = TARGET_WALLPAPER
            self.hwnd = None
            self._wallpaper_hwnd = None
            self.size = (0, 0)
            self._dst = (0, 0, 0, 0)
            self._bmi = None
            self._src = (0, 0)
            self._fails = 0
            self._expect = None

    @property
    def is_ready(self) -> bool:
        return self.hwnd is not None

    def draw(self, frame_bgra, frame_size: tuple[int, int]) -> bool:
        """绘制一帧（bytes / bytearray / memoryview 都行，零拷贝交给 GDI）。

        返回 False 表示这帧没上屏（连续 FAIL_LIMIT 次触发重建）。"""
        with self._lock:
            hwnd = self.hwnd
            sw, sh = frame_size
            if not hwnd or not frame_bgra or sw <= 0 or sh <= 0:
                return False
            if not win32.user32.IsWindow(win32.wintypes.HWND(hwnd)):
                return self._fail("窗口已不存在")
            if len(frame_bgra) < sw * sh * 4:     # 半帧绝不交给 GDI，否则越界读出血迹/花屏
                return self._fail(f"帧长度不足 {len(frame_bgra)}<{sw * sh * 4}")
            if (sw, sh) != self._src or self._bmi is None:
                self._bmi = win32.create_bitmapinfo(sw, sh, BPP)
                self._src = (sw, sh)
            hdc = win32.user32.GetDC(win32.wintypes.HWND(hwnd))
            if not hdc:
                return self._fail("GetDC 失败")
            try:
                drawn = win32.stretch_dibits(int(hdc), self._dst, (sw, sh), frame_bgra, self._bmi)
            finally:
                win32.user32.ReleaseDC(win32.wintypes.HWND(hwnd), win32.wintypes.HDC(hdc))
            if drawn == 0:
                return self._fail(f"StretchDIBits=0 err={win32.get_last_error()}")
            self._fails = 0
            self._expect = self._expected_points(frame_bgra, sw, sh)
            return True

    def was_repainted(self) -> bool:
        """桌面上的像素是否已经不是我们画的那一帧（被系统/别人重绘成原壁纸）。"""
        with self._lock:
            hwnd, expect = self.hwnd, self._expect
            if not hwnd or not expect:
                return False
            actual = win32.sample_pixels(hwnd, [(x, y) for x, y, _ in expect])
            if not actual:                 # 读不到就别乱判
                return False
            return any(a != c for a, (_, _, c) in zip(actual, expect))

    def repaint_if_repainted(self, frame_bgra, frame_size: tuple[int, int]) -> bool:
        """被重绘了就把手上这一帧原样糊回去。返回 True = 这次真的补画了。"""
        if not self.was_repainted():
            return False
        return self.draw(frame_bgra, frame_size)

    def note_passive_repaint(self) -> bool:
        """全屏期间用：像素确实被别人改过 → 返回 True 并"认账"这笔变化。

        只是把采样点判据更新成当前真实像素（等于我们画上去的），并不真的绘制 ——
        桌面上那帧此前已经画过，回来后看起来就和补画过一模一样。用"先读后写"保证
        每个巡检周期最多触发一次，不会和全屏程序来回抢。
        """
        with self._lock:
            if not self.was_repainted():
                return False
            return True

    def _expected_points(self, frame_bgra, sw: int, sh: int):
        """从帧里算出采样点应有的 COLORREF；尺寸不是 1:1 时返回 None（比对无意义）。"""
        dw, dh = self._dst[2], self._dst[3]
        if (sw, sh) != (dw, dh) or not dw or not dh:
            return None
        out = []
        for fx, fy in GUARD_POINTS:
            x = min(dw - 1, max(0, int(dw * fx)))
            y = min(dh - 1, max(0, int(dh * fy)))
            i = (y * sw + x) * 4
            b, g, r = frame_bgra[i], frame_bgra[i + 1], frame_bgra[i + 2]
            # COLORREF 是 0x00BBGGRR：红在低字节，蓝在高字节（GetPixel 实测确认过，
            # 反过来写会让每个采样点都判成"被重绘"）
            out.append((x, y, r | (g << 8) | (b << 16)))
        return out

    def _fail(self, why: str) -> bool:
        self._fails += 1
        log.warning("绘制失败 %d/%d：%s", self._fails, FAIL_LIMIT, why)
        if self._fails < FAIL_LIMIT:
            return False
        self._fails = 0
        self._rebuilt += 1
        target = self.target
        log.warning("句柄失效，已重建（累计第 %d 次）", self._rebuilt)
        with self._lock:
            self.hwnd = None
            self._dst = (0, 0, 0, 0)
            self._bmi = None
            self._src = (0, 0)
            self._expect = None
        if target == TARGET_SAVER:
            return False                 # 屏保窗口没了：交给上层退出屏保
        return self.acquire()
