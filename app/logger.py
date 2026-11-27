"""logger —— 日志初始化：logs\\dreamreload.log，1MB × 3 滚动，UTF-8。

对外接口：setup_logging(log_dir) -> logging.Logger

只写文件不写控制台：--noconsole 打包后 stderr 是无效句柄，往里写会抛错。
"""

from __future__ import annotations

import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path

LOG_NAME = "dreamreload.log"
MAX_BYTES = 1024 * 1024
BACKUP_COUNT = 3
FORMAT = "%(asctime)s %(levelname)-7s [%(name)s] %(message)s"
DATE_FORMAT = "%Y-%m-%d %H:%M:%S"
MARK = "_dreamreload"


def setup_logging(log_dir: Path) -> logging.Logger:
    """建目录、挂滚动文件处理器，返回根 logger。幂等：重复调用不叠加 handler。"""
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    if any(getattr(h, MARK, False) for h in root.handlers):
        return root
    try:
        Path(log_dir).mkdir(parents=True, exist_ok=True)
        handler = RotatingFileHandler(Path(log_dir) / LOG_NAME, maxBytes=MAX_BYTES,
                                      backupCount=BACKUP_COUNT, encoding="utf-8")
    except OSError:
        handler = logging.NullHandler()
    else:
        handler.setFormatter(logging.Formatter(FORMAT, DATE_FORMAT))
    setattr(handler, MARK, True)
    root.addHandler(handler)
    return root
