# -*- coding: utf-8 -*-
"""
风控护栏。

这是 AI 策略最重要的部分：AI 只负责给出「方向 + 置信度 + 止盈止损」，
是否交易、交易多大，必须由硬性规则裁决。宁可少交易，不可失控。
"""
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import List, Optional

from . import config
from .analyzer import AISignal
from .logging_setup import log
from .state import BotState, StateStore


@dataclass
class RiskDecision:
    """风控裁决结果。"""

    allowed: bool
    reason: str = ""
    # 本次保证金占当前可用余额的比例，按剩余持仓名额计算
    position_ratio: float = 0.0

    def __bool__(self) -> bool:
        return self.allowed


def _parse_iso(value: Optional[str]) -> Optional[datetime]:
    """解析 ISO 时间字符串为带时区的 datetime。"""
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except (TypeError, ValueError):
        return None


class RiskManager:
    """风控管理器。所有检查在下单前执行，拒绝时记录原因。"""

    def __init__(self, store: StateStore):
        self.store = store

    @property
    def state(self) -> BotState:
        return self.store.state

    def check_open(self, signal: AISignal, balance: float) -> RiskDecision:
        """
        开仓前的完整风控检查。

        按顺序检查（任一不通过即拒绝）：
        1. AI 信号本身是否可交易
        2. 当日交易次数上限
        3. 当日亏损熔断
        4. 最大同时持仓数
        5. 同币种是否已有持仓
        6. 同币种最短交易间隔
        7. 同币种止损冷却期
        8. 余额是否足够
        """
        # 1. 信号可交易性
        if not signal.is_tradeable:
            required = signal.required_confidence
            return RiskDecision(
                False,
                f"信号不可交易(action={signal.action}, confidence={signal.confidence:.2f}"
                f", driver={signal.driver}"
                f"{' < 最低要求 ' + str(required) if signal.confidence < required else ''})",
            )

        daily = self.store.ensure_daily()

        # 2. 当日交易次数上限
        if daily.trade_count >= config.AI_MAX_DAILY_TRADES:
            return RiskDecision(
                False,
                f"已达当日交易次数上限 ({daily.trade_count}/{config.AI_MAX_DAILY_TRADES})",
            )

        # 3. 当日亏损熔断
        if self.state.initial_balance > 0:
            loss_pct = -daily.realized_pnl / self.state.initial_balance * 100
            if daily.realized_pnl < 0 and loss_pct >= config.AI_MAX_DAILY_LOSS_PCT:
                return RiskDecision(
                    False,
                    f"当日亏损熔断 (亏损 {loss_pct:.2f}% >= {config.AI_MAX_DAILY_LOSS_PCT}%)",
                )

        # 4. 最大同时持仓数
        if len(self.state.positions) >= config.AI_MAX_CONCURRENT_POSITIONS:
            return RiskDecision(
                False,
                f"已达最大同时持仓数 ({len(self.state.positions)}/{config.AI_MAX_CONCURRENT_POSITIONS})",
            )

        # 5. 同币种已有持仓
        if signal.symbol in self.state.positions:
            return RiskDecision(False, f"{signal.symbol} 已有持仓")

        now = datetime.now(timezone.utc)

        # 6. 同币种最短交易间隔
        last_trade = _parse_iso(self.state.last_trade_time.get(signal.symbol))
        if last_trade:
            elapsed_min = (now - last_trade).total_seconds() / 60
            if elapsed_min < config.AI_MIN_TRADE_INTERVAL_MIN:
                remain = config.AI_MIN_TRADE_INTERVAL_MIN - elapsed_min
                return RiskDecision(
                    False,
                    f"{signal.symbol} 距上次开仓仅 {elapsed_min:.0f} 分钟，"
                    f"还需等待 {remain:.0f} 分钟",
                )

        # 7. 同币种止损冷却
        cooldown_until = _parse_iso(self.state.cooldown_until.get(signal.symbol))
        if cooldown_until and now < cooldown_until:
            remain_min = (cooldown_until - now).total_seconds() / 60
            return RiskDecision(
                False,
                f"{signal.symbol} 处于止损冷却期，还需等待 {remain_min:.0f} 分钟",
            )

        # 8. 余额检查
        if balance <= 0:
            return RiskDecision(False, "账户可用余额为 0")

        # 可用余额按剩余持仓名额均分，不再按置信度调整金额。
        # 最多三仓时：空仓用 1/3，已有一仓用 1/2，已有两仓用全部（留 5% 缓冲）。
        remaining_slots = config.AI_MAX_CONCURRENT_POSITIONS - len(self.state.positions)
        ratio = 1.0 / remaining_slots
        if remaining_slots == 1:
            # 最后一仓会占满可用余额，必须预留手续费与浮动亏损的空间，
            # 否则币安会以 -2019 Margin is insufficient 拒绝下单。
            ratio *= config.AI_LAST_POSITION_MARGIN_RATIO

        return RiskDecision(True, "风控通过", ratio)

    def record_open(self, symbol: str):
        """记录开仓，更新交易统计与间隔。"""
        daily = self.store.ensure_daily()
        daily.trade_count += 1
        self.state.last_trade_time[symbol] = datetime.now(timezone.utc).isoformat()
        self.state.cooldown_until.pop(symbol, None)

    def record_close(self, symbol: str, pnl: float, was_stop_loss: bool = False):
        """记录平仓，更新当日盈亏统计；若是止损则设置冷却。"""
        daily = self.store.ensure_daily()
        daily.realized_pnl += pnl
        if pnl >= 0:
            daily.win_count += 1
        else:
            daily.loss_count += 1
        if was_stop_loss:
            until = datetime.now(timezone.utc) + timedelta(
                minutes=config.AI_COOLDOWN_AFTER_LOSS_MIN
            )
            self.state.cooldown_until[symbol] = until.isoformat()
            log(f"[{symbol}] 触发止损，冷却至 {until.strftime('%H:%M:%S')}")

    def in_cooldown(self, symbol: str) -> bool:
        """某币种是否处于冷却期。"""
        until = _parse_iso(self.state.cooldown_until.get(symbol))
        if not until:
            return False
        return datetime.now(timezone.utc) < until
