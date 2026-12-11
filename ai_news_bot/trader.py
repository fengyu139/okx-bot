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


class PositionQueryError(RuntimeError):
    """交易所持仓查询失败（网络/限流/超时等）。

    必须与「确认无持仓」严格区分：查询失败时禁止删除本地状态、
    禁止撤销止盈止损单、禁止据此判定空仓。
    """


class AlgoQueryError(RuntimeError):
    """交易所条件单查询失败（网络/限流/超时等）。

    必须与「确认无条件单」严格区分：查询失败时禁止重复挂单，
    应保留本地订单 ID，下轮重试。
    """


class Trader:
    """封装币安永续合约的交易操作。"""

    def __init__(self, client: Client):
        self.client = client
        self._specs: Dict[str, Dict[str, Decimal]] = {}
        # 账户是否为双向持仓（对冲）模式。
        # 双向模式下每笔订单必须带 positionSide（BOTH/LONG/SHORT），
        # 否则币安会报 -4061 "Order's position side does not match user's setting"。
        self._dual_side: Optional[bool] = None
        # 账户是否为多资产模式（Multi-Assets Margin）。
        # 该模式下全仓的 marginType 取值是 CROSSED 而非 CROSS。
        self._multi_assets: Optional[bool] = None
        # 最近一次下单失败的错误信息，供上层写入交易流水。
        self.last_error: str = ""

    # ---------------- 持仓模式 ----------------
    def get_dual_side_position(self) -> bool:
        """
        查询账户是否为双向持仓（对冲）模式。

        缓存结果，避免每笔订单都请求一次。
        """
        if self._dual_side is not None:
            return self._dual_side
        try:
            data = self.client.futures_get_position_mode()
            self._dual_side = bool(data.get("dualSidePosition"))
            log(f"账户持仓模式: {'双向持仓/对冲模式' if self._dual_side else '单向持仓模式'}")
        except Exception as e:
            log(f"查询持仓模式失败，按单向持仓处理: {e}")
            self._dual_side = False
        return self._dual_side

    def _position_side_param(self, side: str) -> Optional[str]:
        """
        计算下单需要携带的 positionSide 参数。

        双向持仓模式下：
          - 开多 / 平空 -> LONG
          - 开空 / 平多 -> SHORT
        单向持仓模式下返回 None（此时传 positionSide 会报错）。
        """
        if not self.get_dual_side_position():
            return None
        return "LONG" if side == "BUY" else "SHORT"

    def _close_position_side_param(self, pos_side: str) -> Optional[str]:
        """
        计算平仓 / 保护单需要携带的 positionSide 参数。

        pos_side 是持仓方向（long / short），而不是下单的 BUY/SELL 方向。
        双向持仓模式下，平多要传 LONG，平空要传 SHORT —— 与下单方向相反。
        """
        if not self.get_dual_side_position():
            return None
        return "LONG" if pos_side == "long" else "SHORT"

    # ---------------- 精度 ----------------
    def _load_specs(self):
        """缓存各 symbol 的 stepSize / minQty / minNotional。"""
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
                price_filter = filters.get("PRICE_FILTER", {})
                # 名义金额下限（USDT），市价单也受此限制
                min_notional = filters.get("MIN_NOTIONAL", {}).get("notional", 0)
                try:
                    min_notional = float(min_notional or 0)
                except (TypeError, ValueError):
                    min_notional = 0.0
                # 价格最小变动单位，决定挂单价格允许的小数位数
                try:
                    tick_size = Decimal(str(price_filter.get("tickSize", "0.01")))
                except Exception:
                    tick_size = Decimal("0.01")
                if tick_size <= 0:
                    tick_size = Decimal("0.01")
                try:
                    max_price = float(price_filter.get("maxPrice", 0) or 0)
                except (TypeError, ValueError):
                    max_price = 0.0
                self._specs[sym] = {
                    "stepSize": Decimal(str(lot.get("stepSize", "0.001"))),
                    "minQty": Decimal(str(lot.get("minQty", "0"))),
                    "minNotional": min_notional,
                    "tickSize": tick_size,
                    "maxPrice": max_price,
                }
        except Exception as e:
            log(f"加载合约精度失败: {e}")
        return self._specs

    def round_price(self, symbol: str, price: float) -> float:
        """
        把价格对齐到该合约的 tickSize（最小变动单位）。

        币安要求挂单价格的小数位不能超过 tickSize 允许的位数，
        否则报 -1111 "Precision is over the maximum defined for this asset"。
        例如 LINKUSDT 的 tickSize=0.001，止盈价 14.264102 必须对齐成 14.264。
        """
        if price <= 0:
            return 0.0
        specs = self._load_specs()
        spec = specs.get(symbol)
        if spec is None:
            return round(price, 8)
        tick = spec.get("tickSize", Decimal("0.01"))
        if tick <= 0:
            return round(price, 8)
        try:
            quantized = Decimal(str(price)).quantize(tick, rounding=ROUND_DOWN)
        except Exception:
            return round(price, 8)
        return float(quantized)

    def round_qty(self, symbol: str, qty: float, price: float = 0.0) -> float:
        """
        按 stepSize 向下取整下单数量，并校验 minQty 与 minNotional。
        返回 0 表示不可下单。

        传入 price 时会校验名义金额是否达到交易所的 MIN_NOTIONAL 限制
        （BTCUSDT 当前为 50 USDT），否则币安会拒单。
        """
        if qty <= 0:
            return 0.0
        specs = self._load_specs()
        spec = specs.get(symbol)
        if spec is None:
            return 0.0
        step = spec["stepSize"]
        min_qty = spec["minQty"]
        min_notional = spec.get("minNotional", 0.0)
        if step <= 0:
            return 0.0
        rounded = Decimal(str(qty)).quantize(step, rounding=ROUND_DOWN)
        if rounded < min_qty:
            return 0.0
        # 名义金额不足交易所下限时无法下单
        if min_notional > 0 and price > 0:
            notional = float(rounded) * price
            if notional < min_notional:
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
        """获取交易所实际持仓信息（仅非空持仓）。

        查询失败（网络/限流/超时等）抛 PositionQueryError，绝不返回空列表，
        以免被上层误判为「确认无持仓」而删除本地状态、撤销保护单。
        仅当接口成功返回时，空列表才表示确认无持仓。
        """
        try:
            params = {"symbol": symbol} if symbol else {}
            data = self.client.futures_position_information(**params)
            return [p for p in data if float(p.get("positionAmt", 0) or 0) != 0]
        except Exception as e:
            log(f"获取持仓失败（视为查询未知，保留本地状态）: {e}")
            raise PositionQueryError(str(e)) from e

    def get_position(self, symbol: str) -> Optional[Dict]:
        """获取单个 symbol 的非空持仓；查询失败抛 PositionQueryError。

        返回 None 仅表示接口确认该币种无持仓，不表示查询失败。
        """
        positions = self.get_positions(symbol)
        return positions[0] if positions else None

    def get_actual_entry_price(self, symbol: str, pos_side: str = "") -> float:
        """
        查询交易所侧的实际持仓入场价。

        市价单的下单响应里不保证带 avgPrice（实测为 status=NEW、无 avgPrice），
        必须回查持仓信息才能拿到真实成交均价。

        对冲模式下按 positionSide 精确匹配，避免取到反方向的仓位。
        查询失败返回 0.0，由上层用标记价兜底（已成交开仓不能因此中断）。
        """
        try:
            positions = self.get_positions(symbol)
        except PositionQueryError:
            return 0.0
        if not positions:
            return 0.0
        if self.get_dual_side_position() and pos_side:
            want = "LONG" if pos_side == "long" else "SHORT"
            for p in positions:
                if p.get("positionSide") == want:
                    try:
                        return float(p.get("entryPrice", 0) or 0)
                    except (TypeError, ValueError):
                        return 0.0
            return 0.0
        try:
            return float(positions[0].get("entryPrice", 0) or 0)
        except (TypeError, ValueError):
            return 0.0

    def get_last_fill_price(self, symbol: str, order_id=None) -> float:
        """
        查询某笔订单的成交均价，用于估算平仓盈亏。

        注意：币安的 userTrades 接口在传 limit 时返回的是「最早 N 笔」而非
        「最近 N 笔」，直接取首条会拿到很久以前的成交，导致盈亏算错。
        这里改用下单时间做时间窗口查询，精确定位该订单的成交。
        """
        if order_id is None:
            return 0.0

        # 先拿到该订单的成交时间，再用时间窗口精确查成交明细
        try:
            order = self.client.futures_get_order(symbol=symbol, orderId=order_id)
        except Exception as e:
            log(f"查询订单详情失败 [{symbol}] orderId={order_id}: {e}")
            return 0.0

        ts = order.get("updateTime") or order.get("time")
        if ts is None:
            return 0.0

        try:
            trades = (
                self.client.futures_account_trades(
                    symbol=symbol, startTime=int(ts) - 120000, endTime=int(ts) + 120000,
                    limit=50,
                )
                or []
            )
        except Exception as e:
            log(f"查询成交明细失败 [{symbol}]: {e}")
            return 0.0

        # 优先匹配该订单的成交
        matched = [t for t in trades if str(t.get("orderId", "")) == str(order_id)]
        candidates = matched or trades
        if not candidates:
            return 0.0

        # 取最新一笔
        candidates.sort(key=lambda t: int(t.get("time", 0)), reverse=True)
        try:
            return float(candidates[0].get("price", 0) or 0)
        except (TypeError, ValueError):
            return 0.0

    def get_last_fill_price_fallback(self, symbol: str) -> float:
        """
        查询该 symbol 最近一笔成交的均价（兜底用）。

        不传 limit，让币安返回全部成交记录，再取时间最新的一笔。
        """
        try:
            trades = self.client.futures_account_trades(symbol=symbol) or []
        except Exception as e:
            log(f"查询成交明细失败 [{symbol}]: {e}")
            return 0.0
        if not trades:
            return 0.0
        trades.sort(key=lambda t: int(t.get("time", 0)), reverse=True)
        try:
            return float(trades[0].get("price", 0) or 0)
        except (TypeError, ValueError):
            return 0.0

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
        margin_type = self.get_cross_margin_type()
        try:
            self.client.futures_change_margin_type(symbol=symbol, marginType=margin_type)
        except Exception as e:
            code = getattr(e, "code", None)
            # -4046 No need to change margin type：已经是该模式，忽略
            # -4047 No need to change margin type for isolated
            # -4067 Position side cannot be changed if there exists open orders
            #      （该 symbol 尚有挂单时无法切换保证金模式，属幂等噪音）
            if code not in (-4046, -4047, -4067):
                log(f"设置全仓模式失败(可忽略): {e}")
        try:
            self.client.futures_change_leverage(symbol=symbol, leverage=lever)
            log(f"[{symbol}] 杠杆已设置为 {lever}x (全仓)")
        except Exception as e:
            log(f"设置杠杆失败(可忽略): {e}")

    def get_cross_margin_type(self) -> str:
        """
        返回全仓模式下正确的 marginType 取值。

        币安多资产模式（Multi-Assets Margin）下，全仓取值是 CROSSED，
        而普通单向/对冲持仓模式下是 CROSS。用错会报 -1102。
        """
        if self._multi_assets is not None:
            return "CROSSED" if self._multi_assets else "CROSS"
        try:
            data = self.client.futures_get_multi_assets_mode()
            self._multi_assets = bool(data.get("multiAssetsMargin"))
            if self._multi_assets:
                log("账户为多资产模式，全仓取值使用 CROSSED")
            return "CROSSED" if self._multi_assets else "CROSS"
        except Exception as e:
            log(f"查询多资产模式失败，按普通模式使用 CROSS: {e}")
            self._multi_assets = False
            return "CROSS"

    # ---------------- 下单 ----------------
    def open_position(self, symbol: str, side: str, qty: float) -> Optional[Dict]:
        """
        市价开仓。side: BUY 开多 / SELL 开空。
        返回订单响应，失败返回 None。
        """
        try:
            params = {
                "symbol": symbol,
                "side": side,
                "type": "MARKET",
                "quantity": str(qty),
            }
            # 双向持仓模式下必须显式指定 positionSide，否则报 -4061
            position_side = self._position_side_param(side)
            if position_side:
                params["positionSide"] = position_side
            resp = self.client.futures_create_order(**params)
            log(f"[{symbol}] 开仓成功 {side} 数量={qty} orderId={resp.get('orderId')}")
            self.last_error = ""
            return resp
        except Exception as e:
            self.last_error = str(e)
            log(f"[{symbol}] 开仓失败: {e}")
            return None

    def close_position(
        self, symbol: str, side: str, qty: float, pos_side: str = ""
    ) -> Optional[Dict]:
        """
        市价平仓。side: 平多用 SELL，平空用 BUY。

        双向持仓模式下必须携带 positionSide 指定要平掉的是多仓还是空仓，
        且此时不能再传 reduceOnly（币安会报 -1106）。
        """
        try:
            params = {
                "symbol": symbol,
                "side": side,
                "type": "MARKET",
                "quantity": str(qty),
            }
            position_side = (
                self._close_position_side_param(pos_side) if pos_side else None
            )
            if position_side:
                params["positionSide"] = position_side
            else:
                # 单向持仓模式下用 reduceOnly 限定只平不新开
                params["reduceOnly"] = "true"
            resp = self.client.futures_create_order(**params)
            log(f"[{symbol}] 平仓成功 {side} 数量={qty} orderId={resp.get('orderId')}")
            self.last_error = ""
            return resp
        except Exception as e:
            self.last_error = str(e)
            log(f"[{symbol}] 平仓失败: {e}")
            return None

    # ---------------- 止盈止损 ----------------
    def place_stop_loss(
        self, symbol: str, side: str, stop_price: float, qty: float,
        pos_side: str = "",
    ) -> Optional[int]:
        """
        挂交易所端止损单（STOP_MARKET）。side 为平仓方向。
        返回 algoId，失败返回 None。
        """
        try:
            # 挂单前再按 tickSize 对齐一次，防止外部传入未对齐的价格
            trigger = self.round_price(symbol, stop_price)
            params = {
                "algoType": "CONDITIONAL",
                "symbol": symbol,
                "side": side,
                "type": "STOP_MARKET",
                "quantity": str(qty),
                "triggerPrice": str(trigger),
                "workingType": "MARK_PRICE",
            }
            position_side = (
                self._close_position_side_param(pos_side) if pos_side else None
            )
            if position_side:
                params["positionSide"] = position_side
            else:
                params["reduceOnly"] = "true"
            resp = self.client.futures_create_algo_order(**params)
            algo_id = resp.get("algoId") or resp.get("orderId")
            log(f"[{symbol}] 止损单已挂: {stop_price} (algoId={algo_id})")
            self.last_error = ""
            return algo_id
        except Exception as e:
            self.last_error = str(e)
            log(f"[{symbol}] 挂止损单失败，将降级为本地监控: {e}")
            return None

    def place_take_profit(
        self, symbol: str, side: str, tp_price: float, qty: float,
        pos_side: str = "",
    ) -> Optional[int]:
        """
        挂交易所端止盈单（TAKE_PROFIT_MARKET）。side 为平仓方向。
        返回 algoId，失败返回 None。
        """
        try:
            # 挂单前再按 tickSize 对齐一次，防止外部传入未对齐的价格
            trigger = self.round_price(symbol, tp_price)
            params = {
                "algoType": "CONDITIONAL",
                "symbol": symbol,
                "side": side,
                "type": "TAKE_PROFIT_MARKET",
                "quantity": str(qty),
                "triggerPrice": str(trigger),
                "workingType": "MARK_PRICE",
            }
            position_side = (
                self._close_position_side_param(pos_side) if pos_side else None
            )
            if position_side:
                params["positionSide"] = position_side
            else:
                params["reduceOnly"] = "true"
            resp = self.client.futures_create_algo_order(**params)
            algo_id = resp.get("algoId") or resp.get("orderId")
            log(f"[{symbol}] 止盈单已挂: {tp_price} (algoId={algo_id})")
            self.last_error = ""
            return algo_id
        except Exception as e:
            self.last_error = str(e)
            log(f"[{symbol}] 挂止盈单失败，将降级为本地监控: {e}")
            return None

    def get_open_algo_orders(self, symbol: str) -> List[Dict]:
        """获取某 symbol 的未成交条件单（止盈止损）。

        查询失败抛 AlgoQueryError，不返回空列表，以免上层误判保护单丢失
        而重复挂单（重复挂单会顶替原保护单、放大敞口）。
        """
        try:
            return self.client.futures_get_open_algo_orders(symbol=symbol) or []
        except Exception as e:
            log(f"获取条件单失败 [{symbol}]（视为查询未知，不重复挂单）: {e}")
            raise AlgoQueryError(str(e)) from e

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
        self, side: str, entry_price: float, tp_pct: float, sl_pct: float,
        symbol: str = "",
    ) -> Tuple[float, float]:
        """
        按开仓价计算止盈价与止损价。
        side: long / short
        返回 (stop_price, take_profit_price)

        传入 symbol 时会按该合约的 tickSize 对齐价格，
        否则小数位过多会导致币安拒单（-1111）。
        """
        if side == "long":
            stop = entry_price * (1 - sl_pct / 100)
            tp = entry_price * (1 + tp_pct / 100)
        else:
            stop = entry_price * (1 + sl_pct / 100)
            tp = entry_price * (1 - tp_pct / 100)
        if symbol:
            stop = self.round_price(symbol, stop)
            tp = self.round_price(symbol, tp)
        else:
            stop, tp = round(stop, 8), round(tp, 8)
        return stop, tp
