# -*- coding: utf-8 -*-
"""
状态持久化：保存当前持仓、已处理新闻、每日交易统计与 AI 调用成本。

进程重启后可恢复，避免重复开仓和重复处理同一条新闻。
"""
import json
import os
from dataclasses import dataclass, field, asdict
from datetime import datetime, date
from typing import Dict, List, Optional

from . import config
from .logging_setup import log

STATE_FILE_PATH = config.STATE_FILE_PATH


@dataclass
class Position:
    """单个持仓的完整信息。"""

    symbol: str
    side: str  # long / short
    entry_price: float
    quantity: float
    leverage: int
    open_time: str  # ISO 格式
    confidence: float
    reasoning: str
    ai_stop_price: Optional[float] = None
    ai_tp_price: Optional[float] = None
    # 交易所端保护单 ID，用于检测保护单是否被撤
    sl_order_id: Optional[int] = None
    tp_order_id: Optional[int] = None
    # 本地降级模式下用于监控的价位
    local_stop_price: Optional[float] = None
    local_tp_price: Optional[float] = None
    # AI 建议的持仓时长（小时），用于超时强平判断
    ai_holding_hours: int = 24
    # 上次让 AI 复查持仓的时间
    last_recheck: Optional[str] = None

    def to_dict(self) -> Dict:
        return asdict(self)

    @staticmethod
    def from_dict(d: Dict) -> "Position":
        known = {f for f in Position.__dataclass_fields__.keys()}
        return Position(**{k: v for k, v in d.items() if k in known})


@dataclass
class DailyStats:
    """单日交易统计，用于风控熔断。"""

    day: str = ""
    trade_count: int = 0
    realized_pnl: float = 0.0
    win_count: int = 0
    loss_count: int = 0

    def to_dict(self) -> Dict:
        return asdict(self)

    @staticmethod
    def from_dict(d: Dict) -> "DailyStats":
        known = {f for f in DailyStats.__dataclass_fields__.keys()}
        return DailyStats(**{k: v for k, v in d.items() if k in known})


@dataclass
class BotState:
    """机器人全局状态。"""

    positions: Dict[str, Position] = field(default_factory=dict)
    # 已处理过的新闻指纹集合（哈希），用于去重
    processed_news: List[str] = field(default_factory=list)
    # 每个币种最近一次开仓时间（ISO），用于最短交易间隔
    last_trade_time: Dict[str, str] = field(default_factory=dict)
    # 每个币种止损后的冷却截止时间（ISO）
    cooldown_until: Dict[str, str] = field(default_factory=dict)
    # 每个币种最近一次止盈平仓：{"side": "long|short", "time": ISO}
    # 用于「止盈后反手」：下次开仓强制反向上次止盈仓位的方向
    last_tp_close: Dict[str, Dict] = field(default_factory=dict)
    daily: DailyStats = field(default_factory=DailyStats)
    # AI 调用累计统计
    ai_call_count: int = 0
    ai_input_tokens: int = 0
    ai_output_tokens: int = 0
    ai_total_cost: float = 0.0
    # 账户初始余额，用于计算单日亏损比例
    initial_balance: float = 0.0

    def to_dict(self) -> Dict:
        return {
            "positions": {k: v.to_dict() for k, v in self.positions.items()},
            "processed_news": list(self.processed_news),
            "last_trade_time": dict(self.last_trade_time),
            "cooldown_until": dict(self.cooldown_until),
            "last_tp_close": {k: dict(v) for k, v in self.last_tp_close.items()},
            "daily": self.daily.to_dict(),
            "ai_call_count": self.ai_call_count,
            "ai_input_tokens": self.ai_input_tokens,
            "ai_output_tokens": self.ai_output_tokens,
            "ai_total_cost": round(self.ai_total_cost, 6),
            "initial_balance": self.initial_balance,
        }

    @staticmethod
    def from_dict(d: Dict) -> "BotState":
        state = BotState()
        for sym, pdata in (d.get("positions") or {}).items():
            try:
                state.positions[sym] = Position.from_dict(pdata)
            except Exception:
                continue
        state.processed_news = list(d.get("processed_news") or [])
        state.last_trade_time = dict(d.get("last_trade_time") or {})
        state.cooldown_until = dict(d.get("cooldown_until") or {})
        state.last_tp_close = {
            k: dict(v) for k, v in (d.get("last_tp_close") or {}).items() if isinstance(v, dict)
        }
        try:
            state.daily = DailyStats.from_dict(d.get("daily") or {})
        except Exception:
            state.daily = DailyStats()
        state.ai_call_count = int(d.get("ai_call_count") or 0)
        state.ai_input_tokens = int(d.get("ai_input_tokens") or 0)
        state.ai_output_tokens = int(d.get("ai_output_tokens") or 0)
        state.ai_total_cost = float(d.get("ai_total_cost") or 0.0)
        state.initial_balance = float(d.get("initial_balance") or 0.0)
        return state


class StateStore:
    """负责状态的读写与落盘。"""

    def __init__(self, path: str = STATE_FILE_PATH, backend=None):
        self.path = path
        # MongoDB 后端（可选）：可用时优先读写数据库，否则落本地文件
        self.backend = backend
        self.state = self.load()

    def load(self) -> BotState:
        """加载状态：MongoDB 优先，否则读取本地文件。

        文件不存在或损坏时返回空状态。
        """
        if self.backend is not None and getattr(self.backend, "enabled", False):
            data = self.backend.load_state()
            if data:
                try:
                    return BotState.from_dict(data)
                except Exception as e:
                    log(f"MongoDB 状态解析失败，回退本地文件: {e}")
            else:
                return BotState()
        try:
            if os.path.exists(self.path):
                with open(self.path, "r", encoding="utf-8") as f:
                    return BotState.from_dict(json.load(f))
        except Exception as e:
            log(f"状态文件读取失败，使用空状态: {e}")
        return BotState()

    def save(self):
        """保存状态：MongoDB 优先，失败则原子写入本地文件。"""
        data = self.state.to_dict()
        if self.backend is not None and getattr(self.backend, "enabled", False):
            if self.backend.save_state(data):
                return
        try:
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            tmp_path = self.path + ".tmp"
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(self.state.to_dict(), f, ensure_ascii=False, indent=2)
            os.replace(tmp_path, self.path)
        except Exception as e:
            log(f"状态文件保存失败: {e}")

    # ---------- 便捷方法 ----------
    def mark_news_processed(self, fingerprint: str):
        """记录已处理的新闻指纹。"""
        if fingerprint not in self.state.processed_news:
            self.state.processed_news.append(fingerprint)
        # 只保留最近 2000 条，避免文件无限膨胀
        if len(self.state.processed_news) > 2000:
            self.state.processed_news = self.state.processed_news[-2000:]

    def is_news_processed(self, fingerprint: str) -> bool:
        return fingerprint in self.state.processed_news

    def ensure_daily(self):
        """确保每日统计是当天的，跨天则重置。"""
        today = date.today().isoformat()
        if self.state.daily.day != today:
            self.state.daily = DailyStats(day=today)
        return self.state.daily

    def get_position(self, symbol: str) -> Optional[Position]:
        return self.state.positions.get(symbol)

    def add_position(self, pos: Position):
        self.state.positions[pos.symbol] = pos

    def remove_position(self, symbol: str):
        self.state.positions.pop(symbol, None)
