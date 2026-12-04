# -*- coding: utf-8 -*-
"""
交易执行层：币安 U 本位永续合约的下单、平仓与止盈止损。

止盈止损优先使用交易所端挂单（STOP_MARKET / TAKE_PROFIT_MARKET），
这样即使进程崩溃，仓位仍有保护。挂单失败时降级为本地监控价位。

注意：python-binance 1.0.37 的 futures_create_order 会把条件单自动路由到 algo 端点，
但为了明确性和可控性，条件单这里直接调用 futures_create_algo_order。
"""
from decimal import Decimal, ROUND_DOWN
from typing import Dict, List, Optional, Tuple

from binance.client import Client

from . import config
from .logging_setup import log


class Trader:
    """封装币安永续合约的交易操作。"""

    def __init__(self, client: Client):
        self.client = client
        self._specs: Dict[str, Dict[str, Decimal]] = {}

    # ---------------- 精度 ----------------
    def _load_specs(self):
        """缓存各 symbol 的 stepSize / minQty。"""
        if self._specs:
            return self._specs
        try:
            info = self.client.futures_exchange_info()
            for item in info.get("symbols", []):
                sym = item.get("symbol")
                if not sym:
                    continue
                filters = {f.get("filterType"): f for f in item.get("filters", [])}
                lot = filters.get("LOT_SIZE", {})
                self._specs[sym] = {
                    "stepSize": Decimal(str(lot.get("stepSize", "0.001"))),
                    "minQty": Decimal(str(lot.get("minQty", "0"))),
                }
        except Exception as e:
            log(f"加载合约精度失败: {e}")
        return self._specs

    def round_qty(self, symbol: str, qty: float) -> float:
        """按 stepSize 向下取整下单数量，并校验 minQty。返回 0 表示不可下单。"""
        if qty <= 0:
            return 0.0
        specs = self._load_specs()
        spec = specs.get(symbol)
        if spec is None:
            return 0.0
        step = spec["stepSize"]
        min_qty = spec["minQty"]
        if step <= 0:
            return 0.0
        rounded = Decimal(str(qty)).quantize(step, rounding=ROUND_DOWN)
        if rounded < min_qty:
            return 0.0
        return float(rounded)

    # ---------------- 账户 ----------------
    def get_balance(self, ccy: str = "USDT") -> float:
        """获取合约账户可用余额。"""
        try:
            data = self.client.futures_account_balance()
            for item in data:
                if item.get("asset") == ccy:
                    return float(item.get("availableBalance", 0))
        except Exception as e:
            log(f"获取余额失败: {e}")
        return 0.0

    def get_positions(self, symbol: Optional[str] = None) -> List[Dict]:
        """获取持仓信息（仅非空持仓）。"""
        try:
            params = {"symbol": symbol} if symbol else {}
            data = self.client.futures_position_information(**params)
            return [p for p in data if float(p.get("positionAmt", 0) or 0) != 0]
        except Exception as e:
            log(f"获取持仓失败: {e}")
            return []

    def get_position(self, symbol: str) -> Optional[Dict]:
        """获取单个 symbol 的非空持仓。"""
        positions = self.get_positions(symbol)
        return positions[0] if positions else None

    def get_mark_price(self, symbol: str) -> float:
        """获取标记价格。"""
        try:
            data = self.client.futures_mark_price(symbol=symbol)
            return float(data["markPrice"])
        except Exception:
            try:
                return float(self.client.futures_symbol_ticker(symbol=symbol)["price"])
            except Exception:
                return 0.0

    # ---------------- 杠杆与保证金 ----------------
    def setup_leverage(self, symbol: str, leverage: int = None):
        """设置全仓模式与杠杆。幂等操作，错误码可忽略。"""
        lever = leverage or config.AI_LEVERAGE
        try:
            self.client.futures_change_margin_type(symbol=symbol, marginType="CROSS")
        except Exception as e:
            code = getattr(e, "code", None)
            if code not in (-4046, -4047):
                log(f"设置全仓模式失败(可忽略): {e}")
        try:
            self.client.futures_change_leverage(symbol=symbol, leverage=lever)
            log(f"[{symbol}] 杠杆已设置为 {lever}x (全仓)")
        except Exception as e:
            log(f"设置杠杆失败(可忽略): {e}")

    # ---------------- 下单 ----------------
    def open_position(self, symbol: str, side: str, qty: float) -> Optional[Dict]:
        """
        市价开仓。side: BUY 开多 / SELL 开空。
        返回订单响应，失败返回 None。
        """
        try:
            resp = self.client.futures_create_order(
                symbol=symbol,
                side=side,
                type="MARKET",
                quantity=str(qty),
            )
            log(f"[{symbol}] 开仓成功 {side} 数量={qty} orderId={resp.get('orderId')}")
            return resp
        except Exception as e:
            log(f"[{symbol}] 开仓失败: {e}")
            return None

    def close_position(self, symbol: str, side: str, qty: float) -> Optional[Dict]:
        """
        市价平仓。side: 平多用 SELL，平空用 BUY。
        """
        try:
            resp = self.client.futures_create_order(
                symbol=symbol,
                side=side,
                type="MARKET",
                quantity=str(qty),
                reduceOnly="true",
            )
            log(f"[{symbol}] 平仓成功 {side} 数量={qty} orderId={resp.get('orderId')}")
            return resp
        except Exception as e:
            log(f"[{symbol}] 平仓失败: {e}")
            return None

    # ---------------- 止盈止损 ----------------
    def place_stop_loss(
        self, symbol: str, side: str, stop_price: float, qty: float
    ) -> Optional[int]:
        """
        挂交易所端止损单（STOP_MARKET）。side 为平仓方向。
        返回 algoId，失败返回 None。
        """
        try:
            resp = self.client.futures_create_algo_order(
                algoType="CONDITIONAL",
                symbol=symbol,
                side=side,
                type="STOP_MARKET",
                quantity=str(qty),
                triggerPrice=str(stop_price),
                workingType="MARK_PRICE",
                reduceOnly="true",
            )
            algo_id = resp.get("algoId") or resp.get("orderId")
            log(f"[{symbol}] 止损单已挂: {stop_price} (algoId={algo_id})")
            return algo_id
        except Exception as e:
            log(f"[{symbol}] 挂止损单失败，将降级为本地监控: {e}")
            return None

    def place_take_profit(
        self, symbol: str, side: str, tp_price: float, qty: float
    ) -> Optional[int]:
        """
        挂交易所端止盈单（TAKE_PROFIT_MARKET）。side 为平仓方向。
        返回 algoId，失败返回 None。
        """
        try:
            resp = self.client.futures_create_algo_order(
                algoType="CONDITIONAL",
                symbol=symbol,
                side=side,
                type="TAKE_PROFIT_MARKET",
                quantity=str(qty),
                triggerPrice=str(tp_price),
                workingType="MARK_PRICE",
                reduceOnly="true",
            )
            algo_id = resp.get("algoId") or resp.get("orderId")
            log(f"[{symbol}] 止盈单已挂: {tp_price} (algoId={algo_id})")
            return algo_id
        except Exception as e:
            log(f"[{symbol}] 挂止盈单失败，将降级为本地监控: {e}")
            return None

    def get_open_algo_orders(self, symbol: str) -> List[Dict]:
        """获取某 symbol 的未成交条件单（止盈止损）。"""
        try:
            return self.client.futures_get_open_algo_orders(symbol=symbol) or []
        except Exception as e:
            log(f"获取条件单失败 [{symbol}]: {e}")
            return []

    def cancel_algo_order(self, symbol: str, algo_id) -> bool:
        """撤销条件单。"""
        if algo_id is None:
            return False
        try:
            self.client.futures_cancel_algo_order(symbol=symbol, algoId=algo_id)
            log(f"[{symbol}] 已撤销条件单 algoId={algo_id}")
            return True
        except Exception as e:
            log(f"[{symbol}] 撤销条件单失败 algoId={algo_id}: {e}")
            return False

    def cancel_all_algo_orders(self, symbol: str):
        """撤销某 symbol 的全部条件单（平仓前调用，避免遗留裸单）。"""
        try:
            self.client.futures_cancel_all_algo_open_orders(symbol=symbol)
        except Exception as e:
            log(f"[{symbol}] 批量撤销条件单失败(可忽略): {e}")

    # ---------------- 组合计算 ----------------
    def compute_stop_take_profit(
        self, side: str, entry_price: float, tp_pct: float, sl_pct: float
    ) -> Tuple[float, float]:
        """
        按开仓价计算止盈价与止损价。
        side: long / short
        返回 (stop_price, take_profit_price)
        """
        if side == "long":
            stop = entry_price * (1 - sl_pct / 100)
            tp = entry_price * (1 + tp_pct / 100)
        else:
            stop = entry_price * (1 + sl_pct / 100)
            tp = entry_price * (1 - tp_pct / 100)
        return round(stop, 8), round(tp, 8)

    def calc_position_qty(
        self, symbol: str, balance: float, price: float, leverage: int = None
    ) -> float:
        """
        按账户余额与比例计算下单数量（基础币数量）。
        数量 = 余额 * 仓位比例 * 杠杆 / 价格
        """
        lever = leverage or config.AI_LEVERAGE
        margin = balance * config.AI_POSITION_RATIO
        notional = margin * lever
        if price <= 0:
            return 0.0
        return self.round_qty(symbol, notional / price)
