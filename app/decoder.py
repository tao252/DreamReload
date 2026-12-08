# v1.2.0
"""decoder —— drive vendor\\ffmpeg.exe to decode video into BGRA frames.

Public:
    FFmpegDecoder(path, width, height, fps, loop=True, ffmpeg_exe="", rate=0)
        .start() / .stop() / .get_frame() / .set_fps(fps) / .drain()
        .frames_dropped() / .frames_total() / .is_alive() / .error / .frame_size
        .active_rate
    lingering_pids() -> list[int]

rate (v1.1.0): 0 = decode paced by fps (default); >0 = keep the source cadence
(no -r in the command line) so non-looping playback stays at original speed
and the audio track lines up.

set_fps（v1.2.0 屏保降频）：
    目标低于当前供给速率时只改播放侧节流（active_rate 不变，子进程不动，即时生效）；
    目标高于当前供给速率时才挂"热切"，由读帧线程带 RATE_SETTLE 去抖后重开一次 ffmpeg。
    所以屏保 24fps → 6fps 这种降频不会重启任何进程。
"""

from __future__ import annotations

import queue
import subprocess
import threading
import time
from pathlib import Path
from typing import Optional

from . import config as cfg_mod
from .win32 import CREATE_NO_WINDOW

BYTES_PER_PIXEL = 4
QUEUE_DEPTH = 2                 # 队列只留 2 帧；再多也只会变成延迟
POOL = QUEUE_DEPTH + 3          # 3 在队列 + 1 正在填 + 1 被播放线程留着（自愈用）+ 1 余量
OFFER_SLICE = 0.05              # 入队阻塞片长：够小才能及时响应 stop，够大才不会空转
DEAD_TIME = 2.0                 # 起进程后这段时间内退出 = 真失败，不是自然循环到片尾
MAX_FAST_FAILS = 5              # 连续快速失败上限，坏文件不再无限重起
MAX_RESTARTS = 40               # 总重开上限（正常循环走 -stream_loop，到不了这里）
BACKOFF = (0.0, 0.2, 0.5, 1.0, 2.0, 4.0, 8.0)
RATE_SETTLE = 0.4               # 帧率热切去抖，拖滑杆时不要每变一次就重开一次

_TRACKED: list[subprocess.Popen] = []


def lingering_pids() -> list[int]:
    """仍在运行的 ffmpeg 子进程 pid，顺便把已退出的从登记表摘掉。"""
    alive = []
    for proc in list(_TRACKED):
        if proc.poll() is None:
            alive.append(proc.pid)
        else:
            _TRACKED.remove(proc)
    return alive


class FFmpegDecoder:
    """一个视频文件对应一个实例；stop() 之后可再次 start()。"""

    def __init__(self, path: str, width: int, height: int, fps: int,
                 loop: bool = True, ffmpeg_exe: str = "", rate: int = 0) -> None:
        self.path = str(path)
        self.width = max(2, int(width))
        self.height = max(2, int(height))
        self.loop = bool(loop)
        self._rate_override = max(0, int(rate))   # v1.1.0：0 = 按 fps，>0 = 按素材节奏
        self._frame_total = 0                     # v1.1.0：读线程累计产出帧数（音频对齐用）
        self.ffmpeg_exe = str(ffmpeg_exe) or str(cfg_mod.ffmpeg_path())
        self.frame_size = self.width * self.height * BYTES_PER_PIXEL
        self.error = ""
        self._fps = cfg_mod.clamp_fps(fps)
        self._active_rate = self._rate_override or self._fps   # 当前子进程实际用的 -r
        self._pending_rate: Optional[int] = None
        self._pending_at = 0.0
        self._queue: "queue.Queue[int]" = queue.Queue(maxsize=QUEUE_DEPTH)
        # 帧缓冲池：读线程直接 readinto 进 bytearray，交给播放线程时只传下标，
        # 全程零拷贝。没有空闲缓冲时读线程就等 —— 这就是背压。
        # 比「read 出一份 bytes 再 bytes(buf) 拷一次」省掉每帧 8MB 的复制。
        self._free: "queue.Queue[int]" = queue.Queue()
        self._buffers = [bytearray(self.frame_size) for _ in range(POOL)]
        self._busy: list[int] = []          # 已交给播放线程、还没还回来的缓冲下标
        self._reset_pool()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._proc: Optional[subprocess.Popen] = None
        self._dropped = 0

    # --- 缓冲池 -------------------------------------------------------------
    def _reset_pool(self) -> None:
        """把全部缓冲收回空闲队列。start() 和 stop() 后各调一次。"""
        self._busy.clear()
        for q in (self._queue, self._free):
            while True:
                try:
                    q.get_nowait()
                except queue.Empty:
                    break
        for i in range(len(self._buffers)):
            self._free.put_nowait(i)

    # --- 生命周期 -----------------------------------------------------------
    def start(self) -> None:
        """起读帧线程（子进程由线程内部按需起）。已在跑就直接返回。"""
        if self._thread and self._thread.is_alive():
            return
        if not Path(self.ffmpeg_exe).is_file():
            self.error = f"未找到 {self.ffmpeg_exe}，请放入 ffmpeg 静态版后重试"
            return
        self._stop.clear()
        self.error = ""
        self._reset_pool()
        self._thread = threading.Thread(target=self._run, name="dr-decode", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        """terminate → 等 3s → kill → 确认 poll() 非 None，再 join 线程、关管道。"""
        self._stop.set()
        proc = self._proc
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=3.0)
            except (OSError, subprocess.TimeoutExpired):
                try:
                    proc.kill()
                    proc.wait(timeout=3.0)
                except (OSError, subprocess.TimeoutExpired):
                    pass
            if proc.poll() is None:
                self.error = f"ffmpeg(pid={proc.pid}) 未能退出，请检查任务管理器"
        thread = self._thread
        if thread and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=5.0)
        self._thread = self._proc = None
        self._reset_pool()

    def is_alive(self) -> bool:
        return bool(self._thread and self._thread.is_alive() and not self._stop.is_set())

    # --- 帧访问 -------------------------------------------------------------
    def get_frame(self):
        """非阻塞取一帧（缓冲的 memoryview，零拷贝）；没有新帧返回 None。

        取到的缓冲不会被下一帧自动回收 —— 播放线程要显式 release_frames()。这样
        播放侧可以一直握着"最近画上去的那一帧"，桌面被别人重绘时原样糊回去，
        不必等下一帧（卡住时可能根本没有下一帧）。
        """
        try:
            idx = self._queue.get_nowait()
        except queue.Empty:
            return None
        self._busy.append(idx)
        return memoryview(self._buffers[idx])

    def release_frames(self, keep_last: bool = False) -> None:
        """归还还在手上的缓冲。keep_last=True 时留下最新那一帧（自愈用）。"""
        keep = 1 if keep_last else 0
        while len(self._busy) > keep:
            self._free.put_nowait(self._busy.pop(0))

    def release_frame(self) -> None:
        """全部归还（老接口，等价于 release_frames(keep_last=False)）。"""
        self.release_frames(keep_last=False)

    def frames_dropped(self) -> int:
        return self._dropped

    def frames_total(self) -> int:
        """读线程累计产出的帧数（v1.1.0：音频用它换算视频位置）。"""
        return self._frame_total

    @property
    def active_rate(self) -> int:
        """当前管道每秒产出多少帧 = 每帧对应多少媒体毫秒（音频对齐必须用它）。

        v1.1.0-fix：-r 是几，一帧就正好是 1/几 秒媒体时间，与素材原始帧率无关。
        """
        return max(1, int(self._active_rate))

    def drain(self) -> None:
        """丢弃积压帧并归还全部缓冲，暂停→继续时不先播一段旧画面。"""
        while True:
            try:
                idx = self._queue.get_nowait()
            except queue.Empty:
                break
            self._free.put_nowait(idx)
        self.release_frames(keep_last=False)

    def set_fps(self, fps: int) -> None:
        """改目标帧率，不重建解码器对象、不清空队列。

        低于当前供给速率时由播放线程少取帧即可，子进程完全不动；只有需要更高供给
        速率时才重开一次 ffmpeg，并带 RATE_SETTLE 去抖，避免拖滑杆把进程打爆。
        v1.2.0：目标帧率下限放宽到 1fps（屏保地板帧率 6 要能生效），仍按 1–60 夹；
        高于供给速率时照旧走热切，不会因为屏保降频去重启任何进程。
        """
        try:
            target = max(1, min(60, int(round(float(fps)))))
        except (TypeError, ValueError):
            target = self._fps
        self._fps = target
        if self._rate_override:
            return                       # 按素材节奏解码时不热切（会打乱音频对齐）
        if target > self._active_rate:
            self._pending_rate = target
            self._pending_at = time.monotonic()

    @property
    def fps(self) -> int:
        return self._fps

    # --- 子进程 -------------------------------------------------------------
    def _build_cmd(self, rate: int, use_stream_loop: bool) -> list[str]:
        cmd = [self.ffmpeg_exe, "-hide_banner", "-loglevel", "error", "-nostdin", "-an"]
        if use_stream_loop:
            cmd += ["-stream_loop", "-1"]        # 放在 -i 之前才是输入侧无限循环
        vf = (f"scale={self.width}:{self.height}:force_original_aspect_ratio=increase,"
              f"crop={self.width}:{self.height}")   # 先填满再居中裁，绝不出黑边
        tail = ["-vf", vf]
        if rate > 0:
            tail += ["-r", str(rate)]
        return cmd + ["-i", self.path] + tail + [
            "-f", "rawvideo", "-pix_fmt", "bgra", "-"]

    def _spawn(self, rate: int, use_stream_loop: bool) -> Optional[subprocess.Popen]:
        try:
            proc = subprocess.Popen(
                self._build_cmd(rate, use_stream_loop), stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, stdin=subprocess.DEVNULL, bufsize=0,
                creationflags=CREATE_NO_WINDOW)
        except OSError as exc:
            self.error = f"ffmpeg 启动失败：{exc}"
            return None
        _TRACKED.append(proc)
        threading.Thread(target=self._drain_stderr, args=(proc,), name="dr-stderr",
                         daemon=True).start()
        return proc

    def _drain_stderr(self, proc: subprocess.Popen) -> None:
        """一直读到 EOF，内容只留最后几行用于报错。"""
        stream = proc.stderr
        if stream is None:
            return
        tail: list[str] = []
        try:
            for raw in iter(stream.readline, b""):
                if self._stop.is_set():
                    break
                line = raw.decode("utf-8", "replace").strip()
                if line:
                    tail.append(line)
                    del tail[:-6]
        except (OSError, ValueError):
            return
        finally:
            try:
                stream.close()      # stderr 由本线程独占并关闭，读帧线程只关 stdout
            except OSError:
                pass
        if tail and proc.poll() not in (0, None):
            self.error = " / ".join(tail[-3:])

    # --- 读帧线程 -----------------------------------------------------------
    def _run(self) -> None:
        use_stream_loop = self.loop        # 不循环时绝不能加 -stream_loop，否则永远播不完
        fast_fails = restarts = 0
        while not self._stop.is_set():
            started = time.monotonic()
            proc = self._spawn(self._active_rate, use_stream_loop)
            if proc is None:
                return
            self._proc = proc
            reason = self._pump(proc)
            alive_for = time.monotonic() - started
            self._close(proc)
            code = self._reap(proc)
            if reason == "rate":
                continue                          # 帧率热切：不计失败，直接按新 -r 重起
            if reason == "stop" or self._stop.is_set():
                return
            if not self.loop:
                if alive_for < DEAD_TIME:
                    self.error = self.error or "ffmpeg 未能解码该文件"
                return
            if use_stream_loop and alive_for < DEAD_TIME and code not in (0, None):
                use_stream_loop = False           # 裸流不支持 -stream_loop，改用重开循环
                continue
            if alive_for < DEAD_TIME:
                fast_fails += 1
                restarts += 1
                if fast_fails >= MAX_FAST_FAILS:
                    self.error = self.error or "解码连续失败，已停止重开（文件损坏或格式不支持）"
                    return
            else:
                fast_fails = 0
            if restarts >= MAX_RESTARTS:
                self.error = self.error or "重开次数超限，已停止"
                return
            if self._stop.wait(BACKOFF[min(fast_fails, len(BACKOFF) - 1)]):
                return

    def _pump(self, proc: subprocess.Popen) -> str:
        """把管道里的字节直接读进空闲缓冲。返回 'stop' / 'rate' / 'eof'。

        关键：必须用 readinto 读进预分配的 bytearray，不能用 stream.read(n)。
        实测在 1920×1080 BGRA（8.29MB/帧）下：
          - bufsize=0 + read() 分块搬   → 4 MB/s，约 0.5 帧/s，CPU 还烧到 80%
          - bufsize=0 + readinto 整帧   → 约 40 帧/s，CPU 只剩个位数
        原因是一次 read() 只返回管道当前可读的一小段，8MB 帧要几千次 Python 级
        调用 + 拼接拷贝，全耗在这上面。
        """
        stream = proc.stdout
        if stream is None:
            return "eof"
        reason = "eof"
        idx: Optional[int] = None
        mv = None
        got = 0
        try:
            while not self._stop.is_set():
                if idx is None:
                    idx = self._take_free()
                    if idx is None:
                        reason = "stop"
                        break
                    mv = memoryview(self._buffers[idx])
                    got = 0
                n = stream.readinto(mv[got:])
                if not n:
                    reason = "eof"
                    break
                got += n
                if got < self.frame_size:
                    continue
                if self._maybe_apply_rate():        # 帧率热切：这帧作废，重开 ffmpeg
                    self._free.put_nowait(idx)
                    idx = None
                    reason = "rate"
                    break
                if not self._enqueue(idx):
                    self._free.put_nowait(idx)
                    idx = None
                    reason = "stop"
                    break
                self._frame_total += 1               # v1.1.0：产出计数（音频对齐用）
                idx = None
                mv = None
        except (OSError, ValueError):
            pass
        finally:
            if idx is not None:
                self._free.put_nowait(idx)
        return "stop" if self._stop.is_set() else reason

    def _take_free(self) -> Optional[int]:
        """取一个空闲缓冲；没有就等（消费端不取就永远等下去 —— 背压）。"""
        while not self._stop.is_set():
            try:
                return self._free.get(timeout=OFFER_SLICE)
            except queue.Empty:
                continue
        return None

    def _enqueue(self, idx: int) -> bool:
        """把装满的缓冲下标交给播放线程。队列满就等，形成对 ffmpeg 的背压。

        ffmpeg 写 rawvideo 管道时不看时钟：我们读多快它就解码多快。旧实现「队列满
        就丢最旧帧」让读端永不阻塞，1080p 会被按 CPU 上限狂解再全丢掉，一个核直接
        吃满。改成阻塞之后，消费端不取 → 管道满 → ffmpeg 被写阻塞，速度自然跟到
        目标帧率；暂停时几乎不产帧。

        返回 False = 收到停止信号。
        """
        while not self._stop.is_set():
            try:
                self._queue.put(idx, timeout=OFFER_SLICE)
                return True
            except queue.Full:
                continue
        return False

    def _maybe_apply_rate(self) -> bool:
        target = self._pending_rate
        if target is None or target <= self._active_rate:
            return False
        if time.monotonic() - self._pending_at < RATE_SETTLE:
            return False
        self._active_rate = target
        self._pending_rate = None
        return True

    @staticmethod
    def _reap(proc: subprocess.Popen) -> Optional[int]:
        """等子进程真正退出并拿到退出码。不回收就没法区分「被拒绝」和「正常跑完」。"""
        try:
            return proc.wait(timeout=2.0)
        except subprocess.TimeoutExpired:
            try:
                proc.kill()
            except OSError:
                pass
            return proc.returncode

    @staticmethod
    def _close(proc: subprocess.Popen) -> None:
        """只关 stdout；stderr 归 _drain_stderr 线程自己收，跨线程关句柄会炸。"""
        if proc.stdout is not None:
            try:
                proc.stdout.close()
            except OSError:
                pass

