"""DreamReload v1.0.0 —— 把视频当桌面壁纸循环播放。

模块划分（依赖只能自上而下，不许反向 import）：
    win32    ctypes 声明与封装，无业务逻辑
    config   配置数据类 + ini 读写 + 项目路径常量
    logger   日志初始化
    probe    ffprobe 媒体探测（ffprobe 缺失不阻塞播放）
    decoder  ffmpeg 子进程解码 → BGRA 三缓冲池（readinto 零拷贝）
    renderer WorkerW 查找 + SetDIBitsToDevice 上屏
    player   播放线程：取帧 → 渲染 → 节流 → 循环
    tray     托盘（pystray + Pillow，可选）
    gui      tkinter 主窗口（tkinterdnd2 拖放，可选）

核心播放链路只用标准库 + ctypes + vendor\\ffmpeg.exe，零第三方依赖。
"""

__version__ = "1.0.0"
APP_NAME = "DreamReload"
AUTHOR = "tao252"
FEEDBACK_EMAIL = "77070689@qq.com"
REPO_URL = "https://github.com/tao252/DreamReload"
COPYRIGHT = "Copyright (c) 2026 tao252"
SUMMARY = "把视频当桌面壁纸循环播放（MP4 / DreamScene .m2v / .wmv）"
