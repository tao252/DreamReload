# v1.2.1
"""gui —— tkinter 主窗口：双槽位（桌面壁纸 / 屏保素材）、帧率、音量、开关、应用与停止。

对外接口：
    MainWindow(player, config, logger, on_quit)
        .run() -> None             # 必须主线程调用（内部跑 mainloop）
        .show() / .pick_file()     # 托盘线程调用，内部已切回主线程
        .set_status(text) / .warn(text) / .set_fullscreen_hold(bool)
        .on_saver_toggle           # main.py 注入：勾/取消「启用屏保」后重新装配 Saver
        .shutdown() -> None

拖放依赖 tkinterdnd2（可选）：装了能直接把文件拖进窗口，没装就退化成「点虚线框
选文件」，两种情况都能用，绝不因为缺包启动失败。关窗口 = 有托盘就 withdraw()
收进托盘，没装托盘包就 iconify() 最小化到任务栏，进程和播放都不停。

v1.1.0：音量滑杆（0–100）、静音开关真正生效、全屏自动暂停勾选框。
v1.2.0：「启用屏保」勾选框 + 屏保参数只读摘要。
v1.2.1：两个素材槽——上方虚线框是桌面壁纸槽（原有），下面一行是屏保槽（可选，
留空 = 沿用桌面壁纸）。「应用」一次启用两个槽：只填了屏保槽时桌面保持待机。

三个已修 bug 的约束（不许回退）：
    B1 cursor_pos 由 win32.cursor_pos() 提供（屏保窗口线程靠它，别再漏实现）；
    B2 屏保输入判定在 saver.py（排空合成消息 + 宽限期 + 只认光标位移），这里不掺和；
    B3 底部按钮行必须「右先左后」打包（见 _build 末尾注释）。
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

WIDTH, HEIGHT = 540, 520
PAD = 14
DROP_W, DROP_H = WIDTH - 2 * PAD, 84
FONT = ("Microsoft YaHei UI", 10)
SMALL = ("Microsoft YaHei UI", 9)
FILE_TYPES = [("视频文件", "*.mp4 *.m4v *.mov *.mkv *.webm *.wmv *.asf *.m2v *.mpg "
               "*.mpeg *.m1v *.ts *.flv *.avi"), ("所有文件", "*.*")]

try:                                     # 可选依赖，缺了就退化成点击选择
    from tkinterdnd2 import DND_FILES, TkinterDnD
    DND_AVAILABLE = True
except Exception:                        # noqa: BLE001 - tcl 库加载失败也算不可用
    DND_FILES = TkinterDnD = None
    DND_AVAILABLE = False


def _file_name(path: str) -> str:
    return os.path.basename(path) if path else ""


class MainWindow:
    def __init__(self, player, config: cfg_mod.Config, logger: Optional[logging.Logger],
                 on_quit: Callable[[], None]) -> None:
        self.player = player
        self.config = config
        self.log = (logger or logging.getLogger("dr")).getChild("gui")
        self.on_quit = on_quit
        self.notifier: Optional[Callable[[str, str], None]] = None   # main.py 注入 tray.notify
        self.on_saver_toggle: Callable[[], None] = lambda: None      # main.py 注入：屏保开关
        self.saver = None                     # main.py 注入：屏保状态机（可选）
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
        tk.Label(self.root, text="桌面壁纸素材", bg="#f4f5f7", fg="#3d4450",
                 anchor="w", font=("Microsoft YaHei UI", 10, "bold"))\
            .pack(fill="x", padx=PAD, pady=(PAD, 0))
        self.drop = tk.Canvas(self.root, width=DROP_W, height=DROP_H, bg="#fbfcfd",
                              highlightthickness=0)
        self.drop.pack(padx=PAD, pady=(4, 4))
        self._drop_rect = self.drop.create_rectangle(2, 2, DROP_W - 2, DROP_H - 2,
                                                     outline="#9aa3b2", dash=(6, 4))
        self._drop_title = self.drop.create_text(
            DROP_W // 2, DROP_H // 2 - 12, text="拖入桌面壁纸视频，或点击选择",
            fill="#3d4450", font=("Microsoft YaHei UI", 12, "bold"))
        self._drop_hint = self.drop.create_text(
            DROP_W // 2, DROP_H // 2 + 14, fill="#7b8494", font=FONT,
            text="支持 MP4/H.264 · DreamScene .m2v 裸流 · .wmv" if self._use_dnd
               else "未装 tkinterdnd2，点此选择文件（支持格式同上）")
        self.drop.bind("<Button-1>", lambda _e: self.pick_file())

        self.info_var = tk.StringVar(value="未选择文件")
        tk.Label(self.root, textvariable=self.info_var, bg="#f4f5f7", fg="#3d4450",
                 anchor="w", justify="left", wraplength=WIDTH - 2 * PAD, font=FONT)\
            .pack(fill="x", padx=PAD, pady=2)

        saver_head = tk.Frame(self.root, bg="#f4f5f7")
        saver_head.pack(fill="x", padx=PAD, pady=(8, 0))
        tk.Label(saver_head, text="屏保素材（可选，留空沿用桌面壁纸）", bg="#f4f5f7",
                 fg="#3d4450", anchor="w", font=("Microsoft YaHei UI", 10, "bold"))\
            .pack(side="left")
        ttk.Button(saver_head, text="清空", width=6,
                   command=self._clear_saver_slot).pack(side="right")
        self.saver_drop = tk.Canvas(self.root, width=DROP_W, height=DROP_H,
                                    bg="#fbfcfd", highlightthickness=0)
        self.saver_drop.pack(padx=PAD, pady=(4, 4))
        self._saver_rect = self.saver_drop.create_rectangle(
            2, 2, DROP_W - 3, DROP_H - 3, outline="#9aa3b2", dash=(4, 3))
        self._saver_drop_title = self.saver_drop.create_text(
            DROP_W // 2, DROP_H // 2 - 12, text="拖入屏保视频，或点击选择",
            fill="#3d4450", font=("Microsoft YaHei UI", 12, "bold"))
        self._saver_drop_hint = self.saver_drop.create_text(
            DROP_W // 2, DROP_H // 2 + 14, fill="#7b8494", font=FONT,
            text="留空：空闲屏保沿用桌面壁纸")
        self.saver_drop.bind("<Button-1>", lambda _e: self.pick_saver_file())
        # 虚线框/文字跟着画布实际宽度走
        self.saver_drop.bind("<Configure>", self._on_saver_resize)
        self.saver_info_var = tk.StringVar(value="")
        tk.Label(self.root, textvariable=self.saver_info_var, bg="#f4f5f7", fg="#4a5160",
                 anchor="w", justify="left", wraplength=WIDTH - 2 * PAD, font=SMALL)\
            .pack(fill="x", padx=PAD, pady=(0, 2))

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
        self.saver_var = tk.BooleanVar()
        for text, var in (("循环播放", self.loop_var), ("静音", self.mute_var),
                          ("全屏时自动暂停贴图", self.fs_var), ("启用屏保", self.saver_var)):
            tk.Checkbutton(opts, text=text, variable=var, command=self._on_options,
                           bg="#f4f5f7", activebackground="#f4f5f7", font=FONT)\
                .pack(side="left")

        # v1.2.0：屏保参数只读摘要（详细数值落在 config.ini 的 [saver] 段）
        self.saver_var_text = tk.StringVar(value="")
        tk.Label(self.root, textvariable=self.saver_var_text, bg="#f4f5f7", fg="#7b8494",
                 anchor="w", justify="left", wraplength=WIDTH - 2 * PAD,
                 font=SMALL).pack(fill="x", padx=PAD, pady=0)

        self.warn_var = tk.StringVar(value="")
        tk.Label(self.root, textvariable=self.warn_var, fg="#b00020", bg="#f4f5f7",
                 wraplength=WIDTH - 2 * PAD, justify="left", anchor="w",
                 font=SMALL).pack(fill="x", padx=PAD, pady=1)

        btns = tk.Frame(self.root, bg="#f4f5f7")
        btns.pack(fill="x", padx=PAD, pady=6)
        # B3：先把右侧「关于」占住位置，再排左侧可伸缩的状态标签；否则 expand 的标签会
        # 先吃掉整行宽度，把「关于」挤到窗口外（勾选框全开、状态文字变长时复现）。
        ttk.Button(btns, text="关于", width=6, command=self.about).pack(side="right")
        ttk.Button(btns, text="应用", width=10, command=self._on_apply).pack(side="left")
        ttk.Button(btns, text="停止", width=10, command=self._on_stop).pack(side="left", padx=8)
        self.status_var = tk.StringVar(value="就绪")
        tk.Label(btns, textvariable=self.status_var, fg="#4a5160", bg="#f4f5f7", anchor="w",
                 font=SMALL).pack(side="left", fill="x", expand=True)

        if self._use_dnd:
            for widget in (self.root, self.drop):
                try:
                    widget.drop_target_register(DND_FILES)
                    widget.dnd_bind("<<Drop>>", self._on_drop)
                except Exception:        # noqa: BLE001
                    self.log.debug("桌面槽拖放注册失败", exc_info=True)
            try:
                self.saver_drop.drop_target_register(DND_FILES)
                self.saver_drop.dnd_bind("<<Drop>>", self._on_saver_drop)
            except Exception:            # noqa: BLE001
                self.log.debug("屏保槽拖放注册失败", exc_info=True)

    def _on_saver_resize(self, event) -> None:
        """屏保槽画布宽度变化：虚线框和提示文字重新居中（否则窄窗口下会被裁）。"""
        try:
            width = max(80, int(event.width))
            height = max(20, int(event.height))
            self.saver_drop.coords(self._saver_rect, 1, 1, width - 1, height - 3)
            self.saver_drop.coords(self._saver_drop_title, width // 2, height // 2 - 12)
            self.saver_drop.coords(self._saver_drop_hint, width // 2, height // 2 + 14)
        except (tk.TclError, AttributeError):
            pass

    def _sync(self) -> None:
        self.info_var.set(_file_name(self.config.video_path) or "未选择文件")
        self.fps_scale.set(self.config.fps)
        self.fps_label.config(text=f"{self.config.fps} fps")
        self.volume_scale.set(self.config.volume)
        self.volume_label.config(text=f"{self.config.volume}%")
        self.loop_var.set(self.config.loop)
        self.mute_var.set(self.config.mute)
        self.fs_var.set(self.config.auto_pause_fullscreen)
        self.saver_var.set(self.config.saver_enabled)
        self._sync_volume_state()
        self._sync_saver_slot()
        self._sync_saver_text()

    def _sync_saver_slot(self) -> None:
        """屏保槽大框：有独立素材显示文件名，空着灰显"沿用桌面壁纸"。"""
        path = self.config.saver_path
        if path:
            self.saver_drop.itemconfigure(self._saver_drop_title,
                                          text=_file_name(path), fill="#3d4450")
            self.saver_drop.itemconfigure(self._saver_drop_hint,
                                          text=f"屏保素材：{path}", fill="#7b8494")
            self.saver_info_var.set(f"屏保槽：{path}")
        else:
            self.saver_drop.itemconfigure(self._saver_drop_title,
                                          text="拖入屏保视频，或点击选择",
                                          fill="#3d4450")
            self.saver_drop.itemconfigure(self._saver_drop_hint,
                                          text="留空：空闲屏保沿用桌面壁纸",
                                          fill="#7b8494")
            self.saver_info_var.set("屏保槽为空，空闲进屏保时沿用桌面壁纸")

    def _sync_saver_text(self) -> None:
        """屏保摘要：等待/帧率曲线 + 屏保槽当前是独立素材还是沿用桌面。"""
        mins = max(1, int(round(cfg_mod.clamp_idle(self.config.saver_idle_seconds) / 60)))
        start = cfg_mod.clamp_saver_fps(self.config.saver_start_fps)
        floor = cfg_mod.clamp_saver_fps(self.config.saver_floor_fps)
        after = cfg_mod.clamp_seconds(self.config.saver_downshift_sec)
        hours = after / 3600.0
        material = "独立屏保片" if self.config.saver_path else "沿用桌面壁纸"
        self.saver_var_text.set(
            f"屏保：素材 {material} · 空闲 {mins} 分钟后全屏 · 开始 {start} fps · "
            f"{hours:.1f} 小时后降到 {floor} fps · 动鼠标/按键盘即退出")

    def _sync_volume_state(self) -> None:
        """静音时音量滑杆置灰：免得用户拖了半天以为没反应。"""
        try:
            self.volume_scale.config(state="disabled" if self.mute_var.get() else "normal")
        except tk.TclError:
            pass

    def _sync_slots_status(self) -> None:
        """状态行显示两个槽的状态（托盘刷新时也会走到这里）。"""
        try:
            desk, shr = self.player.slots()
        except Exception:                    # noqa: BLE001
            return
        if self.player.state in ("playing", "paused", "idle"):
            self.status_var.set(f"桌面：{desk} · 屏保：{shr}"[:120])

    # --- 主线程事件 ---------------------------------------------------------
    def _on_drop(self, event) -> None:
        path = self._parse_drop(event.data)
        if path:
            self._start(path)

    def _on_saver_drop(self, event) -> None:
        path = self._parse_drop(event.data)
        if path:
            self._set_saver_slot(path)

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
        saver_changed = bool(self.saver_var.get()) != bool(self.config.saver_enabled)
        self.config.saver_enabled = bool(self.saver_var.get())
        self._sync_volume_state()
        self._sync_saver_text()
        self.player.set_mute(self.config.mute)                    # 立刻生效
        self.player.set_auto_pause_fullscreen(self.config.auto_pause_fullscreen)
        self.config.save(cfg_mod.CONFIG_PATH)
        if saver_changed:
            self.on_saver_toggle()      # main.py 注入：让 Saver 重新装配（起/停巡检）
            self.set_status("屏保已启用" if self.config.saver_enabled else "屏保已关闭")
            return
        if self.player.state in ("playing", "paused"):
            self.set_status("静音/全屏选项已立即生效；循环开关在下次「应用」时生效")

    def _on_apply(self) -> None:
        """启用两个槽：有桌面片就播桌面；只有屏保片就只把屏保槽准备好。"""
        if not self.config.video_path and not self.config.saver_path:
            self.pick_file()
            return
        saver = getattr(self, "saver", None)
        if saver is not None and getattr(saver, "active", False):
            saver.begin("重新应用")
        if self.config.video_path:
            ok = self._start(self.config.video_path, restart=True, quiet=True)
        else:
            ok = self.player.play("")
            self._set_status("桌面槽为空：保持待机，空闲后播屏保素材")
        if ok:
            self._sync_slots_status()
            self._sync_saver_text()
            self._refresh_saver_info()

    def _on_stop(self) -> None:
        saver = getattr(self, "saver", None)                 # v1.2.0：屏保中先退屏保
        if saver is not None and getattr(saver, "active", False):
            saver.begin("已点停止")
        self.player.stop()
        self.config.video_path = ""        # 明确点了停止，下次启动就别自动续播了
        self._set_status("已停止，桌面交还系统")

    def _clear_saver_slot(self) -> None:
        """清空屏保槽 → 回到"沿用桌面壁纸"。"""
        self._set_saver_slot("")

    def _set_saver_slot(self, path: str) -> None:
        """写入屏保槽（空串 = 清空）。不自动开播，等「应用」。"""
        path = cfg_mod.normalize_path(path)
        if path and not os.path.isfile(path):
            messagebox.showwarning("DreamReload", "屏保素材不存在或已被移走",
                                   parent=self.root)
            return
        self.config.saver_path = path
        self.config.save(cfg_mod.CONFIG_PATH)
        self._sync_saver_slot()
        self._sync_saver_text()
        if path:
            self._refresh_saver_info()
            self._set_status("已选好屏保素材；点「应用」启用")
        else:
            self.saver_info_var.set("屏保槽为空，空闲进屏保时沿用桌面壁纸")
            self._set_status("屏保槽已清空：空闲屏保沿用桌面壁纸")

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

    def pick_saver_file(self) -> None:
        """托盘 / 屏保槽按钮用：只改屏保槽，不动桌面槽。"""
        self._post(self._ask_saver_file)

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
            else:
                self._sync_slots_status()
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

    def _ask_file(self, initial: str = "") -> None:
        start_dir = os.path.dirname(initial or self.config.video_path) or str(cfg_mod.ROOT_DIR)
        path = filedialog.askopenfilename(title="选择桌面壁纸视频", initialdir=start_dir,
                                          filetypes=FILE_TYPES, parent=self.root)
        if path:
            self._start(os.path.normpath(path))

    def _ask_saver_file(self) -> None:
        start_dir = os.path.dirname(self.config.saver_path or self.config.video_path) \
            or str(cfg_mod.ROOT_DIR)
        path = filedialog.askopenfilename(title="选择屏保视频（清空则沿用桌面壁纸）",
                                          initialdir=start_dir, filetypes=FILE_TYPES,
                                          parent=self.root)
        if path:
            self._set_saver_slot(os.path.normpath(path))

    def _start(self, path: str, restart: bool = False, quiet: bool = False) -> bool:
        """桌面槽开始播放。返回是否成功（quiet=True 时不弹提示框，给「应用」用）。"""
        saver = getattr(self, "saver", None)                 # v1.2.0：换片时先退屏保
        if saver is not None and getattr(saver, "active", False):
            saver.begin("换片")
        norm = cfg_mod.normalize_path(path)
        if not norm:
            msg = "视频文件不存在或已被移走"
            self.warn_var.set("⚠ " + msg)
            self._set_status(msg)
            return False
        if not cfg_mod.ffmpeg_available():
            msg = f"未找到 {cfg_mod.ffmpeg_path()}，请放入 ffmpeg 静态版后重试"
            self.warn_var.set("⚠ " + msg)
            self._set_status("无法播放：缺少 ffmpeg.exe")
            self.log.error(msg)
            if self.notifier:
                self.notifier("DreamReload", msg)
            return False
        self.config.video_path = norm
        self.info_var.set(_file_name(norm))
        if self.player.current_path == norm and not restart:
            self._set_status("已经是这个视频了")
            return True
        if self.player.play(norm):
            self._refresh_info(norm)
            self._set_status("播放中")
            self._sync_slots_status()
            return True
        self._set_status(f"播放失败：{self.player.message}")
        if not quiet:
            messagebox.showwarning("DreamReload", self.player.message or "播放失败",
                                   parent=self.root)
        return False

    def _refresh_info(self, path: str) -> None:
        """探测放后台线程，避免卡住界面；结果再切回主线程写控件。"""
        def work() -> None:
            info = probe(path)
            text = f"{_file_name(path)}　{info.describe()}"
            self._post(lambda: self.info_var.set(text))
        threading.Thread(target=work, name="dr-probe", daemon=True).start()

    def _refresh_saver_info(self) -> None:
        """屏保槽的信息行也带探测摘要（异步，不卡界面）。"""
        path = self.config.saver_path
        if not path:
            return

        def work() -> None:
            info = probe(path)
            text = f"屏保槽：{_file_name(path)}　{info.describe()}"
            self._post(lambda: self.saver_info_var.set(text))
        threading.Thread(target=work, name="dr-probe-saver", daemon=True).start()

    def _set_status(self, text: str) -> None:
        self.status_var.set(text[:120])

    def _show_about(self) -> None:
        messagebox.showinfo(
            f"关于 {APP_NAME}",
            f"{APP_NAME} v{__version__}\n{SUMMARY}\n\n"
            f"素材：两行各管一个视频——桌面壁纸 / 屏保；屏保留空则沿用桌面壁纸\n"
            f"音频：默认静音，取消勾选「静音」即可出声，音量滑杆 0–100\n"
            f"全屏：勾选「全屏时自动暂停贴图」后，全屏游戏/视频时壁纸停止刷新\n"
            f"屏保：勾选「启用屏保」后，空闲到设定时间自动全屏播放，动鼠标/按键盘即退出；\n"
            f"　　　帧率曲线与等待时间在 config.ini 的 [saver] 段调整（默认 24→6fps）\n"
            f"ffprobe：不放也能显示分辨率/时长/音轨（用 ffmpeg -i 读文件头）\n\n"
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
