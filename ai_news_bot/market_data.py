# -*- coding: utf-8 -*-
"""
行情验证层。

在 AI 给出信号之后、下单之前，用真实盘面数据做一次硬性验证：
价格、成交量、波动率（ATR）、资金费率、持仓量。

设计原则：新闻面判断只是「候选」，盘面是「裁判」。
若盘面条件不满足（例如成交量萎缩、资金费率极端反向、波动率过低导致止损易被扫），
则直接拦截本次开仓，避免在逆势或低流动性环境里裸多/裸空。
"""
from dataclasses import dataclass, field
from typing import Dict, List, Optional

from binance.client import Client

from . import config
from .logging_setup import log


@dataclass
class MarketSnapshot:
    """单个交易对的行情快照。"""

    symbol: str
    price: float = 0.0
    mark_price: float = 0.0
    change_pct_24h: float = 0.0
    quote_volume_24h: float = 0.0
    # 成交量相对近期均值���倍数
    volume_ratio: float = 0.0
    # ATR（绝对值）与相对百分比
    atr: float = 0.0
    atr_pct: float = 0.0
    # 资金费率（8 小时一次），正数表示多头付费
    funding_rate: float = 0.0
    # 持仓量变化百分比（近 1 小时）
    oi_change_pct: float = 0.0
    open_interest: float = 0.0
    # 关键判定结果
    checks: Dict[str, bool] = field(default_factory=dict)
    failed: List[str] = field(default_factory=list)
    passed: bool = False

    def to_dict(self) -> Dict:
        return {
            "symbol": self.symbol,
            "price": self.price,
            "mark_price": self.mark_price,
            "change_pct_24h": round(self.change_pct_24h, 4),
            "quote_volume_24h": round(self.quote_volume_24h, 2),
            "volume_ratio": round(self.volume_ratio, 4),
            "atr": round(self.atr, 8),
            "atr_pct": round(self.atr_pct, 4),
            "funding_rate": round(self.funding_rate, 8),
            "oi_change_pct": round(self.oi_change_pct, 4),
            "open_interest": round(self.open_interest, 4),
            "checks": self.checks,
            "failed": self.failed,
            "passed": self.passed,
        }

    def summary(self) -> str:
        """一行摘要，供日志使用。"""
        return (
            f"价={self.price} 24h={self.change_pct_24h:+.2f}% "
            f"量比={self.volume_ratio:.2f} ATR%={self.atr_pct:.3f} "
            f"费率={self.funding_rate * 100:+.4f}% OI变化={self.oi_change_pct:+.2f}%"
        )


class MarketDataService:
    """拉取并缓存行情数据，做硬性验证。"""

    def __init__(self, client: Client):
        self.client = client
        self._ticker_cache: Dict[str, Dict] = {}
        self._klines_cache: Dict[str, List[List]] = {}
        self._cache_ts: float = 0.0

    # ---------------- 基础数据 ----------------
    def get_ticker_24h(self, symbol: str) -> Dict:
        """
        24 小时行情。

        注意：futures_symbol_ticker 只有现价字段，
        涨跌幅与成交额必须用 futures_ticker 取。

        futures_ticker 在传 symbol 时返回 dict，不传时返回 list，这里两种都兼容。
        """
        try:
            data = self.client.futures_ticker(symbol=symbol)
            if isinstance(data, list):
                # 兼容返回列表的情况，取匹配 symbol 的那条
                data = next(
                    (d for d in data if d.get("symbol") == symbol), data[0] if data else {}
                )
            if not isinstance(data, dict):
                return {}
            return {
                "price": float(data.get("lastPrice", 0)),
                "change_pct": float(data.get("priceChangePercent", 0)),
                "quote_volume": float(data.get("quoteVolume", 0)),
                "high": float(data.get("highPrice", 0)),
                "low": float(data.get("lowPrice", 0)),
            }
        except Exception as e:
            log(f"获取 {symbol} 行情失败: {e}")
            return {}

    def get_klines(self, symbol: str, interval: str = "15m", limit: int = 50) -> List[List]:
        """K 线数据。"""
        try:
            return self.client.futures_klines(symbol=symbol, interval=interval, limit=limit)
        except Exception as e:
            log(f"获取 {symbol} K线失败: {e}")
            return []

    def get_change_pct(self, symbol: str, hours: int = 12) -> float:
        """近 N 小时涨跌幅（%），用 1h K 线计算。

        Binance K 线为【最旧 -> 最新】升序，最后一根是当前未收盘的 K 线，
        因此取 hours+1 根，用倒数第 hours+1 根的收盘价作为 N 小时前的基准。
        获取失败返回 0.0（视为无涨跌幅，不触发反向）。
        """
        try:
            klines = self.client.futures_klines(
                symbol=symbol, interval="1h", limit=hours + 1
            )
            if not klines or len(klines) < hours + 1:
                return 0.0
            base = float(klines[-(hours + 1)][4])
            if base <= 0:
                return 0.0
            latest = float(klines[-1][4])
            return (latest - base) / base * 100
        except Exception as e:
            log(f"获取 {symbol} {hours}h 涨跌幅失败: {e}")
            return 0.0

    def get_funding_rate(self, symbol: str) -> float:
        """当前资金费率。"""
        try:
            data = self.client.futures_mark_price(symbol=symbol)
            return float(data.get("lastFundingRate", 0))
        except Exception as e:
            log(f"获取 {symbol} 资金费率失败: {e}")
            return 0.0

    def get_open_interest(self, symbol: str) -> float:
        """当前持仓量。"""
        try:
            data = self.client.futures_open_interest(symbol=symbol)
            return float(data.get("openInterest", 0))
        except Exception as e:
            log(f"获取 {symbol} 持仓量失败: {e}")
            return 0.0

    def get_oi_change_pct(self, symbol: str, period: str = "1h") -> float:
        """
        持仓量变化百分比。

        用 openInterestHist 的相邻两点比较，反映近 1 小时增仓还是减仓。
        注意：该接口返回顺序同样是【最旧 -> 最新】升序，末尾才是最新值。
        """
        try:
            hist = self.client.futures_open_interest_hist(
                symbol=symbol, period=period, limit=2
            )
            if not hist or len(hist) < 2:
                return 0.0
            latest = float(hist[-1]["sumOpenInterest"])
            prev = float(hist[-2]["sumOpenInterest"])
            if prev <= 0:
                return 0.0
            return (latest - prev) / prev * 100
        except Exception as e:
            log(f"获取 {symbol} 持仓量变化失败: {e}")
            return 0.0

    # ---------------- 指标计算 ----------------
    def calc_atr(self, klines: List[List], period: int = 14) -> float:
        """
        计算 ATR（平均真实波幅）。

        真实波幅 = max(高-低, |高-前收|, |低-前收|)

        注意：Binance 的 futures_klines 返回顺序是【最旧 -> 最新】升序。
        """
        if len(klines) < period + 1:
            return 0.0
        trs = []
        ordered = list(klines)  # 已经是旧 -> 新
        for i in range(1, len(ordered)):
            high = float(ordered[i][2])
            low = float(ordered[i][3])
            prev_close = float(ordered[i - 1][4])
            tr = max(high - low, abs(high - prev_close), abs(low - prev_close))
            trs.append(tr)
        if len(trs) < period:
            return 0.0
        return sum(trs[-period:]) / period

    def calc_volume_ratio(self, klines: List[List], lookback: int = 20) -> float:
        """
        成交量比：最近一根【已收盘】K 线的成交量 / 前 lookback 根均量。

        大于 1 说明放量，小于 1 说明缩量。

        注意：Binance 的 futures_klines 返回顺序是【最旧 -> 最新】升序，
        因此最后一根（klines[-1]）是当前正在走、尚未收盘的那根，
        其成交量只是「从该 K 线开始到此刻」的累计量。若用它做分子，
        而分母用已收盘 K 线的完整均量，比值会严重偏小 —— 15m K 线刚开盘时
        量比几乎必然低于阈值，导致误杀正常信号。

        因此分子取 klines[-2]（最近一根已收盘），与分母口径保持一致。
        """
        if len(klines) < lookback + 2:
            return 1.0
        latest_vol = float(klines[-2][5])
        history = [float(k[5]) for k in klines[-(lookback + 2) : -2]]
        if not history:
            return 1.0
        avg = sum(history) / len(history)
        if avg <= 0:
            return 1.0
        return latest_vol / avg

    # ---------------- 完整快照 ----------------
    def build_snapshot(self, symbol: str) -> MarketSnapshot:
        """采集并组装单个 symbol 的完整行情快照（含硬性判定）。"""
        snap = MarketSnapshot(symbol=symbol)

        ticker = self.get_ticker_24h(symbol)
        if not ticker or ticker.get("price", 0) <= 0:
            snap.failed.append("行情获取失败")
            return snap

        snap.price = ticker["price"]
        snap.change_pct_24h = ticker["change_pct"]
        snap.quote_volume_24h = ticker["quote_volume"]

        try:
            snap.mark_price = float(
                self.client.futures_mark_price(symbol=symbol)["markPrice"]
            )
        except Exception:
            snap.mark_price = snap.price

        klines = self.get_klines(symbol, "15m", 50)
        if klines:
            snap.atr = self.calc_atr(klines, 14)
            if snap.price > 0:
                snap.atr_pct = snap.atr / snap.price * 100
            snap.volume_ratio = self.calc_volume_ratio(klines, 20)

        snap.funding_rate = self.get_funding_rate(symbol)
        snap.open_interest = self.get_open_interest(symbol)
        snap.oi_change_pct = self.get_oi_change_pct(symbol)

        self.apply_checks(snap)
        return snap

    # ---------------- 硬性判定 ----------------
    def apply_checks(self, snap: MarketSnapshot):
        """
        按配置执行硬性检查，把结果写进 snap.checks / snap.failed。

        每条检查都是「不满足即拒绝」，可通过 .env 开关放宽。
        """
        checks: Dict[str, bool] = {}

        # 1. 成交量：缩量到极低时不入场（流动性不足，滑点与假突破风险高）
        if config.MARKET_MIN_VOLUME_RATIO > 0:
            checks["volume_ratio"] = snap.volume_ratio >= config.MARKET_MIN_VOLUME_RATIO
        else:
            checks["volume_ratio"] = True

        # 2. 波动率：过低时止损容易被日常波动扫掉
        if config.MARKET_MIN_ATR_PCT > 0:
            checks["atr_pct"] = snap.atr_pct >= config.MARKET_MIN_ATR_PCT
        else:
            checks["atr_pct"] = True

        # 3. 波动率：过高时单次止损可能超出可承受范围
        if config.MARKET_MAX_ATR_PCT > 0:
            checks["atr_pct_max"] = snap.atr_pct <= config.MARKET_MAX_ATR_PCT
        else:
            checks["atr_pct_max"] = True

        # 4. 资金费率：多头信号时费率过高说明多头拥挤，做空信号时反之
        #    统一处理：费率的绝对值过大时谨慎（交割风险）
        if config.MARKET_MAX_FUNDING_RATE > 0:
            checks["funding_rate"] = abs(snap.funding_rate) <= config.MARKET_MAX_FUNDING_RATE
        else:
            checks["funding_rate"] = True

        # 5. 持仓量：大幅减仓说明流动性在撤，逆势单风险高
        if config.MARKET_MIN_OI_CHANGE_PCT is not None:
            checks["oi_change"] = snap.oi_change_pct >= config.MARKET_MIN_OI_CHANGE_PCT
        else:
            checks["oi_change"] = True

        # 6. 24h 涨跌幅：避免追已经极端拉升/砸盘的标的
        if config.MARKET_MAX_CHANGE_PCT_24H > 0:
            checks["change_pct"] = abs(snap.change_pct_24h) <= config.MARKET_MAX_CHANGE_PCT_24H
        else:
            checks["change_pct"] = True

        snap.checks = checks
        snap.failed = [name for name, ok in checks.items() if not ok]
        snap.passed = not snap.failed

    def validate(self, symbol: str, action: str = "") -> MarketSnapshot:
        """
        对 symbol 做行情验证。action 用于方向相关的判定（如资金费率与方向冲突）。
        返回快照，调用方检查 .passed。
        """
        snap = self.build_snapshot(symbol)

        # 方向相关的额外检查：资金费率与信号方向冲突时降级
        if action in ("LONG", "SHORT") and snap.passed:
            if config.MARKET_MAX_FUNDING_RATE > 0:
                # 做多但费率极高（多头付费拥挤）-> 不利
                if action == "LONG" and snap.funding_rate > config.MARKET_MAX_FUNDING_RATE:
                    snap.checks["funding_vs_direction"] = False
                    snap.failed.append("funding_vs_direction")
                # 做空但费率极负（空头拥挤，可能逼空）-> 不利
                elif action == "SHORT" and snap.funding_rate < -config.MARKET_MAX_FUNDING_RATE:
                    snap.checks["funding_vs_direction"] = False
                    snap.failed.append("funding_vs_direction")
                else:
                    snap.checks["funding_vs_direction"] = True
            snap.passed = not snap.failed

        if snap.failed:
            log(
                f"⚠️ [{symbol}] 行情验证未通过: {', '.join(snap.failed)} | {snap.summary()}"
            )
        else:
            log(f"✅ [{symbol}] 行情验证通过 | {snap.summary()}")
        return snap
