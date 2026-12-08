# v1.2.2
"""DreamReload v1.2.2 —— 把视频当桌面壁纸循环播放，支持音轨、空闲屏保与双素材槽。

模块划分（依赖只能自上而下，不许反向 import）：
    win32    ctypes 声明与封装，无业务逻辑
    config   配置数据类 + ini 读写 + 项目路径常量
    logger   日志初始化
    probe    ffprobe 媒体探测（ffprobe 缺失用 ffmpeg -i 头兜底，不阻塞播放）
    decoder  ffmpeg 子进程解码 → BGRA 缓冲池（readinto 零拷贝）
    audio    第二条 ffmpeg 读音轨 → waveOut 出声（失败只降级为无声）
    renderer WorkerW 查找 + SetDIBitsToDevice 上屏（可切到屏保全屏窗口）
    player   播放线程：取帧 → 渲染 → 节流 → 循环（音频对齐、全屏自动暂停、屏保帧率曲线、双槽切换）
    saver    空闲屏保状态机：GetLastInputInfo 巡检 + 全屏窗口 + 降频
    tray     托盘（pystray + Pillow，可选）
    gui      tkinter 主窗口（双槽位：桌面壁纸 / 屏保素材；tkinterdnd2 拖放，可选）

核心播放链路只用标准库 + ctypes + vendor\\ffmpeg.exe，零第三方依赖。
"""

__version__ = "1.2.2"
APP_NAME = "DreamReload"
AUTHOR = "tao252"
FEEDBACK_EMAIL = "77070689@qq.com"
REPO_URL = "https://github.com/tao252/DreamReload"
COPYRIGHT = "Copyright (c) 2026 tao252"
SUMMARY = ("把视频当桌面壁纸循环播放（MP4 / DreamScene .m2v / .wmv），"
           "支持音频播放、空闲屏保，以及桌面/屏保双素材槽")
# 提醒用户自己补 ffprobe 的一句话（界面提示与 README 用同一份文案）
README_HINT = "把 ffprobe.exe 放进 vendor\\ 目录，即可在界面上看到分辨率/时长/是否有音轨"
