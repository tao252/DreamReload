# DreamReload v1.0.0

把视频当桌面壁纸循环播放的轻量工具。丢一个视频进去，它就铺满整个虚拟桌面循环播放——
画面直接画在资源管理器自己的壁纸窗口（WorkerW）上，所以不占额外窗口、不挡鼠标、
不用独显，CPU 软解 + GDI 拷贝就够。

支持 Vista DreamScene 时代留下的 `.m2v` 裸 MPEG-2 流和 `.wmv` 原片，也支持现在的
MP4/H.264。老素材不用转码，直接拖进来就能用。

仓库：<https://github.com/tao252/DreamReload> ｜ 问题反馈：77070689@qq.com

## 它是怎么跑起来的

```
视频文件 → vendor\ffmpeg.exe（子进程，rawvideo/bgra 管道）
         → 预分配缓冲池（readinto 零拷贝，队列满就堵住 ffmpeg —— 背压）
         → 播放线程（perf_counter 节流，默认 24 fps）→ SetDIBitsToDevice（1:1 直接上屏）
         → 自愈线程（每 0.12 秒采点比对，桌面被系统重绘就原样补回最近一帧）
```

WorkerW 上的像素不是永久贴纸：切主题、刷新桌面、壁纸幻灯片换图、explorer 重建
WorkerW，都会让它退回原壁纸。自愈线程拿最近画上去的那一帧去补，所以不会出现
「视频变回默认壁纸、过一两秒再变回来」的闪跳。

核心播放链路**零第三方依赖**：只用 Python 标准库 + `ctypes` + `vendor\ffmpeg.exe`。
`pystray` / `Pillow` 只服务托盘图标，`tkinterdnd2` 只服务拖放，三个都装不上也能正常播放
（关窗口改成最小化，不会把自己藏死）。

## 实测性能（A8-7650 老平台，1920×1080）

| 素材 | 解码帧率上限 | 实际播放 |
| --- | --- | --- |
| 1080p 30fps H.264 MP4 | 34.5 fps | 稳定 24 fps |
| 1080p **60fps** H.264 MP4 | ~23 fps | 22–23 fps（60 帧源要解 2.5 倍的帧） |
| 720p MPEG-2 裸流 `.m2v` | 41 fps | 稳定 24 fps |
| `.wmv`（vc1/wmv2） | 41 fps | 稳定 24 fps |

24 fps 播放时任务管理器里约 `ffmpeg 0.9 核 + python 0.6 核`（四核机约 35%），
GPU 占用为 0。想让老机器更凉快，用 720p 素材，或者把帧率滑到 15–18。

## 环境要求

- Windows 10 / 11（x64）
- Python 3.10+（开发与实测环境为 3.14.5，无需任何 3.14 上没有轮子的包）
- `vendor\ffmpeg.exe`（见下方「获取 ffmpeg」）

## 支持格式

| 格式 | 扩展名 | 说明 |
| --- | --- | --- |
| MP4 / H.264 | `.mp4` `.m4v` `.mov` | 最常见，直接播放 |
| Matroska | `.mkv` `.webm` | 解码由 ffmpeg 负责，无需系统装解码器 |
| DreamScene 裸流 | `.m2v` `.m1v` `.mpg` `.mpeg` `.ts` | 裸 MPEG-2，无容器头；自动改用「进程结束即重开」实现循环 |
| DreamScene 原片 | `.wmv` `.asf` | Vista 官方 DreamScene 素材格式 |
| 其他 | `.flv` `.avi` | ffmpeg 能解就能播，但未逐一实测 |

音频一律不解码（固定静音），`-an` 在命令行层面就砍掉了。

## 获取 ffmpeg

需要 ffmpeg 的 **Windows 静态构建版**，只要 `ffmpeg.exe`（`ffprobe.exe` 可选，用于
在主窗口显示分辨率/时长等信息；没有它照样能播，只是启动时日志里会有一行警告）。

1. BtbN 构建（推荐）：<https://github.com/BtbN/FFmpeg-Builds/releases> →
   下载 `ffmpeg-master-latest-win64-gpl.zip`
2. 或 gyan.dev：<https://www.gyan.dev/ffmpeg/builds/> →
   下载 `ffmpeg-release-essentials.zip`

解压后把 `bin\ffmpeg.exe`（以及可选的 `bin\ffprobe.exe`）放进本项目的 `vendor\` 目录：

```
DreamReload\
└─ vendor\
   ├─ ffmpeg.exe     ← 必须
   └─ ffprobe.exe    ← 可选
```

程序**不会自动联网下载**任何东西。缺 `ffmpeg.exe` 时启动会给出明确提示
（托盘气泡 + 主窗口红字），不会静默失败。

> 实测可用：ffmpeg 9.0.2 essentials build（含 h264 / mpeg2video / vc1 解码器），
> 100 MB 左右，放进 `vendor\` 即可。

## 安装依赖（可选）

```bat
python -m pip install -r requirements.txt
```

- 装了 `pystray` + `Pillow` → 有系统托盘
- 只装 `tkinterdnd2` → 支持把文件直接拖进窗口；没装就点虚线框选文件
- 全都不装 → 仍然可以播放，关窗口会最小化到任务栏

## 运行

```bat
python main.py
```

1. 主窗口出现 → 拖入或选一个视频 → 桌面立刻开始循环播放
2. 帧率滑杆 15–30，默认 24，**拖动即时生效**，不用重新应用
3. 关窗口 = 收进托盘（进程和播放都不停），托盘菜单：`暂停/继续`、`更换壁纸…`、
   `显示窗口`、`关于 DreamReload`、`退出`
4. 配置写在 `config.ini`，下次启动自动续播上次的壁纸；点「停止」会清掉记录，
   下次启动不再自动播
5. 日志在 `logs\dreamreload.log`（1MB × 3 滚动），每 60 秒一行实际帧率与丢帧统计
6. 停止播放或退出时，会把原来的静态壁纸还原

> 单实例：已在运行时再开一个会直接退出，不会打架。
> 暂停时 ffmpeg 也会被背压卡住，CPU 掉到 1% 以下。

## 打包

```bat
build.bat
```

产物在 `dist\DreamReload\`，双击 `DreamReload.exe` 即可运行；脚本会把 `vendor\` 和
`config.ini` 一起放到 exe 旁边，整个目录拷走就是绿色版。

脚本默认用 `%LOCALAPPDATA%\Python\bin\python.exe`，也可以先 `set DR_PY=你的python路径`
再运行。

## 仓库结构

```
DreamReload\
├─ main.py              入口：单实例锁 → 配置 → 渲染/播放/托盘/窗口 → 自动续播
├─ app\
│  ├─ __init__.py       版本号、作者、反馈邮箱（打包与「关于」都读这里）
│  ├─ win32.py          ctypes 封装：WorkerW 查找、SetDIBitsToDevice、互斥量
│  ├─ config.py         config.ini 读写、路径常量、帧率范围
│  ├─ logger.py         滚动日志
│  ├─ probe.py          ffprobe 探测（缺 ffprobe 只降级，不阻塞）
│  ├─ decoder.py        ffmpeg 子进程 → BGRA 三缓冲池（readinto 零拷贝 + 背压）
│  ├─ renderer.py       把帧画到 WorkerW，失败自动重建
│  ├─ player.py         播放线程：取帧 → 渲染 → 节流 → 循环
│  ├─ tray.py           托盘（可选依赖，缺了降级）
│  └─ gui.py            tkinter 主窗口（拖放可选）
├─ vendor\ffmpeg.exe    自己放，不进仓库（见「获取 ffmpeg」）
├─ config.ini           默认配置模板
├─ build.bat            一行打包成 dist\DreamReload 绿色版
├─ requirements.txt     可选依赖
├─ LICENSE / CHANGELOG.md / .gitattributes / .github\ISSUE_TEMPLATE
└─ README.md
```

## 已知限制

- **无音频**：DreamScene 原片自带声音，本版本统一 `-an` 不解码音频。
- **全屏自动暂停未实现**：`config.ini` 里的 `auto_pause_fullscreen` 只是留给后续版本的
  接口位，改成 1 当前没有任何效果。
- **Win11 部分版本**（24H2 之后尤其明显）资源管理器可能不给 WorkerW，日志会写
  「未找到壁纸窗口 WorkerW」。程序每 3 秒会自己重试接管；一直失败就重启资源管理器
  （任务管理器 → 结束 `explorer.exe`，它会自动重启）。
- **1920×1080 / 24 fps 是这台老机器的上限区**：1080p H.264 软解约吃一个核，帧率拉到 30
  会更吃 CPU 且容易掉帧，建议 24 或更低。**60fps 素材**要按 2.5 倍的帧去解，实测只能到
  22–23 fps，想要顺滑就用 30fps 或 720p 的素材。
- **多显示器**：把整个虚拟桌面当一张画布（副屏在左侧时 x 为负也按此处理），不做分屏裁剪。
- 分辨率中途改变（拔插显示器）需要托盘里「暂停/继续」一次或重启程序才会重新取尺寸。

## 问题反馈

发现 bug、花屏、闪退、某个视频播不动：

- 主窗口右下角「关于」或托盘「关于 DreamReload」里能看到版本号
- 带上素材格式（`.mp4` H.264 / `.m2v` / `.wmv` …）和 `logs\dreamreload.log` 尾部几十行
- 发邮件到 **77070689@qq.com**，或者在 GitHub 提 issue：
  <https://github.com/tao252/DreamReload/issues>

## 许可与版权

MIT License · Copyright (c) 2026 **tao252**

完整条款见仓库根目录的 [LICENSE](LICENSE)。简单说：可以随便用、改、再分发、
甚至商用，保留版权声明就行；出问题不担责。

- ffmpeg 是独立的外部程序，遵循它自己的 LGPL/GPL 许可；本仓库不附带 ffmpeg 二进制。
