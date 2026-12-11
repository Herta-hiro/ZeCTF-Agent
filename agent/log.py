"""日志：控制台 + 文件，线程安全。"""
from __future__ import annotations

import logging
import sys
from datetime import datetime
from pathlib import Path

from .config import CFG, TZ_CN

_configured = False


def _configure() -> None:
    global _configured
    if _configured:
        return
    _configured = True
    CFG.run_dir.mkdir(parents=True, exist_ok=True)
    logfile = CFG.run_dir / f"agent_{datetime.now(TZ_CN):%Y%m%d_%H%M%S}.log"
    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s", "%H:%M:%S")
    root = logging.getLogger()
    root.setLevel(getattr(logging, CFG.log_level.upper(), logging.INFO))

    sh = logging.StreamHandler(sys.stdout)
    sh.setFormatter(fmt)
    root.addHandler(sh)

    fh = logging.FileHandler(logfile, encoding="utf-8")
    fh.setFormatter(fmt)
    root.addHandler(fh)
    root.info("日志文件: %s", logfile)


def get_logger(name: str) -> logging.Logger:
    _configure()
    return logging.getLogger(name)
