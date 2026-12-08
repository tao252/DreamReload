# v1.2.0
"""win32 —— user32 / gdi32 / kernel32 的 ctypes 薄封装，项目全部 Win32 依赖在此。

对外接口：
    set_dpi_aware() / virtual_screen_rect() / client_rect(hwnd)
    find_wallpaper_hwnd() -> int | None        # 承载壁纸的 WorkerW
    create_bitmapinfo(w, h, bpp=32) / stretch_dibits(hdc, dst, src, bits, bmi)
    send_message_timeout(hwnd, msg, w, l, timeout_ms) -> bool
    acquire_mutex(name) -> (handle, already_exists) / release_mutex(handle)
    enum_top_windows(predicate) / get_last_error() / user32 / gdi32 / wintypes
    fullscreen_window(ignore=()) -> (hwnd, pid, title) | None   # 前台独占全屏检测

v1.2.0 空闲屏保：
    idle_seconds() -> float                     # 系统空闲秒数（GetLastInputInfo）
    saver_window_new() -> int                   # 无边框置顶全屏窗口（在调用线程里建）
    saver_window_alive(hwnd) / pump_messages(hwnd)   # 窗口消息泵，返回输入事件
    saver_window_hide(hwnd) / saver_window_destroy(hwnd) / saver_window_rect(hwnd)
    foreground_is(hwnd) / relinquish_foreground(pid) / system_saver_running()

不含任何播放或界面逻辑。
"""

from __future__ import annotations

import ctypes
import time
from ctypes import wintypes
from typing import Callable, Iterable, Optional

user32 = ctypes.WinDLL("user32", use_last_error=True)
gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

# 系统度量索引
SM_CXSCREEN, SM_CYSCREEN = 0, 1             # 主屏宽/高
SM_XVIRTUALSCREEN, SM_YVIRTUALSCREEN = 76, 77   # 虚拟桌面左上角（副屏在左时可为负）
SM_CXVIRTUALSCREEN, SM_CYVIRTUALSCREEN = 78, 79  # 虚拟桌面总宽/高

# 窗口、消息与 GDI 常量
GW_HWNDNEXT = 2                 # GetWindow：Z 序下一个顶层窗口
GW_OWNER = 4                    # GetWindow：所有者窗口，有主的窗口不算独占全屏
GWL_STYLE = -16                 # GetWindowLong：窗口样式
WS_CHILD = 0x40000000           # 子窗口
WS_CAPTION = 0x00C00000         # 有标题栏（无边框全屏游戏没有）
WS_POPUP = 0x80000000           # 弹出窗口（无边框）
WS_EX_TOPMOST = 0x00000008      # 置顶
WS_EX_TOOLWINDOW = 0x00000080   # 不进 Alt+Tab
SMTO_NORMAL = 0x0000            # SendMessageTimeout：正常阻塞模式
WM_WORKERW_TRIGGER = 0x052C     # 发给 Progman，令资源管理器派生承载壁纸的 WorkerW
DIB_RGB_COLORS = 0              # 调色板为绝对 RGB
SRCCOPY = 0x00CC0020            # 光栅操作：源直接覆盖目标
BI_RGB = 0                      # BITMAPINFOHEADER：无压缩
HALFTONE = 4                    # SetStretchBltMode：半色调误差扩散，缩放最平滑但很贵
COLORONCOLOR = 3                # 直接丢像素，缩放会毛刺，但比 HALFTONE 快约 9 倍
ERROR_ALREADY_EXISTS = 183      # CreateMutexW：对象已存在 → 已有实例（不是 80）
CREATE_NO_WINDOW = 0x08000000   # 子进程不分配控制台，否则每帧闪黑框
RDW_INVALIDATE = 0x0001         # RedrawWindow：标记无效，触发重绘
RDW_ERASE = 0x0004              # 重绘前擦背景
RDW_ALLCHILDREN = 0x0080        # 连同子窗口一起
RDW_UPDATENOW = 0x0100          # 立刻更新，不等到空闲

# --- v1.2.0 屏保用到的消息与开关 ---
WM_CLOSE = 0x0010
WM_NCDESTROY = 0x0082
WM_KEYDOWN, WM_KEYUP = 0x0100, 0x0101
WM_SYSKEYDOWN, WM_SYSKEYUP = 0x0104, 0x0105
WM_MOUSEMOVE, WM_LBUTTONDOWN, WM_LBUTTONUP = 0x0200, 0x0201, 0x0202
WM_RBUTTONDOWN, WM_RBUTTONUP = 0x0204, 0x0205
WM_MBUTTONDOWN, WM_MBUTTONUP = 0x0207, 0x0208
WM_MOUSEWHEEL, WM_MOUSEHWHEEL = 0x020A, 0x020E
PM_REMOVE = 0x0001              # PeekMessage：取走消息
SW_SHOWNA = 8                   # ShowWindow：显示并置顶但不激活
SW_HIDE = 0                     # ShowWindow：隐藏
SW_SHOW = 5                     # ShowWindow：正常显示并激活
SW_RESTORE = 9                  # ShowWindow：恢复最小化/隐藏窗口
SPI_GETSCREENSAVERRUNNING = 114 # SystemParametersInfo：系统屏保是否在跑

__all__ = ["SM_XVIRTUALSCREEN", "SM_YVIRTUALSCREEN", "SM_CXVIRTUALSCREEN",
           "SM_CYVIRTUALSCREEN", "GW_HWNDNEXT", "GW_OWNER", "GWL_STYLE", "WS_CHILD",
           "WS_CAPTION", "WS_POPUP", "WS_EX_TOPMOST", "WS_EX_TOOLWINDOW",
           "SMTO_NORMAL", "DIB_RGB_COLORS", "SRCCOPY", "HALFTONE", "COLORONCOLOR",
           "WM_WORKERW_TRIGGER", "CREATE_NO_WINDOW",
           "user32", "gdi32", "BITMAPINFO", "set_dpi_aware", "virtual_screen_rect",
           "find_wallpaper_hwnd", "create_bitmapinfo", "stretch_dibits", "draw_dib",
           "refresh_desktop", "client_rect", "send_message_timeout", "acquire_mutex",
           "release_mutex", "enum_top_windows", "get_last_error", "wintypes",
           "sample_pixels", "fullscreen_window", "window_classes", "window_rect",
           "class_name", "window_title",
           "idle_seconds", "cursor_pos", "saver_window_new", "saver_window_show", "saver_window_hide",
           "saver_window_destroy", "saver_window_alive", "saver_window_rect",
           "pump_messages", "saver_try_focus", "foreground_is", "foreground_hwnd",
           "relinquish_foreground", "system_saver_running", "activate_existing_window"]


class BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [("biSize", wintypes.DWORD), ("biWidth", wintypes.LONG),
                ("biHeight", wintypes.LONG),          # 负值 = 自上而下
                ("biPlanes", wintypes.WORD), ("biBitCount", wintypes.WORD),
                ("biCompression", wintypes.DWORD), ("biSizeImage", wintypes.DWORD),
                ("biXPelsPerMeter", wintypes.LONG), ("biYPelsPerMeter", wintypes.LONG),
                ("biClrUsed", wintypes.DWORD), ("biClrImportant", wintypes.DWORD)]


class BITMAPINFO(ctypes.Structure):
    _fields_ = [("bmiHeader", BITMAPINFOHEADER), ("bmiColors", wintypes.DWORD * 3)]


WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
H = wintypes.HWND
I = ctypes.c_int
U = ctypes.c_uint


def _proto(lib, name, restype, argtypes):
    """集中声明 Win32 函数原型，避免几十行重复的 argtypes/restype 赋值。"""
    func = getattr(lib, name)
    func.restype = restype
    func.argtypes = argtypes
    return func


_proto(user32, "GetSystemMetrics", I, [I])
_proto(user32, "FindWindowW", H, [wintypes.LPCWSTR, wintypes.LPCWSTR])
_proto(user32, "FindWindowExW", H, [H, H, wintypes.LPCWSTR, wintypes.LPCWSTR])
_proto(user32, "GetClassNameW", I, [H, wintypes.LPWSTR, I])
_proto(user32, "GetWindowTextW", I, [H, wintypes.LPWSTR, I])
_proto(user32, "GetWindowRect", wintypes.BOOL, [H, ctypes.POINTER(wintypes.RECT)])
_proto(user32, "GetClientRect", wintypes.BOOL, [H, ctypes.POINTER(wintypes.RECT)])
_proto(user32, "IsWindow", wintypes.BOOL, [H])
_proto(user32, "IsWindowVisible", wintypes.BOOL, [H])
_proto(user32, "EnumWindows", wintypes.BOOL, [WNDENUMPROC, wintypes.LPARAM])
_proto(user32, "GetDC", wintypes.HDC, [H])
_proto(user32, "ReleaseDC", I, [H, wintypes.HDC])
_proto(user32, "SetProcessDPIAware", wintypes.BOOL, [])
_proto(user32, "SendMessageTimeoutW", wintypes.LPARAM,
       [H, U, wintypes.WPARAM, wintypes.LPARAM, U, U, ctypes.POINTER(ctypes.c_size_t)])
_proto(user32, "GetForegroundWindow", H, [])
_proto(user32, "GetWindow", H, [H, U])
_proto(user32, "GetWindowLongW", wintypes.LONG, [H, I])
_proto(user32, "GetWindowThreadProcessId", wintypes.DWORD,
       [H, ctypes.POINTER(wintypes.DWORD)])
_proto(gdi32, "SetStretchBltMode", I, [wintypes.HDC, I])
_proto(gdi32, "SetBrushOrgEx", wintypes.BOOL,
       [wintypes.HDC, I, I, ctypes.POINTER(wintypes.POINT)])
_proto(gdi32, "StretchDIBits", I, [wintypes.HDC, I, I, I, I, I, I, I, I,
                                   ctypes.c_void_p, ctypes.POINTER(BITMAPINFO), U, U])
_proto(gdi32, "SetDIBitsToDevice", I, [wintypes.HDC, I, I, wintypes.DWORD, wintypes.DWORD,
                                       I, I, wintypes.UINT, wintypes.UINT, ctypes.c_void_p,
                                       ctypes.POINTER(BITMAPINFO), U])
_proto(gdi32, "GetPixel", wintypes.DWORD, [wintypes.HDC, I, I])
_proto(user32, "InvalidateRect", wintypes.BOOL, [H, ctypes.c_void_p, wintypes.BOOL])
_proto(user32, "RedrawWindow", wintypes.BOOL, [H, ctypes.c_void_p, wintypes.HRGN, U])
_proto(kernel32, "CreateMutexW", wintypes.HANDLE, [ctypes.c_void_p, wintypes.BOOL,
                                                   wintypes.LPCWSTR])
_proto(kernel32, "CloseHandle", wintypes.BOOL, [wintypes.HANDLE])
# --- v1.2.0：空闲检测 / 屏保窗口 ---
_proto(user32, "GetLastInputInfo", wintypes.BOOL, [ctypes.c_void_p])
_proto(kernel32, "GetTickCount", wintypes.DWORD, [])
_proto(kernel32, "GetCurrentProcessId", wintypes.DWORD, [])
_proto(kernel32, "GetCurrentThreadId", wintypes.DWORD, [])
_proto(kernel32, "GetModuleHandleW", wintypes.HMODULE, [wintypes.LPCWSTR])
_proto(user32, "RegisterClassExW", wintypes.WORD, [ctypes.c_void_p])
_proto(user32, "CreateWindowExW", H, [wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR,
                                      wintypes.DWORD, I, I, I, I, H, H,
                                      wintypes.HMODULE, ctypes.c_void_p])
_proto(user32, "DestroyWindow", wintypes.BOOL, [H])
_proto(user32, "ShowWindow", wintypes.BOOL, [H, I])
_proto(user32, "SetWindowPos", wintypes.BOOL, [H, H, I, I, I, I, U])
_proto(user32, "SetForegroundWindow", wintypes.BOOL, [H])
_proto(user32, "AttachThreadInput", wintypes.BOOL, [wintypes.DWORD, wintypes.DWORD,
                                                    wintypes.BOOL])
_proto(user32, "PeekMessageW", wintypes.BOOL,
       [ctypes.POINTER(wintypes.MSG), H, U, U, U])
_proto(user32, "TranslateMessage", wintypes.BOOL, [ctypes.POINTER(wintypes.MSG)])
_proto(user32, "DispatchMessageW", wintypes.LPARAM, [ctypes.POINTER(wintypes.MSG)])
_proto(user32, "DefWindowProcW", wintypes.LPARAM, [H, U, wintypes.WPARAM, wintypes.LPARAM])
_proto(user32, "GetCursorPos", wintypes.BOOL, [ctypes.POINTER(wintypes.POINT)])
_proto(user32, "SystemParametersInfoW", wintypes.BOOL, [U, U, ctypes.c_void_p, U])


def get_last_error() -> int:
    """当前线程最近的 Win32 错误码（DLL 以 use_last_error=True 加载）。"""
    return ctypes.get_last_error()


def set_dpi_aware() -> None:
    """进程设为 Per-Monitor-V2 DPI 感知，必须在建任何窗口之前。

    DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = -4（Win10 1703+）。老系统没有这个
    入口，回退进程级 SetProcessDPIAware()；再失败也不抛异常，只是尺寸可能不准。
    """
    try:
        _proto(user32, "SetProcessDpiAwarenessContext", wintypes.BOOL, [ctypes.c_void_p])
        if user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4)):
            return
    except (AttributeError, OSError, ValueError):
        pass
    try:
        user32.SetProcessDPIAware()
    except (AttributeError, OSError, ValueError):
        pass


def virtual_screen_rect() -> tuple[int, int, int, int]:
    """整个虚拟桌面（所有显示器并集）的 x, y, w, h，物理像素。"""
    g = user32.GetSystemMetrics
    x, y, w, h = g(SM_XVIRTUALSCREEN), g(SM_YVIRTUALSCREEN), g(SM_CXVIRTUALSCREEN), g(SM_CYVIRTUALSCREEN)
    if w <= 0 or h <= 0:      # 会话未就绪等极端情况退回主屏
        w, h = g(SM_CXSCREEN) or 1920, g(SM_CYSCREEN) or 1080
    return x, y, w, h


def client_rect(hwnd: int) -> tuple[int, int, int, int]:
    """客户区，恒以 (0, 0, w, h) 返回，供 StretchDIBits 目标矩形直接用。"""
    rect = wintypes.RECT()
    if not user32.GetClientRect(H(hwnd), ctypes.byref(rect)):
        _, _, w, h = virtual_screen_rect()
        return 0, 0, w, h
    return 0, 0, max(1, rect.right - rect.left), max(1, rect.bottom - rect.top)


def window_rect(hwnd: int) -> tuple[int, int, int, int]:
    rect = wintypes.RECT()
    if not user32.GetWindowRect(H(hwnd), ctypes.byref(rect)):
        return 0, 0, 0, 0
    return rect.left, rect.top, rect.right - rect.left, rect.bottom - rect.top


def class_name(hwnd: int) -> str:
    buf = ctypes.create_unicode_buffer(256)
    return buf.value if user32.GetClassNameW(H(hwnd), buf, 256) else ""


def window_title(hwnd: int) -> str:
    buf = ctypes.create_unicode_buffer(256)
    return buf.value if user32.GetWindowTextW(H(hwnd), buf, 256) else ""


def window_classes(hwnds: Iterable[int]) -> list[str]:
    """窗口句柄列表 → 类名列表（判断全屏的是不是自己的窗口时用）。"""
    return [class_name(int(h)) for h in hwnds if h]


def enum_top_windows(predicate: Callable[[int], bool]) -> list[int]:
    """按 Z 序（自顶向下）枚举满足 predicate 的顶层窗口。"""
    found: list[int] = []
    cb = WNDENUMPROC(lambda hwnd, _lp: (found.append(int(hwnd)) if predicate(int(hwnd)) else None) or True)
    user32.EnumWindows(cb, 0)
    return found


def send_message_timeout(hwnd: int, msg: int, wparam: int, lparam: int, timeout_ms: int) -> bool:
    """带超时发送消息，避免资源管理器无响应时把本进程一起挂死。"""
    if not hwnd:
        return False
    result = ctypes.c_size_t(0)
    ret = user32.SendMessageTimeoutW(H(hwnd), msg, wintypes.WPARAM(wparam),
                                     wintypes.LPARAM(lparam), SMTO_NORMAL, timeout_ms,
                                     ctypes.byref(result))
    return bool(ret)


def create_bitmapinfo(w: int, h: int, bpp: int = 32) -> BITMAPINFO:
    """32bpp BGRA、自上而下（biHeight 取负）的 BITMAPINFO。

    32 位一像素，行字节数天然 4 字节对齐，省掉 scanline 补位计算。
    """
    bmi = BITMAPINFO()
    hdr = bmi.bmiHeader
    hdr.biSize = ctypes.sizeof(BITMAPINFOHEADER)
    hdr.biWidth, hdr.biHeight = w, -h       # 负高度 = top-down，内存首行即屏幕首行
    hdr.biPlanes, hdr.biBitCount = 1, bpp
    hdr.biCompression = BI_RGB
    hdr.biSizeImage = w * h * (bpp // 8)
    return bmi


def _dib_ptr(bits) -> ctypes.c_void_p:
    """把帧缓冲当位图指针传给 GDI，全程零拷贝。

    bytes：c_char_p 直接取内部缓冲区地址；memoryview / bytearray：from_buffer 取
    可写视图再取地址。调用方必须在 GDI 调用返回前保持 bits 引用（下面两个函数都是
    同步调用，局部变量还在作用域内），期间不要 resize 该缓冲。
    """
    if isinstance(bits, bytes):
        return ctypes.cast(ctypes.c_char_p(bits), ctypes.c_void_p)
    try:
        return ctypes.cast(ctypes.addressof(ctypes.c_char.from_buffer(bits)), ctypes.c_void_p)
    except (TypeError, ValueError):        # 只读视图等退化情况：拷一份保底
        return ctypes.cast(ctypes.c_char_p(bytes(bits)), ctypes.c_void_p)


def draw_dib(hdc: int, dst: tuple[int, int, int, int], src_size: tuple[int, int],
             bits: bytes, bmi: BITMAPINFO) -> int:
    """源尺寸 == 目标尺寸时走 1:1 拷贝（SetDIBitsToDevice）。

    实测 1920×1080：这条路径 4.2ms/帧，而 HALFTONE 的 StretchDIBits 要 37.2ms/帧，
    24fps 的 41.7ms 预算几乎全被它吃掉。既然 ffmpeg 已经把画面裁成桌面尺寸，
    这里就没有任何缩放工作要做。返回值 = 实际拷贝的行数，0 表示失败。
    """
    if not hdc or not bits:
        return 0
    dx, dy, _dw, _dh = dst
    sw, sh = src_size
    return gdi32.SetDIBitsToDevice(hdc, dx, dy, sw, sh, 0, 0, 0, sh,
                                   _dib_ptr(bits), ctypes.byref(bmi), DIB_RGB_COLORS)


def stretch_dibits(hdc: int, dst: tuple[int, int, int, int], src_size: tuple[int, int],
                   bits: bytes, bmi: BITMAPINFO) -> int:
    """把内存 BGRA 位图绘制到 hdc。返回 0 = 失败。

    尺寸相同 → 直接抄（draw_dib）；真的需要缩放才开 HALFTONE，因为 HALFTONE
    是 CPU 重采样，1080p 一帧要几十毫秒，只有这种偶发场景才值得。
    """
    if not hdc or not bits:
        return 0
    dx, dy, dw, dh = dst
    sw, sh = src_size
    if (sw, sh) == (dw, dh):
        return draw_dib(hdc, dst, src_size, bits, bmi)
    gdi32.SetStretchBltMode(hdc, HALFTONE)      # 半色调重采样，比默认 COLORONCOLOR 平滑
    gdi32.SetBrushOrgEx(hdc, 0, 0, None)        # HALFTONE 要求先设画刷原点
    return gdi32.StretchDIBits(hdc, dx, dy, dw, dh, 0, 0, sw, sh,
                               _dib_ptr(bits), ctypes.byref(bmi), DIB_RGB_COLORS, SRCCOPY)


def sample_pixels(hwnd: int, points) -> list[int]:
    """读壁纸窗口上几个点当前的实际像素，返回 COLORREF（0x00BBGGRR）。

    用来判断「桌面是不是被资源管理器/别的程序重绘成原壁纸了」：我们画上去的像素
    会一直留着，但只要有人 invalidate 它，上面就换成真壁纸。读不到返回空列表，
    调用方自行当「检测不了」处理，不能当「被重绘」。
    """
    hdc = user32.GetDC(H(hwnd))
    if not hdc:
        return []
    try:
        out: list[int] = []
        for x, y in points:
            color = gdi32.GetPixel(hdc, int(x), int(y))
            if color == 0xFFFFFFFF:          # CLR_INVALID
                return []
            out.append(int(color))
        return out
    finally:
        user32.ReleaseDC(H(hwnd), hdc)


def refresh_desktop(hwnd: int) -> None:
    """让资源管理器重绘自己的壁纸，把被我们画过的桌面还原。

    停止播放 / 退出时调用：壁纸窗口上的画会一直留着，只有 invalidate 才会触发
    资源管理器重新绘制原壁纸。
    """
    if not hwnd:
        return
    try:
        user32.InvalidateRect(H(hwnd), None, True)
        user32.RedrawWindow(H(hwnd), None, None,
                            RDW_INVALIDATE | RDW_ERASE | RDW_ALLCHILDREN | RDW_UPDATENOW)
    except (AttributeError, OSError, ValueError):
        pass


def _covers_virtual_desktop(hwnd: int) -> bool:
    x, y, w, h = virtual_screen_rect()
    wx, wy, ww, wh = window_rect(hwnd)
    return ww >= w and wh >= h and wx <= x and wy <= y


def find_wallpaper_hwnd() -> Optional[int]:
    """定位真正绘制壁纸的 WorkerW，找不到返回 None（不抛异常，由上层提示）。

    1) FindWindow("Progman")
    2) 发 0x052C 触发资源管理器派生 WorkerW —— 不发就拿不到正确窗口
    3) 类名 WorkerW 且带 SHELLDLL_DefView 子窗口 → 取它 Z 序后面的那个 WorkerW
    4) 回退：枚举所有 WorkerW，挑没有 DefView 子窗口且覆盖整个虚拟桌面的那个
    禁止直接 FindWindow("WorkerW", None) 取第一个。
    """
    progman = user32.FindWindowW("Progman", None)
    if progman:
        send_message_timeout(int(progman), WM_WORKERW_TRIGGER, 0, 0, 2000)

    def has_defview(hwnd: int) -> bool:
        return bool(user32.FindWindowExW(H(hwnd), None, "SHELLDLL_DefView", None))

    def is_workerw(hwnd: int) -> bool:
        return class_name(hwnd) == "WorkerW"

    for hwnd in enum_top_windows(lambda h: is_workerw(h) and has_defview(h)):
        nxt = user32.FindWindowExW(None, H(hwnd), "WorkerW", None)
        if nxt:
            return int(nxt)
    for hwnd in enum_top_windows(lambda h: is_workerw(h) and not has_defview(h)
                                 and user32.IsWindowVisible(H(h))):
        if _covers_virtual_desktop(hwnd):
            return hwnd
    if progman and has_defview(int(progman)):   # Win11 某些版本不派生 WorkerW
        return int(progman)
    return None


# 这些类名是桌面/任务栏/系统壳窗口，永远不算"独占全屏应用"
_SHELL_CLASSES = ("WorkerW", "Progman", "Shell_TrayWnd", "Shell_SecondaryTrayWnd",
                  "DV2ControlHost", "Shell_InputSwitchTopLevelWindow", "TrayNotifyWnd")
_SHELL_TITLES = ("Program Manager", "桌面", "Desktop")


def fullscreen_window(ignore: Iterable[int] = ()) -> Optional[tuple[int, int, str]]:
    """前台窗口是否铺满整个虚拟桌面（独占全屏）。是则返回 (hwnd, pid, 标题)，否则 None。

    判定顺序：GetForegroundWindow → 可见 → 不是子窗口 → 没有所有者窗口 → 无标题栏
    （无边框全屏；任务栏/桌面带标题栏或属于壳类）→ 矩形盖住整个虚拟桌面。
    ignore 里放本程序自己的窗口句柄，避免把自己误判成全屏应用。
    """
    try:
        fg = int(user32.GetForegroundWindow() or 0)
        ignore_set = {int(h) for h in ignore if h}
        if fg and fg in ignore_set:
            return None        # 前台是本程序：直接排除
        if not fg or not user32.IsWindowVisible(H(fg)):
            return None
        if int(user32.GetWindow(fg, GW_OWNER) or 0):
            return None
        style = user32.GetWindowLongW(H(fg), GWL_STYLE)
        if style & WS_CHILD or style & WS_CAPTION:
            return None
        if class_name(fg) in _SHELL_CLASSES:
            return None
        title = window_title(fg)
        if title in _SHELL_TITLES:
            return None
        if not _covers_virtual_desktop(fg):
            return None
        pid = wintypes.DWORD(0)
        user32.GetWindowThreadProcessId(H(fg), ctypes.byref(pid))
        return fg, int(pid.value), title
    except (OSError, ValueError, AttributeError):
        return None


def acquire_mutex(name: str) -> tuple[Optional[int], bool]:
    """创建命名互斥量，返回 (句柄, 是否已有实例)。句柄要持有到进程退出。"""
    handle = kernel32.CreateMutexW(None, False, name)
    if not handle:
        return None, False
    return int(handle), get_last_error() == ERROR_ALREADY_EXISTS


def release_mutex(handle: int) -> None:
    kernel32.CloseHandle(H(handle))


# ==================== v1.2.0：空闲检测 + 全屏屏保窗口 ====================
class LASTINPUTINFO(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.UINT), ("dwTime", wintypes.DWORD)]


class WNDCLASSEXW(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.UINT), ("style", wintypes.UINT),
                ("lpfnWndProc", ctypes.c_void_p), ("cbClsExtra", I),
                ("cbWndExtra", I), ("hInstance", wintypes.HMODULE),
                ("hIcon", wintypes.HANDLE), ("hCursor", wintypes.HANDLE),
                ("hbrBackground", wintypes.HANDLE), ("lpszMenuName", wintypes.LPCWSTR),
                ("lpszClassName", wintypes.LPCWSTR), ("hIconSm", wintypes.HANDLE)]


WNDPROC = ctypes.WINFUNCTYPE(wintypes.LPARAM, H, U, wintypes.WPARAM, wintypes.LPARAM)
_SAVER_CLASS = "DreamReloadSaver"
_SAVER_REGISTERED = False
_SAVER_PROC = None            # 必须一直持有：窗口过程地址被回收会立刻崩溃


def _saver_proc(hwnd, msg, wparam, lparam):
    """屏保窗口过程：自身只处理"点关闭就销毁"，其余交给系统默认处理。"""
    if int(msg) == WM_CLOSE:
        user32.DestroyWindow(hwnd)
        return 0
    return user32.DefWindowProcW(hwnd, msg, wparam, lparam)


def _register_saver_class() -> bool:
    """注册屏保窗口类（进程内只注册一次）；失败返回 False，上层退化成不进屏保。"""
    global _SAVER_REGISTERED, _SAVER_PROC
    if _SAVER_REGISTERED:
        return True
    if _SAVER_PROC is None:
        _SAVER_PROC = WNDPROC(_saver_proc)
    try:
        wc = WNDCLASSEXW()
        wc.cbSize = ctypes.sizeof(WNDCLASSEXW)
        wc.lpfnWndProc = ctypes.cast(_SAVER_PROC, ctypes.c_void_p)
        wc.hInstance = kernel32.GetModuleHandleW(None)
        wc.hbrBackground = wintypes.HANDLE(1)      # COLOR_BTNFACE+1，首帧前垫个底色
        wc.lpszClassName = _SAVER_CLASS
        if not user32.RegisterClassExW(ctypes.byref(wc)):
            if get_last_error() != 1410:           # 1410 = 类已存在，重复注册无妨
                return False
    except (OSError, ValueError, AttributeError):
        return False
    _SAVER_REGISTERED = True
    return True


def idle_seconds() -> float:
    """系统空闲秒数：距最近一次鼠标/键盘输入过了多久（本会话）。

    锁屏（Win+L）、远程桌面断开会话时 GetLastInputInfo 可能失败或不走；
    失败返回 0，上层就当"刚有输入"，宁可晚进屏保也不误伤。
    """
    info = LASTINPUTINFO()
    info.cbSize = ctypes.sizeof(LASTINPUTINFO)
    try:
        if not user32.GetLastInputInfo(ctypes.byref(info)):
            return 0.0
        elapsed = (kernel32.GetTickCount() - info.dwTime) & 0xFFFFFFFF   # 49.7 天回绕
    except (OSError, ValueError, AttributeError):
        return 0.0
    return elapsed / 1000.0


def system_saver_running() -> bool:
    """系统的屏幕保护是否正在运行（SystemParametersInfo 114）。读不到当否。"""
    flag = wintypes.BOOL(0)
    try:
        if not user32.SystemParametersInfoW(SPI_GETSCREENSAVERRUNNING, 0,
                                            ctypes.byref(flag), 0):
            return False
    except (OSError, ValueError, AttributeError):
        return False
    return bool(flag.value)


def cursor_pos() -> tuple[int, int]:
    """当前光标屏幕坐标 (x, y)，供屏保轮询判断鼠标是否移动。

    取不到返回 (-1, -1)；坐标不可读时不应让屏保线程崩掉，上层只做相等比较。
    """
    pt = wintypes.POINT()
    try:
        if not user32.GetCursorPos(ctypes.byref(pt)):
            return (-1, -1)
        return (int(pt.x), int(pt.y))
    except (OSError, ValueError, AttributeError):
        return (-1, -1)


def saver_window_new() -> int:
    """建无边框、置顶、不占 Alt+Tab、盖满整个虚拟桌面的屏保窗口。返回 hwnd，0=失败。

    必须在调用线程里建、也由该线程泵消息（窗口属于创建它的线程）。不主动抢焦点：
    抢焦点会打断用户的背景程序，Win10/11 对这种"抢来的前台"还有弹回规则。
    """
    if not _register_saver_class():
        return 0
    try:
        x, y, w, h = virtual_screen_rect()
        hwnd = user32.CreateWindowExW(WS_EX_TOPMOST | WS_EX_TOOLWINDOW, _SAVER_CLASS,
                                      "DreamReload", WS_POPUP,
                                      int(x), int(y), int(w), int(h),
                                      None, None, kernel32.GetModuleHandleW(None), None)
        hwnd = int(hwnd or 0)
        if hwnd:
            saver_window_show(hwnd)
        return hwnd
    except (OSError, ValueError, AttributeError):
        return 0


def saver_window_show(hwnd: int) -> None:
    """盖满全屏、置顶、显示（不激活）。"""
    if not hwnd:
        return
    try:
        x, y, w, h = virtual_screen_rect()
        # HWND_TOPMOST=-1；SWP_SHOWWINDOW=0x40 | SWP_FRAMECHANGED=0x20
        user32.SetWindowPos(H(hwnd), H(-1), int(x), int(y), int(w), int(h), 0x0040 | 0x0020)
        user32.ShowWindow(H(hwnd), SW_SHOWNA)
        user32.InvalidateRect(H(hwnd), None, False)
    except (OSError, ValueError, AttributeError):
        pass


def saver_window_hide(hwnd: int) -> None:
    if not hwnd:
        return
    try:
        user32.ShowWindow(H(hwnd), SW_HIDE)
    except (OSError, ValueError, AttributeError):
        pass


def saver_window_destroy(hwnd: int) -> None:
    if not hwnd:
        return
    try:
        if user32.IsWindow(H(hwnd)):
            user32.DestroyWindow(H(hwnd))
    except (OSError, ValueError, AttributeError):
        pass


def saver_window_alive(hwnd: int) -> bool:
    try:
        return bool(hwnd) and bool(user32.IsWindow(H(hwnd)))
    except (OSError, ValueError, AttributeError):
        return False


def saver_window_rect(hwnd: int) -> tuple[int, int, int, int]:
    """屏保窗口真实客户区 (0, 0, w, h)，直接当 GDI 目标矩形用。"""
    return client_rect(hwnd)


def saver_try_focus(hwnd: int) -> bool:
    """屏保窗口拿不到键盘消息就侦测不到按键；这里试着把前台给自己一次。

    只在"当前前台本来就是本程序/没有前台"时调用（见 saver.py），不会切走用户正在用的
    程序。失败返回 False，上层靠光标移动 / GetLastInputInfo 兜底。
    """
    if not hwnd:
        return False
    try:
        user32.SetForegroundWindow(H(hwnd))
        return True
    except (OSError, ValueError, AttributeError):
        return False


def foreground_hwnd() -> int:
    try:
        return int(user32.GetForegroundWindow() or 0)
    except (OSError, ValueError, AttributeError):
        return 0


def foreground_is(hwnd: int) -> bool:
    """前台是不是这个窗口（屏保窗口不抢前台，所以通常为 False，仅作参考）。"""
    return bool(hwnd) and foreground_hwnd() == int(hwnd)


def relinquish_foreground(pid: int = 0) -> None:
    """把前台焦点还给"不属于本进程"的窗口（退出屏保时用）。全程失败也不报错。"""
    me = int(kernel32.GetCurrentProcessId())
    skip = {me, int(pid or me)}
    try:
        fg = foreground_hwnd()
        if fg:
            owner = wintypes.DWORD(0)
            user32.GetWindowThreadProcessId(H(fg), ctypes.byref(owner))
            if int(owner.value) not in skip:
                return                                   # 已经不在我们手里
        target = 0
        for hwnd in enum_top_windows(lambda h: bool(user32.IsWindowVisible(H(h)))):
            owner = wintypes.DWORD(0)
            user32.GetWindowThreadProcessId(H(hwnd), ctypes.byref(owner))
            if int(owner.value) in skip:
                continue
            target = int(hwnd)
            break
        if not target:
            target = int(user32.FindWindowW("Progman", None) or 0)
        if not target:
            return
        this_thread = kernel32.GetCurrentThreadId()
        target_thread = user32.GetWindowThreadProcessId(H(target), None)
        attached = False
        if target_thread and int(target_thread) != int(this_thread):
            attached = bool(user32.AttachThreadInput(int(this_thread), int(target_thread), True))
        try:
            user32.SetForegroundWindow(H(target))
        finally:
            if attached:
                user32.AttachThreadInput(int(this_thread), int(target_thread), False)
    except (OSError, ValueError, AttributeError):
        pass


def activate_existing_window(title_prefix: str, exclude_class: str = "") -> bool:
    """唤起已在运行的本程序主窗口（单实例被二次双击启动时用）。

    枚举顶层窗口，找标题以 ``title_prefix`` 开头、类名不是 ``exclude_class`` 的那个；
    恢复显示并置前。找不到或失败返回 False，绝不抛异常（新实例本来就要退出）。
    """
    found: list[int] = []

    def _pred(hwnd: int) -> bool:
        if not hwnd or not user32.IsWindow(H(hwnd)):
            return False
        if not window_title(hwnd).startswith(title_prefix):
            return False
        if exclude_class and class_name(hwnd) == exclude_class:
            return False
        found.append(hwnd)
        return False

    enum_top_windows(_pred)
    if not found:
        return False
    target = found[0]
    try:
        user32.ShowWindow(H(target), SW_RESTORE)
        if not user32.IsWindowVisible(H(target)):
            user32.ShowWindow(H(target), SW_SHOW)
        fg = int(user32.GetForegroundWindow() or 0)
        target_thread = int(user32.GetWindowThreadProcessId(H(target), None) or 0)
        fg_thread = int(user32.GetWindowThreadProcessId(H(fg), None) or 0) if fg else 0
        attached = False
        if target_thread and fg_thread and target_thread != fg_thread:
            attached = bool(user32.AttachThreadInput(fg_thread, target_thread, True))
        try:
            user32.SetForegroundWindow(H(target))
        finally:
            if attached:
                user32.AttachThreadInput(fg_thread, target_thread, False)
        return True
    except (OSError, ValueError, AttributeError):
        return False


_INPUT_MESSAGES = {WM_KEYDOWN: "key", WM_SYSKEYDOWN: "key", WM_MOUSEMOVE: "mouse",
                   WM_LBUTTONDOWN: "mouse", WM_LBUTTONUP: "mouse",
                   WM_RBUTTONDOWN: "mouse", WM_RBUTTONUP: "mouse",
                   WM_MBUTTONDOWN: "mouse", WM_MBUTTONUP: "mouse",
                   WM_MOUSEWHEEL: "mouse", WM_MOUSEHWHEEL: "mouse"}


def pump_messages(hwnd: int, wake_ms: int = 50) -> list[str]:
    """处理该线程的消息，返回这段时间收到的输入类别（"mouse"/"key"/"close"）。

    不调用 GetMessage（那会一直阻塞到有消息），每 wake_ms 醒一次；收到输入立即返回，
    让上层尽快决定是否退出屏保。窗口不存在时直接返回空列表。
    """
    events: list[str] = []
    if not hwnd:
        return events
    deadline = time.monotonic() + max(0, int(wake_ms)) / 1000.0
    msg = wintypes.MSG()
    try:
        while True:
            if user32.PeekMessageW(ctypes.byref(msg), H(hwnd), 0, 0, PM_REMOVE):
                kind = _INPUT_MESSAGES.get(int(msg.message))
                if kind:
                    events.append(kind)
                if int(msg.message) == WM_CLOSE:
                    events.append("close")
                user32.TranslateMessage(ctypes.byref(msg))
                user32.DispatchMessageW(ctypes.byref(msg))
                if events:
                    break                    # 有输入/关闭：尽快交还控制权
                continue
            if time.monotonic() >= deadline:
                break
            time.sleep(0.005)
    except (OSError, ValueError, AttributeError):
        pass
    return events
