"""日志：控制台 + 轮转文件（logs/app.log）。"""
from __future__ import annotations

import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path

from .config import BASE_DIR

LOG_DIR = BASE_DIR / "logs"


def setup_logging(level: int = logging.INFO) -> None:
    fmt = "%(asctime)s %(levelname)s [%(name)s] %(message)s"
    root = logging.getLogger()
    if root.handlers:  # 兜底：避免重复初始化
        return
    root.setLevel(level)

    console = logging.StreamHandler()
    console.setFormatter(logging.Formatter(fmt))
    root.addHandler(console)

    try:
        LOG_DIR.mkdir(exist_ok=True)
        file_handler = RotatingFileHandler(
            LOG_DIR / "app.log", maxBytes=5 * 1024 * 1024, backupCount=5, encoding="utf-8"
        )
        file_handler.setFormatter(logging.Formatter(fmt))
        root.addHandler(file_handler)
    except OSError:
        # 文件日志失败不影响服务
        logging.warning("无法创建日志文件，仅使用控制台日志")
