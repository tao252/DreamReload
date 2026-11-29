# DreamReload

把视频当桌面壁纸循环播放。画面直接画进资源管理器的壁纸层（WorkerW），不占窗口、
不挡鼠标、不进 GPU；核心播放链路只用 Python 标准库 + ctypes + `vendor\ffmpeg.exe`。

当前版本：**1.1.0**（v1.1.0 起支持音频播放、全屏自动暂停，详见 `CHANGELOG.md`）

## 功能

- 支持 MP4/H.264、DreamScene `.m2v` 裸流、`.wmv` 等 ffmpeg 能解的格式
- 循环播放；帧率 15–30 可调（默认 24）
- **音频**：默认静音，取消勾选「静音」即可出声；音量滑杆 0–100，暂停/继续/停止/换片都跟得上
- **全屏自动暂停**：勾选后，全屏游戏/全屏视频时壁纸停止刷新，退出全屏自动恢复（默认关闭）
- 像素自愈：桌面被系统重绘成原壁纸时自动把最近一帧补回去（片尾不闪回默认壁纸）
- 托盘、拖放到窗口即播、单实例（重复启动直接退出）

## 素材信息（不用装任何东西）

信息行的分辨率 / 时长 / 帧率 / 是否有音轨，默认由 `ffmpeg -i` 的文件头解析出来，只读头不解码，
毫秒级返回。把同一版本静态包里的 `ffprobe.exe` 放进 `vendor\` 会更细（能显示编码参数），
不放也完全不影响播放与音画同步。

## 运行

```
C:\Users\pc\AppData\Local\Python\pythoncore-3.14-64\python.exe main.py
```

或者双击 `build.bat` 打包（产物在 `dist\DreamReload\DreamReload.exe`，约 3 分钟）。
打包前请确认没有 `DreamReload.exe` 在跑（它锁着 `logs\dreamreload.log`，会导致 PermissionError）。

依赖：Windows 10/11 + Python 3.14 + `vendor\ffmpeg.exe`（必需）。
`pystray`/`Pillow` 只用于托盘、`tkinterdnd2` 只用于拖放，都可以不装（功能自动降级）。

## 性能

在老机器（A8-7650）上实测，1080p 源、目标 24fps：

| 场景 | 解码 + 贴图 CPU | 备注 |
| --- | --- | --- |
| 24fps 素材，1:1 SetDIBitsToDevice | 一个核的 40% 左右 | 默认场景 |
| 60fps 素材 | 掉到 12–22fps | 正常，别为此调大缓冲池 |
| 需要缩放（HALFTONE StretchDIBits） | 46ms/帧 | 只有尺寸不一致时才会走到 |
| 开启音频后 | 增加一个 ffmpeg 音频解码 + waveOut 输出，实测约 +2–4% CPU | 静音时完全不启音频管道，CPU 与纯视频相同 |
| 勾选全屏自动暂停 | 全屏期间贴图线程只睡不画 | 解码仍在跑，退出全屏立刻有画面 |

## 说明

- 停止播放会把桌面交还系统（资源管理器重绘原壁纸）。
- 配置文件 `config.ini`：`fps`、`loop`、`mute`、`volume`、`auto_pause_fullscreen`、`start_minimized`。
- 日志 `logs\dreamreload.log`（1MB × 3 滚动）。音频相关的行以"音频"开头，例如
  `开始音频 44.1kHz 立体声`、`音频管道退出`、`waveOutOpen 失败：…`。
  看到"音画偏差 … 重排"说明当时解码没跟上帧率，声音在等画面重新对齐。
