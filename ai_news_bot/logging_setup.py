# -*- coding: utf-8 -*-
"""
日志系统：控制台 + 文件追加，并按周期自动清理旧日志。

沿用项目现有 okx_contract_strategy.py 的日志风格，保证两个机器人日志格式一致。
"""
import os
import time
from datetime import datetime, timedelta
from typing import Optional

_LOG_FILE_PATH: Optional[str] = None
_LAST_LOG_CLEANUP_TS: float = 0.0
_CLEANUP_INTERVAL_SEC = 7 * 24 * 60 * 60


def setup(log_file_path: str):
    """初始化日志文件路径，确保目录存在。"""
    global _LOG_FILE_PATH
    _LOG_FILE_PATH = log_file_path
    try:
        os.makedirs(os.path.dirname(log_file_path), exist_ok=True)
    except Exception:
        pass


def _cleanup_log_if_needed():
    """
    按运行时间周期清理日志：
    - 距离上次清理超过 7 天则清空日志文件
    - 同时用日志文件的 mtime 做兜底（防止进程重启后状态丢失）
    """
    global _LAST_LOG_CLEANUP_TS

    if not _LOG_FILE_PATH:
        return
    try:
        now_ts = time.time()
        if _LAST_LOG_CLEANUP_TS and (now_ts - _LAST_LOG_CLEANUP_TS) < _CLEANUP_INTERVAL_SEC:
            return

        if not os.path.exists(_LOG_FILE_PATH):
            _LAST_LOG_CLEANUP_TS = now_ts
            return

        mtime = datetime.fromtimestamp(os.path.getmtime(_LOG_FILE_PATH))
        if datetime.now() - mtime >= timedelta(days=7):
            # 直接截断为 0 长度，相当于清空
            with open(_LOG_FILE_PATH, "w", encoding="utf-8"):
                pass
        _LAST_LOG_CLEANUP_TS = now_ts
    except Exception:
        # 清理失败不影响主流程
        pass


def log(msg: str):
    """同时打印到控制台并追加写入本地日志文件。"""
    _cleanup_log_if_needed()
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    line = f"[{ts}] {msg}"
    print(line, flush=True)
    if not _LOG_FILE_PATH:
        return
    try:
        with open(_LOG_FILE_PATH, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        # 写文件失败时忽略，避免影响策略运行
        pass


def warn(msg: str):
    log(f"⚠️  {msg}")


def error(msg: str):
    log(f"❌ {msg}")


def success(msg: str):
    log(f"✅ {msg}")
