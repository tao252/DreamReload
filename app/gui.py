# v1.1.0
"""gui —— tkinter 主窗口：拖放/选择视频、帧率滑杆、音量、循环/静音/全屏开关、应用与停止。

对外接口：
    MainWindow(player, config, logger, on_quit)
        .run() -> None             # 必须主线程调用（内部跑 mainloop）
        .show() / .pick_file()     # 托盘线程调用，内部已切回主线程
        .set_status(text) / .warn(text) / .set_fullscreen_hold(bool)
        .shutdown() -> None

拖放依赖 tkinterdnd2（可选）：装了能直接把文件拖进窗口，没装就退化成「点虚线框
选文件」，两种情况都能用，绝不因为缺包启动失败。关窗口 = 有托盘就 withdraw()
收进托盘，没装托盘包就 iconify() 最小化到任务栏，进程和播放都不停。

v1.1.0 新增：音量滑杆（0–100）、静音开关真正生效、全屏自动暂停勾选框。
"""

from __future__ import annotations

import logging
import os
import threading
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
from typing import Callable, Optional

from . import (APP_NAME, AUTHOR, COPYRIGHT, FEEDBACK_EMAIL, REPO_URL, SUMMARY,
               __version__)
from . import config as cfg_mod
from .probe import probe

WIDTH, HEIGHT = 540, 400
PAD = 14
DROP_W, DROP_H = WIDTH - 2 * PAD, 88
FONT = ("Microsoft YaHei UI", 10)
FILE_TYPES = [("视频文件", "*.mp4 *.m4v *.mov *.mkv *.webm *.wmv *.asf *.m2v *.mpg "
               "*.mpeg *.m1v *.ts *.flv *.avi"), ("所有文件", "*.*")]

try:                                     # 可选依赖，缺了就退化成点击选择
    from tkinterdnd2 import DND_FILES, TkinterDnD
    DND_AVAILABLE = True
except Exception:                        # noqa: BLE001 - tcl 库加载失败也算不可用
    DND_FILES = TkinterDnD = None
    DND_AVAILABLE = False


class MainWindow:
    def __init__(self, player, config: cfg_mod.Config, logger: Optional[logging.Logger],
                 on_quit: Callable[[], None]) -> None:
        self.player = player
        self.config = config
        self.log = (logger or logging.getLogger("dr")).getChild("gui")
        self.on_quit = on_quit
        self.notifier: Optional[Callable[[str, str], None]] = None   # main.py 注入 tray.notify
        self.tray_available = True            # main.py 按 Tray.available 改写
        self._use_dnd = DND_AVAILABLE
        self._quitting = False
        self._fullscreen = False              # 全屏自动暂停是否正在生效（状态行显示用）
        self.root = self._make_root()
        self.root.title(f"{APP_NAME} v{__version__} —— 把视频变成桌面壁纸")
        self.root.geometry(f"{WIDTH}x{HEIGHT}")
        self.root.resizable(False, False)
        self.root.configure(bg="#f4f5f7")
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self._build()
        self._sync()

    # --- 构建 ---------------------------------------------------------------
    def _make_root(self):
        if self._use_dnd:
            try:
                return TkinterDnD.Tk()
            except Exception:            # noqa: BLE001
                self.log.warning("tkinterdnd2 初始化失败，降级为点击选择文件")
                self._use_dnd = False
        return tk.Tk()

    def _build(self) -> None:
        self.drop = tk.Canvas(self.root, width=DROP_W, height=DROP_H, bg="#fbfcfd",
                              highlightthickness=0)
        self.drop.pack(padx=PAD, pady=(PAD, 8))
        self.drop.create_rectangle(2, 2, DROP_W - 2, DROP_H - 2, outline="#9aa3b2",
                                   dash=(6, 4))
        self.drop.create_text(DROP_W // 2, DROP_H // 2 - 12, text="拖入视频，或点击选择",
                              fill="#3d4450", font=("Microsoft YaHei UI", 12, "bold"))
        self.drop.create_text(DROP_W // 2, DROP_H // 2 + 14, fill="#7b8494", font=FONT,
                              text="支持 MP4/H.264 · DreamScene .m2v 裸流 · .wmv" if self._use_dnd
                                   else "未装 tkinterdnd2，点此选择文件（支持格式同上）")
        self.drop.bind("<Button-1>", lambda _e: self.pick_file())

        self.info_var = tk.StringVar(value="未选择文件")
        tk.Label(self.root, textvariable=self.info_var, bg="#f4f5f7", fg="#3d4450",
                 anchor="w", justify="left", wraplength=WIDTH - 2 * PAD, font=FONT)\
            .pack(fill="x", padx=PAD, pady=2)

        row = tk.Frame(self.root, bg="#f4f5f7")
        row.pack(fill="x", padx=PAD, pady=2)
        tk.Label(row, text="帧率", bg="#f4f5f7", font=FONT).pack(side="left")
        self.fps_scale = tk.Scale(row, from_=cfg_mod.FPS_MIN, to=cfg_mod.FPS_MAX,
                                  orient="horizontal", length=230, showvalue=False,
                                  command=self._on_fps, bg="#f4f5f7",
                                  troughcolor="#dfe3ea", highlightthickness=0)
        self.fps_scale.pack(side="left", padx=8)
        self.fps_label = tk.Label(row, bg="#f4f5f7", width=7, anchor="w", font=FONT)
        self.fps_label.pack(side="left")

        vol = tk.Frame(self.root, bg="#f4f5f7")
        vol.pack(fill="x", padx=PAD, pady=2)
        tk.Label(vol, text="音量", bg="#f4f5f7", font=FONT).pack(side="left")
        self.volume_scale = tk.Scale(vol, from_=0, to=100, orient="horizontal", length=230,
                                     showvalue=False, command=self._on_volume,
                                     bg="#f4f5f7", troughcolor="#dfe3ea",
                                     highlightthickness=0)
        self.volume_scale.pack(side="left", padx=8)
        self.volume_label = tk.Label(vol, bg="#f4f5f7", width=7, anchor="w", font=FONT)
        self.volume_label.pack(side="left")

        opts = tk.Frame(self.root, bg="#f4f5f7")
        opts.pack(fill="x", padx=PAD, pady=2)
        self.loop_var = tk.BooleanVar()
        self.mute_var = tk.BooleanVar()
        self.fs_var = tk.BooleanVar()
        for text, var in (("循环播放", self.loop_var), ("静音", self.mute_var),
                          ("全屏时自动暂停贴图", self.fs_var)):
            tk.Checkbutton(opts, text=text, variable=var, command=self._on_options,
                           bg="#f4f5f7", activebackground="#f4f5f7", font=FONT)\
                .pack(side="left")

        self.warn_var = tk.StringVar(value="")
        tk.Label(self.root, textvariable=self.warn_var, fg="#b00020", bg="#f4f5f7",
                 wraplength=WIDTH - 2 * PAD, justify="left", anchor="w",
                 font=("Microsoft YaHei UI", 9)).pack(fill="x", padx=PAD, pady=1)

        btns = tk.Frame(self.root, bg="#f4f5f7")
        btns.pack(fill="x", padx=PAD, pady=6)
        ttk.Button(btns, text="应用", width=10, command=self._on_apply).pack(side="left")
        ttk.Button(btns, text="停止", width=10, command=self._on_stop).pack(side="left", padx=8)
        self.status_var = tk.StringVar(value="就绪")
        tk.Label(btns, textvariable=self.status_var, fg="#4a5160", bg="#f4f5f7", anchor="w",
                 font=("Microsoft YaHei UI", 9)).pack(side="left", fill="x", expand=True)
        ttk.Button(btns, text="关于", width=6, command=self.about).pack(side="right")

        if self._use_dnd:
            for widget in (self.root, self.drop):
                try:
                    widget.drop_target_register(DND_FILES)
                    widget.dnd_bind("<<Drop>>", self._on_drop)
                except Exception:        # noqa: BLE001
                    self.log.debug("拖放注册失败", exc_info=True)

    def _sync(self) -> None:
        if self.config.video_path:
            self.info_var.set(os.path.basename(self.config.video_path))
        self.fps_scale.set(self.config.fps)
        self.fps_label.config(text=f"{self.config.fps} fps")
        self.volume_scale.set(self.config.volume)
        self.volume_label.config(text=f"{self.config.volume}%")
        self.loop_var.set(self.config.loop)
        self.mute_var.set(self.config.mute)
        self.fs_var.set(self.config.auto_pause_fullscreen)
        self._sync_volume_state()

    def _sync_volume_state(self) -> None:
        """静音时音量滑杆置灰：免得用户拖了半天以为没反应。"""
        try:
            self.volume_scale.config(state="disabled" if self.mute_var.get() else "normal")
        except tk.TclError:
            pass

    # --- 主线程事件 ---------------------------------------------------------
    def _on_drop(self, event) -> None:
        path = self._parse_drop(event.data)
        if path:
            self._start(path)

    @staticmethod
    def _parse_drop(raw: str) -> str:
        """tkinterdnd2 可能一次传多个，形如 "{a b}.mp4 {c}.mp4"，只取第一个。"""
        text = (raw or "").strip()
        if text.startswith("{"):
            end = text.find("}")
            return text[1:end] if end > 0 else text.strip("{}")
        return text.split()[0] if text else ""

    def _on_fps(self, value: str) -> None:
        fps = cfg_mod.clamp_fps(value)
        self.fps_label.config(text=f"{fps} fps")
        self.player.set_fps(fps)              # 即时生效，运行中不重开解码器

    def _on_volume(self, value: str) -> None:
        volume = cfg_mod.clamp_volume(value)
        self.volume_label.config(text=f"{volume}%")
        self.player.set_volume(volume)        # 即时生效

    def _on_options(self) -> None:
        self.config.loop = bool(self.loop_var.get())
        self.config.mute = bool(self.mute_var.get())
        self.config.auto_pause_fullscreen = bool(self.fs_var.get())
        self._sync_volume_state()
        self.player.set_mute(self.config.mute)                    # 立刻生效
        self.player.set_auto_pause_fullscreen(self.config.auto_pause_fullscreen)
        self.config.save(cfg_mod.CONFIG_PATH)
        if self.player.state in ("playing", "paused"):
            self.set_status("静音/全屏选项已立即生效；循环开关在下次「应用」时生效")

    def _on_apply(self) -> None:
        if not self.config.video_path:
            self.pick_file()
        else:
            self._start(self.config.video_path, restart=True)

    def _on_stop(self) -> None:
        self.player.stop()
        self.config.video_path = ""        # 明确点了停止，下次启动就别自动续播了
        self._set_status("已停止，桌面交还系统")

    def _on_close(self) -> None:
        """关闭窗口不退出进程：有托盘就收进托盘，没托盘就最小化到任务栏。

        托盘不可用时若还 withdraw()，窗口会彻底消失、又没有图标能唤回来，
        而单实例锁又挡住再次启动 —— 只能去任务管理器杀进程（这是实测踩过的坑）。
        """
        if self.tray_available:
            self.root.withdraw()
            self.log.info("窗口已收进托盘")
            if self.notifier:
                self.notifier("DreamReload", "已最小化到托盘，壁纸继续播放")
            return
        self.root.iconify()
        self._set_status("未装 pystray/Pillow：已最小化到任务栏（进程和壁纸继续）")
        self.log.info("托盘不可用，窗口最小化到任务栏")

    # --- 供外部调用（自动切回主线程）---------------------------------------
    def run(self) -> None:
        self.root.mainloop()

    def show(self) -> None:
        self._post(self._show_now)

    def pick_file(self) -> None:
        self._post(self._ask_file)

    def set_status(self, text: str) -> None:
        self._post(lambda: self._set_status(text))

    def warn(self, text: str) -> None:
        self._post(lambda: self.warn_var.set(text))

    def set_fullscreen_hold(self, hold: bool) -> None:
        """全屏自动暂停生效时把状态行改成提示（不覆盖"播放中"以外的东西）。"""
        def apply() -> None:
            self._fullscreen = bool(hold)
            if hold:
                self._set_status("检测到全屏应用，已暂停贴图")
            elif self.player.state == "playing":
                self._set_status("播放中")
        self._post(apply)

    def window_handles(self) -> list[int]:
        """本程序全部顶层窗口句柄（全屏判定要把自己排除掉）。"""
        try:
            from . import win32            # 只为了拿 GW_OWNER 常量
            handles = [int(self.root.winfo_id())]
            try:
                frame = self.root.wm_frame()
                if frame:
                    handles.append(int(frame, 16) if isinstance(frame, str) else int(frame))
            except (tk.TclError, ValueError):
                pass
            while handles:
                owner = int(win32.user32.GetWindow(win32.wintypes.HWND(handles[-1]),
                                                   win32.GW_OWNER) or 0)
                if not owner:
                    break
                handles.append(owner)
            unique: list[int] = []
            for hwnd in handles:
                if hwnd and hwnd not in unique:
                    unique.append(hwnd)
            return unique
        except (tk.TclError, ValueError, OSError):
            return []

    def about(self) -> None:
        self._post(self._show_about)

    def shutdown(self) -> None:
        self._post(self._destroy)

    # --- 内部 ---------------------------------------------------------------
    def _post(self, fn) -> None:
        """跨线程操作 Tk：一律 after() 丢给主线程，后台线程直接摸控件会崩。"""
        try:
            self.root.after(0, fn)
        except (tk.TclError, RuntimeError):
            pass

    def _show_now(self) -> None:
        self.root.deiconify()
        self.root.lift()
        try:
            self.root.attributes("-topmost", True)
            self.root.after(120, lambda: self.root.attributes("-topmost", False))
        except tk.TclError:
            pass

    def _ask_file(self) -> None:
        initial = os.path.dirname(self.config.video_path) or str(cfg_mod.ROOT_DIR)
        path = filedialog.askopenfilename(title="选择视频文件", initialdir=initial,
                                          filetypes=FILE_TYPES)
        if path:
            self._start(os.path.normpath(path))

    def _start(self, path: str, restart: bool = False) -> None:
        if not cfg_mod.ffmpeg_available():
            msg = f"未找到 {cfg_mod.ffmpeg_path()}，请放入 ffmpeg 静态版后重试"
            self.warn_var.set("⚠ " + msg)
            self._set_status("无法播放：缺少 ffmpeg.exe")
            self.log.error(msg)
            if self.notifier:
                self.notifier("DreamReload", msg)
            return
        self.config.video_path = path
        self.info_var.set(os.path.basename(path))
        if self.player.current_path == path and not restart:
            self._set_status("已经是这个视频了")
            return
        if self.player.play(path):
            self._set_status("播放中")
            self._refresh_info(path)
        else:
            self._set_status(f"播放失败：{self.player.message}")
            messagebox.showwarning("DreamReload", self.player.message or "播放失败",
                                   parent=self.root)

    def _refresh_info(self, path: str) -> None:
        """探测放后台线程，避免卡住界面；结果再切回主线程写控件。"""
        def work() -> None:
            info = probe(path)
            text = f"{os.path.basename(path)}　{info.describe()}"
            self._post(lambda: self.info_var.set(text))
        threading.Thread(target=work, name="dr-probe", daemon=True).start()

    def _set_status(self, text: str) -> None:
        self.status_var.set(text[:120])

    def _show_about(self) -> None:
        messagebox.showinfo(
            f"关于 {APP_NAME}",
            f"{APP_NAME} v{__version__}\n{SUMMARY}\n\n"
            f"音频：默认静音，取消勾选「静音」即可出声，音量滑杆 0–100\n"
            f"全屏：勾选「全屏时自动暂停贴图」后，全屏游戏/视频时壁纸停止刷新\n"
            f"ffprobe：把 ffprobe.exe 放进 vendor\\ 才能看到分辨率/时长/音轨\n\n"
            f"作者：{AUTHOR}\n"
            f"GitHub：{REPO_URL}\n"
            f"问题反馈：{FEEDBACK_EMAIL}\n\n"
            f"MIT License · {COPYRIGHT}",
            parent=self.root)

    def _destroy(self) -> None:
        if self._quitting:
            return
        self._quitting = True
        try:
            self.root.quit()
            self.root.destroy()
        except tk.TclError:
            pass

