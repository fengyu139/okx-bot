# -*- coding: utf-8 -*-
"""
AI 新闻驱动交易机器人 —— 主循环。

调度逻辑（混合模式）：
1. 刷新监控池（按 UNIVERSE_REFRESH_HOURS 缓存）
2. 抓取新闻 -> 去重 -> 归类到币种
3. 对有未处理新新闻的币种调用 AI 分析 -> 风控 -> 开仓
4. 已有持仓：检查保护单是否存活、到点让 AI 复查、超时强平

用法：
    # 方式一（推荐，模块方式）
    python3 -m ai_news_bot.main

    # 方式二（直接运行脚本，自动处理包路径）
    python3 ai_news_bot/main.py
"""
import os
import sys
import time
from datetime import datetime, timezone
from typing import Dict, List, Optional

# 直接以脚本方式运行时（python3 ai_news_bot/main.py），包内相对导入会失败，
# 因此先把项目根目录加入 sys.path 并把当前包注册到 sys.modules，再走绝对导入。
if __package__ in (None, ""):
    _PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    if _PROJECT_ROOT not in sys.path:
        sys.path.insert(0, _PROJECT_ROOT)
    __package__ = "ai_news_bot"

from binance.client import Client

from ai_news_bot import config
from ai_news_bot.analyzer import (
    AISignal,
    analyze_news,
    prescreen_macro_news,
    recheck_position,
)
from ai_news_bot.announcement import AnnouncementFetcher
from ai_news_bot.llm_client import DeepSeekClient
from ai_news_bot.logging_setup import log, setup as setup_logging
from ai_news_bot.market_data import MarketDataService
from ai_news_bot.news_source import NewsFetcher, NewsItem
from ai_news_bot.risk import RiskManager
from ai_news_bot.state import Position, StateStore
from ai_news_bot.storage import MongoBackend
from ai_news_bot.trade_log import TradeLogger, refresh_report
from ai_news_bot.trader import AlgoQueryError, PositionQueryError, Trader
from ai_news_bot.universe import Universe


def _parse_iso(value: Optional[str]) -> Optional[datetime]:
    """解析 ISO 时间字符串为带时区的 datetime，失败返回 None。"""
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except (TypeError, ValueError):
        return None


class NewsTradingBot:
    """AI 新闻驱动交易机器人主控。"""

    def __init__(self):
        self.client: Optional[Client] = None
        self.trader: Optional[Trader] = None
        self.universe: Optional[Universe] = None
        self.fetcher = NewsFetcher()
        self.announcement = AnnouncementFetcher()
        self.market_data: Optional[MarketDataService] = None
        self.llm: Optional[DeepSeekClient] = None
        # 统一存储后端：MongoDB 可用则用数据库，否则自动降级本地文件
        self.storage = MongoBackend()
        self.store = StateStore(backend=self.storage)
        self.risk = RiskManager(self.store)
        self.trade_log = TradeLogger(storage=self.storage)

    # ---------------- 初始化 ----------------
    def init(self):
        """初始化各组件。"""
        config.validate()
        setup_logging(config.LOG_FILE_PATH)

        self.client = Client(
            api_key=config.BINANCE_API_KEY,
            api_secret=config.BINANCE_API_SECRET,
            testnet=config.BINANCE_TESTNET,
        )
        self.trader = Trader(self.client)
        self.universe = Universe(self.client)
        self.market_data = MarketDataService(self.client)
        self.llm = DeepSeekClient()

        # 记录初始余额用于计算单日亏损比例
        balance = self.trader.get_balance()
        if balance > 0 and self.store.state.initial_balance <= 0:
            self.store.state.initial_balance = balance
            log(f"记录初始余额: {balance:.2f} USDT")

        # 启动对账：以交易所实际持仓为准，补录本地缺失状态（查询失败则保留本地状态）
        self.reconcile_positions()
        self.store.save()

        log(
            f"AI 新闻机器人初始化完成 | 模式={'测试网' if config.BINANCE_TESTNET else '实盘'} "
            f"| 模型={config.LLM_PROVIDER}/{config.LLM_MODEL} | 杠杆={config.AI_LEVERAGE}x "
            f"| 仓位分配=可用余额按剩余持仓名额均分 "
            f"| 行情验证={'开启' if config.MARKET_VALIDATION_ENABLED else '关闭'}"
        )

    # ---------------- 宏观消息预筛 ----------------
    def _macro_base_asset(self) -> str:
        """宏观信号的标的基础币（默认 BTC）。"""
        symbol = config.MACRO_TRADE_SYMBOL.upper()
        return symbol[:-4] if symbol.endswith("USDT") else symbol

    def prescreen_macro(self, macro_news: List[NewsItem]) -> List[NewsItem]:
        """
        对宏观新闻做 AI 预筛，返回对币圈有实质影响的条目。

        只对未处理过的新宏观新闻调用 AI，避免每轮重复消耗。
        预筛失败时保守返回空列表（宁可漏单不可乱单）。
        """
        if not macro_news or self.llm is None:
            return []

        # 只处理未见过的新宏观新闻
        fresh = [n for n in macro_news if not self.store.is_news_processed(n.fingerprint)]
        if not fresh:
            return []

        try:
            relevant = prescreen_macro_news(self.llm, fresh)
        except Exception as e:
            log(f"宏观消息预筛异常: {e}")
            self.trade_log.record_error("prescreen_macro", str(e))
            return []

        # 预筛完成后才标记已处理：被筛掉的新闻下次仍可重新评估
        for item in fresh:
            self.store.mark_news_processed(item.fingerprint)

        # 记录 AI 成本
        if relevant:
            cost = relevant[0].cost
            self.store.state.ai_call_count += 1
            self.store.state.ai_total_cost += cost

        kept = [m.news_item for m in relevant]
        if kept:
            self.trade_log.record_news(config.MACRO_TRADE_SYMBOL, kept)
        return kept

    # ---------------- 新闻驱动的开仓 ----------------
    def handle_news_signals(self, news_by_symbol: Dict[str, List[NewsItem]]):
        """对每个有未处理新新闻的币种调用 AI 并尝试开仓。"""
        if self.llm is None or self.trader is None or self.universe is None:
            return

        for base_asset, items in news_by_symbol.items():
            if not items:
                continue
            # 只处理监控池内的币种；宏观标的是例外（BTC 等主流币恒定可交易）
            symbol = self.universe.symbol_for_base(base_asset)
            is_macro_target = base_asset.upper() == self._macro_base_asset()
            if not symbol and is_macro_target:
                symbol = config.MACRO_TRADE_SYMBOL.upper()
                log(f"宏观标的 {symbol} 不在监控池内，仍按固定标的处理")
            if not symbol:
                continue
            # 已持仓的币种不再开新仓
            if symbol in self.store.state.positions:
                continue

            # 宏观新闻已在预筛阶段标记为已处理，本轮直接参与分析；
            # 个股新闻需要按「未处理过」过滤
            macro_items = [i for i in items if i.is_macro]
            symbol_items = [i for i in items if not i.is_macro]
            fresh_items = [
                i for i in symbol_items
                if not self.store.is_news_processed(i.fingerprint)
            ]
            if not fresh_items and not macro_items:
                continue

            # 标记个股新闻为已处理，避免重复分析同一批新闻
            for item in fresh_items:
                self.store.mark_news_processed(item.fingerprint)

            analyze_items = fresh_items + macro_items
            analyze_items.sort(key=lambda x: x.published_at, reverse=True)

            # 记录新闻到流水
            self.trade_log.record_news(symbol, analyze_items)

            market = self.universe.get_market(symbol)
            signal = analyze_news(self.llm, symbol, analyze_items, market)

            # 记录 AI 判断到流水
            self.trade_log.record_signal(signal)

            # 记录 AI 成本
            self.store.state.ai_call_count += 1
            self.store.state.ai_total_cost += signal.cost

            if not signal.is_tradeable:
                log(f"[{symbol}] 观望：{signal.reasoning}")
                self.trade_log.record_risk_reject(symbol, f"观望：{signal.reasoning}", signal.to_dict())
                continue

            self.try_open_position(symbol, signal)

    def maybe_reverse_after_tp(self, signal: AISignal):
        """同一币种 N 小时内止盈平仓过，则把本次信号方向反过来。

        每个止盈事件只生效一次：若止盈之后已经又开过仓
        （last_trade_time 晚于止盈时间），说明已反手过，不再翻转。
        """
        if not config.AI_TP_REVERSE_ENABLED:
            return
        record = self.store.state.last_tp_close.get(signal.symbol)
        if not record:
            return

        tp_time = _parse_iso(record.get("time"))
        if tp_time is None:
            return
        now = datetime.now(timezone.utc)
        hours = (now - tp_time).total_seconds() / 3600
        if hours > config.AI_TP_REVERSE_HOURS:
            return

        last_trade = _parse_iso(self.store.state.last_trade_time.get(signal.symbol))
        if last_trade is not None and last_trade >= tp_time:
            return

        if signal.action not in ("LONG", "SHORT"):
            return
        original = signal.action
        signal.action = "SHORT" if original == "LONG" else "LONG"
        log(
            f"[{signal.symbol}] 止盈后反手：上次止盈仓位={record.get('side')} "
            f"({hours:.1f} 小时前)，信号方向 {original} -> {signal.action}"
        )

    def maybe_reverse_by_12h_change(self, signal: AISignal):
        """12h 涨跌幅反向：顺势且已走过头时改开反向。

        信号看多（LONG）但该币 12h 已涨超阈值 -> 改开空；
        信号看空（SHORT）但 12h 已跌超阈值 -> 改开多。
        涨跌幅不足阈值，或方向本就逆势（如大涨后看空），保持原方向。
        """
        if not config.AI_12H_REVERSE_ENABLED:
            return
        if signal.action not in ("LONG", "SHORT"):
            return
        if self.market_data is None:
            return
        change = self.market_data.get_change_pct(signal.symbol, hours=12)
        threshold = config.AI_12H_REVERSE_THRESHOLD_PCT
        if threshold <= 0:
            return

        reversal = ""
        if signal.action == "LONG" and change >= threshold:
            reversal = "SHORT"
        elif signal.action == "SHORT" and change <= -threshold:
            reversal = "LONG"
        if not reversal:
            return

        original = signal.action
        signal.action = reversal
        log(
            f"[{signal.symbol}] 12h 涨跌幅反手：12h={change:+.2f}% 超过 ±{threshold:.1f}%，"
            f"信号方向 {original} -> {signal.action}"
        )

    def try_open_position(self, symbol: str, signal: AISignal):
        """风控 + 行情验证通过后开仓并挂止盈止损。"""
        if self.trader is None or self.risk is None:
            return

        # 止盈后反手：必须在风控/行情验证/止盈止损计算之前完成，
        # 保证后续全部按反手后的方向执行
        self.maybe_reverse_after_tp(signal)
        # 12h 涨跌幅反向：同样在下单前完成
        self.maybe_reverse_by_12h_change(signal)

        balance = self.trader.get_balance()
        decision = self.risk.check_open(signal, balance)
        if not decision.allowed:
            log(f"[{symbol}] 风控拒绝：{decision.reason}")
            self.trade_log.record_risk_reject(symbol, decision.reason, signal.to_dict())
            return

        # ---- 行情验证（硬性拦截）----
        # 新闻面只是候选，盘面是裁判：条件不满足则拒绝开仓
        if config.MARKET_VALIDATION_ENABLED and self.market_data is not None:
            snap = self.market_data.validate(symbol, signal.action)
            if not snap.passed:
                reason = "、".join(snap.failed)
                log(f"[{symbol}] 行情验证未通过，拒绝开仓：{reason}")
                self.trade_log.record_market_reject(symbol, reason, snap.to_dict())
                return

        price = self.trader.get_mark_price(symbol)
        if price <= 0:
            log(f"[{symbol}] 无法获取价格，跳过开仓")
            return

        # 按风控给出的仓位比例计算数量
        margin = balance * decision.position_ratio
        notional = margin * config.AI_LEVERAGE
        qty = self.trader.round_qty(symbol, notional / price, price)
        if qty <= 0:
            log(f"[{symbol}] 计算数量不足最小下单量（名义需≥50 USDT），跳过开仓")
            return

        side = "BUY" if signal.action == "LONG" else "SELL"
        pos_side = "long" if signal.action == "LONG" else "short"

        log(
            f"🚀 [{symbol}] 开{('多' if pos_side == 'long' else '空')}下单 | "
            f"置信度={signal.confidence:.2f} 情绪={signal.sentiment} 风险={signal.risk_level} | "
            f"保证金≈{margin:.2f} USDT x{config.AI_LEVERAGE}倍 -> 名义≈{notional:.2f} USDT 数量={qty}"
        )
        log(f"    依据: {signal.reasoning}")

        self.trader.setup_leverage(symbol, config.AI_LEVERAGE)
        resp = self.trader.open_position(symbol, side, qty)
        if resp is None:
            log(f"[{symbol}] 开仓失败")
            self.trade_log.record_order_failed(
                symbol,
                "开仓",
                self.trader.last_error or "未知错误",
                {
                    "side": side,
                    "quantity": qty,
                    "confidence": signal.confidence,
                    "reasoning": signal.reasoning[:200],
                },
            )
            return

        # 以实际成交价为准计算止盈止损
        # 注意：市价单的下单响应可能不带 avgPrice（实测 status=NEW 无该字段），
        # 此时回查交易所持仓信息拿真实成交均价。
        entry_price = float(resp.get("avgPrice") or 0)
        if entry_price <= 0:
            entry_price = self.trader.get_actual_entry_price(symbol, pos_side)
        if entry_price <= 0:
            entry_price = price

        stop_price, tp_price = self.trader.compute_stop_take_profit(
            pos_side, entry_price, signal.take_profit_pct, signal.stop_loss_pct, symbol
        )

        # 止盈止损执行方式：
        # - local（默认）：不挂交易所条件单，由程序按标记价格监控后手动市价平仓，
        #   这样平仓成交价、盈亏都能完整写入流水与统计。
        # - exchange：挂交易所 STOP_MARKET / TAKE_PROFIT_MARKET 条件单，
        #   条件单成交后本地不会记录盈亏。
        close_side = "SELL" if pos_side == "long" else "BUY"
        sl_id = None
        tp_id = None
        if config.TPSL_MODE == "exchange":
            sl_id = self.trader.place_stop_loss(symbol, close_side, stop_price, qty, pos_side)
            if sl_id is None:
                self.trade_log.record_order_failed(
                    symbol,
                    "挂止损单",
                    self.trader.last_error or "未知错误",
                    {"stop_price": stop_price, "quantity": qty, "degraded": "本地监控"},
                )
            tp_id = self.trader.place_take_profit(symbol, close_side, tp_price, qty, pos_side)
            if tp_id is None:
                self.trade_log.record_order_failed(
                    symbol,
                    "挂止盈单",
                    self.trader.last_error or "未知错误",
                    {"take_profit_price": tp_price, "quantity": qty, "degraded": "本地监控"},
                )

        position = Position(
            symbol=symbol,
            side=pos_side,
            entry_price=entry_price,
            quantity=qty,
            leverage=config.AI_LEVERAGE,
            open_time=datetime.now(timezone.utc).isoformat(),
            confidence=signal.confidence,
            reasoning=signal.reasoning,
            ai_stop_price=stop_price,
            ai_tp_price=tp_price,
            sl_order_id=sl_id,
            tp_order_id=tp_id,
            ai_holding_hours=signal.holding_hours,
        )
        # 本地监控价位：local 模式必填；exchange 模式仅在挂单失败时降级使用
        if sl_id is None:
            position.local_stop_price = stop_price
        if tp_id is None:
            position.local_tp_price = tp_price

        self.store.add_position(position)
        # 成交后立即落盘：进程在本轮结束前崩溃/重启也不丢这条持仓状态
        self.store.save()
        self.risk.record_open(symbol)
        log(
            f"✅ [{symbol}] 持仓建立 | 入场价={entry_price} 止损={stop_price} 止盈={tp_price} "
            f"| 止盈止损: {'交易所条件单' if sl_id and tp_id else '本地监控 + 手动平仓'}"
        )
        self.trade_log.record_open(
            symbol,
            {
                "side": pos_side,
                "entry_price": entry_price,
                "quantity": qty,
                "leverage": config.AI_LEVERAGE,
                "margin": round(margin, 2),
                "notional": round(notional, 2),
                "stop_price": stop_price,
                "take_profit_price": tp_price,
                "sl_order_id": sl_id,
                "tp_order_id": tp_id,
                "confidence": signal.confidence,
                "impact": signal.impact,
                "credibility": signal.credibility,
                "timeliness": signal.timeliness,
                "news_type": signal.news_type,
                "driver": signal.driver,
                "reasoning": signal.reasoning,
                "order_id": resp.get("orderId"),
            },
        )

    # ---------------- 持仓对账（以交易所实际持仓为准） ----------------
    def reconcile_positions(self) -> bool:
        """用交易所实际持仓对账本地状态。

        - 查询成功：本地缺失的实际仓位补录（止盈止损按默认比例生成，
          下一轮持仓管理会挂交易所保护单）；本地与数量/入场价不一致的校正；
          本地有、交易所确认无的删除并撤残留条件单。
        - 查询失败：返回 False，完整保留本地状态，绝不删仓、不撤保护单。

        返回 True 表示对账成功，False 表示查询未知（本地状态未动）。
        """
        if self.trader is None:
            return False
        try:
            actual_list = self.trader.get_positions()
        except PositionQueryError:
            log("⚠️ 持仓对账查询失败，本轮保留本地持仓状态、不做任何清理")
            self.trade_log.record_error("reconcile_positions", "持仓查询失败，保留本地状态")
            return False

        dual = self.trader.get_dual_side_position()
        actual_by_symbol = {}
        for p in actual_list or []:
            sym = p.get("symbol")
            if not sym:
                continue
            amt = float(p.get("positionAmt", 0) or 0)
            if amt == 0:
                continue
            actual_by_symbol[sym] = p

        # 1) 交易所确认无仓而本地有的：删除本地记录并撤销残留条件单
        #    （此处查询已成功，空仓是可信结论，与查询失败严格区分）
        for sym in list(self.store.state.positions.keys()):
            if sym not in actual_by_symbol:
                log(f"[{sym}] 对账确认交易所无持仓，清理本地状态")
                self.trader.cancel_all_algo_orders(sym)
                self.store.remove_position(sym)

        # 2) 以实际仓位为准：补录缺失 / 校正数量、入场价、方向
        for sym, p in actual_by_symbol.items():
            amt = float(p.get("positionAmt", 0) or 0)
            if dual:
                ps = str(p.get("positionSide", "")).upper()
                side = "long" if ps == "LONG" else "short" if ps == "SHORT" else (
                    "long" if amt > 0 else "short"
                )
            else:
                side = "long" if amt > 0 else "short"
            qty = abs(amt)
            entry = float(p.get("entryPrice", 0) or 0)

            existing = self.store.get_position(sym)
            if existing is not None:
                if side != existing.side:
                    log(f"[{sym}] 对账方向修正: 本地={existing.side} -> 实际={side}")
                    existing.side = side
                existing.quantity = qty
                if entry > 0:
                    existing.entry_price = entry
                # local 模式必须保证有本地监控价位，否则止盈止损失效
                if config.TPSL_MODE != "exchange":
                    # 清掉旧的交易所条件单，避免它在本地监控之前成交、
                    # 导致平仓价与盈亏无法记录
                    if existing.sl_order_id or existing.tp_order_id:
                        log(f"[{sym}] local 模式：撤销旧交易所条件单，改为本地监控")
                        self.trader.cancel_all_algo_orders(sym)
                        existing.sl_order_id = None
                        existing.tp_order_id = None
                    if not existing.local_stop_price:
                        existing.local_stop_price = existing.ai_stop_price
                    if not existing.local_tp_price:
                        existing.local_tp_price = existing.ai_tp_price
                continue

            # 本地缺失：补录。开仓时间尽量取交易所更新时间，还原大致持仓时长
            open_time = datetime.now(timezone.utc)
            upd = p.get("updateTime")
            if upd:
                try:
                    open_time = datetime.fromtimestamp(int(upd) / 1000, timezone.utc)
                except Exception:
                    pass
            if entry <= 0:
                entry = self.trader.get_mark_price(sym)
            stop_price, tp_price = self.trader.compute_stop_take_profit(
                side, entry, 5.0, 3.0, sym
            )
            adopted = Position(
                symbol=sym,
                side=side,
                entry_price=entry,
                quantity=qty,
                leverage=config.AI_LEVERAGE,
                open_time=open_time.isoformat(),
                confidence=0.0,
                reasoning="交易所对账补录（本地状态缺失，以实际持仓为准）",
                ai_stop_price=stop_price,
                ai_tp_price=tp_price,
                local_stop_price=stop_price,
                local_tp_price=tp_price,
                ai_holding_hours=config.AI_MAX_HOLD_HOURS,
            )
            self.store.add_position(adopted)
            log(
                f"🔁 [{sym}] 对账补录实际持仓: {side} qty={qty} entry={entry} "
                f"止损={stop_price} 止盈={tp_price}（本地下轮起监控）"
            )
            self.trade_log.record(
                "info",
                sym,
                {"event": "reconcile_adopt", "side": side, "quantity": qty, "entry_price": entry},
                "对账补录交易所实际持仓",
            )
        return True

    # ---------------- 持仓管理 ----------------
    def manage_positions(self, news_by_symbol: Dict[str, List[NewsItem]]):
        """检查持仓：保护单存活、本地 TP/SL、超时强平、AI 复查。"""
        if self.trader is None:
            return

        for symbol in list(self.store.state.positions.keys()):
            pos = self.store.get_position(symbol)
            if pos is None:
                continue
            try:
                self.manage_single_position(pos, news_by_symbol)
            except PositionQueryError:
                # 查询未知：保留本地状态与保护单，跳过本币种本轮管理，下轮重试
                log(f"[{symbol}] 持仓查询失败，跳过本轮管理并保留本地状态")
                continue
            except Exception as e:
                log(f"[{symbol}] 持仓管理异常: {e}")

    def manage_single_position(self, pos: Position, news_by_symbol: Dict[str, List[NewsItem]]):
        """单个持仓的完整检查。

        以交易所实际持仓为准：接口查询成功且确无仓位才允许清理本地状态。
        查询失败抛 PositionQueryError，由 manage_positions 捕获后保留状态、
        不撤保护单、跳过本轮管理。
        """
        actual = self.trader.get_position(pos.symbol)
        if actual is None:
            # 能走到这里说明查询已成功返回（失败会抛异常），空仓结论可信
            log(f"[{pos.symbol}] 接口确认交易所无持仓，清理本地状态")
            self.trader.cancel_all_algo_orders(pos.symbol)
            self.store.remove_position(pos.symbol)
            return

        pos_raw = float(actual.get("positionAmt", 0))
        current_qty = abs(pos_raw)
        if current_qty <= 0:
            self.store.remove_position(pos.symbol)
            return
        # 以交易所实际数量/入场价校正本地记录，避免报告与实际不一致
        pos.quantity = current_qty
        actual_entry = float(actual.get("entryPrice", 0) or 0)
        if actual_entry > 0:
            pos.entry_price = actual_entry

        entry_price = float(actual.get("entryPrice", 0)) or pos.entry_price
        mark_price = self.trader.get_mark_price(pos.symbol)
        if mark_price <= 0:
            return

        # 1. 保护单检查：exchange 模式才维护交易所条件单；
        #    local 模式按标记价格本地监控，触发后手动市价平仓（可完整记录盈亏）
        if config.TPSL_MODE == "exchange":
            self.ensure_protection_orders(pos, actual, current_qty)

        # 2. 本地监控止盈止损（local 模式为唯一执行方式）
        if pos.local_stop_price or pos.local_tp_price:
            if self.check_local_tpsl(pos, current_qty, mark_price):
                return

        # 3. 超时强平
        open_time = pos.open_time
        try:
            opened = datetime.fromisoformat(open_time)
            if opened.tzinfo is None:
                opened = opened.replace(tzinfo=timezone.utc)
        except (TypeError, ValueError):
            opened = datetime.now(timezone.utc)

        hold_hours = (datetime.now(timezone.utc) - opened).total_seconds() / 3600
        # 持仓上限取 AI 建议时长与全局上限中的较小者
        max_hold = min(
            float(pos.ai_holding_hours or config.AI_MAX_HOLD_HOURS),
            float(config.AI_MAX_HOLD_HOURS),
        )
        if hold_hours >= max_hold:
            log(f"⏰ [{pos.symbol}] 持仓 {hold_hours:.1f} 小时，超过上限 {max_hold:.1f} 小时，强制平仓")
            self.close_position(pos, current_qty, reason="超时强平")
            return

        # 4. AI 复查
        self.maybe_recheck_with_ai(pos, news_by_symbol, current_qty, mark_price, entry_price)

    def ensure_protection_orders(self, pos: Position, actual: Dict, qty: float):
        """确保止盈止损保护单仍然存在，不存在则重新挂上（仅 exchange 模式使用）。"""
        try:
            open_algo = self.trader.get_open_algo_orders(pos.symbol)
        except AlgoQueryError:
            # 查询未知 ≠ 无保护单：保留原订单 ID，不重复挂单，下轮重试
            log(f"[{pos.symbol}] 条件单查询失败，跳过保护单检查并保留原订单")
            return

        alive_ids = set()
        for o in open_algo:
            oid = o.get("algoId") or o.get("orderId")
            if oid is not None:
                alive_ids.add(oid)

        entry_price = float(actual.get("entryPrice", 0)) or pos.entry_price
        close_side = "SELL" if pos.side == "long" else "BUY"

        # 止损单丢失则重挂
        if pos.sl_order_id and pos.sl_order_id not in alive_ids:
            log(f"[{pos.symbol}] 止损单已失效，重新挂上")
            pos.sl_order_id = self.trader.place_stop_loss(
                pos.symbol, close_side, pos.ai_stop_price, qty, pos.side
            )
            if pos.sl_order_id is None:
                pos.local_stop_price = pos.ai_stop_price
                self.trade_log.record_order_failed(
                    pos.symbol,
                    "重挂止损单",
                    self.trader.last_error or "未知错误",
                    {"stop_price": pos.ai_stop_price, "quantity": qty},
                )
        elif not pos.sl_order_id:
            pos.sl_order_id = self.trader.place_stop_loss(
                pos.symbol, close_side, pos.ai_stop_price, qty, pos.side
            )
            if pos.sl_order_id is None:
                pos.local_stop_price = pos.ai_stop_price
                self.trade_log.record_order_failed(
                    pos.symbol,
                    "挂止损单",
                    self.trader.last_error or "未知错误",
                    {"stop_price": pos.ai_stop_price, "quantity": qty},
                )

        # 止盈单丢失则重挂
        if pos.tp_order_id and pos.tp_order_id not in alive_ids:
            log(f"[{pos.symbol}] 止盈单已失效，重新挂上")
            pos.tp_order_id = self.trader.place_take_profit(
                pos.symbol, close_side, pos.ai_tp_price, qty, pos.side
            )
            if pos.tp_order_id is None:
                pos.local_tp_price = pos.ai_tp_price
                self.trade_log.record_order_failed(
                    pos.symbol,
                    "重挂止盈单",
                    self.trader.last_error or "未知错误",
                    {"take_profit_price": pos.ai_tp_price, "quantity": qty},
                )
        elif not pos.tp_order_id:
            pos.tp_order_id = self.trader.place_take_profit(
                pos.symbol, close_side, pos.ai_tp_price, qty, pos.side
            )
            if pos.tp_order_id is None:
                pos.local_tp_price = pos.ai_tp_price
                self.trade_log.record_order_failed(
                    pos.symbol,
                    "挂止盈单",
                    self.trader.last_error or "未知错误",
                    {"take_profit_price": pos.ai_tp_price, "quantity": qty},
                )

    def check_local_tpsl(self, pos: Position, qty: float, mark_price: float) -> bool:
        """按标记价格检查止盈止损，触发则手动市价平仓。

        返回 True 表示已触发平仓（调用方应结束本轮该仓位处理）。
        """
        if pos.side == "long":
            if pos.local_stop_price and mark_price <= pos.local_stop_price:
                log(f"🛑 [{pos.symbol}] 本地止损触发: {mark_price} <= {pos.local_stop_price}")
                self.close_position(pos, qty, reason="止损", was_stop_loss=True)
                return True
            if pos.local_tp_price and mark_price >= pos.local_tp_price:
                log(f"🎯 [{pos.symbol}] 本地止盈触发: {mark_price} >= {pos.local_tp_price}")
                self.close_position(pos, qty, reason="止盈")
                return True
        else:
            if pos.local_stop_price and mark_price >= pos.local_stop_price:
                log(f"🛑 [{pos.symbol}] 本地止损触发: {mark_price} >= {pos.local_stop_price}")
                self.close_position(pos, qty, reason="止损", was_stop_loss=True)
                return True
            if pos.local_tp_price and mark_price <= pos.local_tp_price:
                log(f"🎯 [{pos.symbol}] 本地止盈触发: {mark_price} <= {pos.local_tp_price}")
                self.close_position(pos, qty, reason="止盈")
                return True
        return False

    def maybe_recheck_with_ai(
        self,
        pos: Position,
        news_by_symbol: Dict[str, List[NewsItem]],
        qty: float,
        mark_price: float,
        entry_price: float,
    ):
        """到点就让 AI 复查持仓逻辑是否反转。

        前置条件：仓位必须处于盈利状态才允许 AI 复查触发平仓。
        亏损时不调用 AI 复查，避免在浮亏阶段被消息面噪音误判反转而平仓，
        亏损仓位只交给止损单、本地止损和超时强平处理。
        """
        if self.llm is None or self.universe is None:
            return

        is_profit = (
            entry_price > 0
            and mark_price > 0
            and (
                (pos.side == "long" and mark_price > entry_price)
                or (pos.side == "short" and mark_price < entry_price)
            )
        )
        if not is_profit:
            return

        now = datetime.now(timezone.utc)
        last_recheck = None
        if pos.last_recheck:
            try:
                last_recheck = datetime.fromisoformat(pos.last_recheck)
                if last_recheck.tzinfo is None:
                    last_recheck = last_recheck.replace(tzinfo=timezone.utc)
            except (TypeError, ValueError):
                last_recheck = None

        if last_recheck is not None:
            elapsed_min = (now - last_recheck).total_seconds() / 60
            if elapsed_min < config.AI_RECHECK_INTERVAL_MIN:
                return

        base_asset = pos.symbol[:-4]
        items = news_by_symbol.get(base_asset, [])
        if not items:
            return

        decision = recheck_position(
            self.llm,
            pos.symbol,
            pos.side,
            entry_price,
            mark_price,
            pos.ai_stop_price,
            pos.ai_tp_price,
            items,
        )
        self.store.state.ai_call_count += 1
        self.store.state.ai_total_cost += decision.cost
        pos.last_recheck = now.isoformat()

        if decision.should_close:
            # AI 调用期间价格可能已转亏，决策执行前再以最新标记价复核一次
            latest_price = self.trader.get_mark_price(pos.symbol)
            still_profit = (
                latest_price > 0
                and (
                    (pos.side == "long" and latest_price > entry_price)
                    or (pos.side == "short" and latest_price < entry_price)
                )
            )
            if not still_profit:
                log(f"[{pos.symbol}] AI 复查曾判定反转，但当前已转为亏损，取消复查平仓")
                self.trade_log.record(
                    "info",
                    pos.symbol,
                    {
                        "event": "recheck",
                        "should_close": False,
                        "skipped_close": True,
                        "confidence": decision.confidence,
                        "reasoning": decision.reasoning,
                    },
                    f"AI 复查反转已被盈利条件拦截: {decision.reasoning}",
                )
                return
            log(f"🔄 [{pos.symbol}] AI 判定持仓逻辑已反转，平仓")
            self.trade_log.record(
                "info",
                pos.symbol,
                {
                    "event": "recheck",
                    "should_close": True,
                    "confidence": decision.confidence,
                    "reasoning": decision.reasoning,
                },
                f"AI 复查反转: {decision.reasoning}",
            )
            self.close_position(pos, qty, reason="AI 复查反转")
        else:
            log(f"[{pos.symbol}] AI 复查维持持仓")
            self.trade_log.record(
                "info",
                pos.symbol,
                {
                    "event": "recheck",
                    "should_close": False,
                    "confidence": decision.confidence,
                    "reasoning": decision.reasoning,
                },
                f"AI 复查维持: {decision.reasoning}",
            )

    def close_position(self, pos: Position, qty: float, reason: str = "", was_stop_loss: bool = False):
        """平仓并清理状态。"""
        if self.trader is None:
            return
        side = "SELL" if pos.side == "long" else "BUY"

        # 先撤掉保护单，避免平仓后残留裸单
        self.trader.cancel_all_algo_orders(pos.symbol)

        resp = self.trader.close_position(pos.symbol, side, qty, pos.side)
        if resp is None:
            log(f"[{pos.symbol}] 平仓失败，保留持仓状态待下轮重试")
            self.trade_log.record_order_failed(
                pos.symbol,
                "平仓",
                self.trader.last_error or "未知错误",
                {"reason": reason, "side": pos.side, "quantity": qty},
            )
            return

        # 计算本次盈亏（按成交价估算）
        # 市价单的下单响应可能不带 avgPrice，优先回查实际成交明细
        avg_price = float(resp.get("avgPrice") or 0)
        if avg_price <= 0:
            avg_price = self.trader.get_last_fill_price(pos.symbol, resp.get("orderId"))
        if avg_price <= 0:
            avg_price = self.trader.get_last_fill_price_fallback(pos.symbol)
        exit_price = avg_price if avg_price > 0 else self.trader.get_mark_price(pos.symbol)
        pnl = 0.0
        if exit_price > 0 and pos.entry_price > 0:
            if pos.side == "long":
                pnl = (exit_price - pos.entry_price) * qty
            else:
                pnl = (pos.entry_price - exit_price) * qty
            self.risk.record_close(pos.symbol, pnl, was_stop_loss=was_stop_loss)
            log(
                f"{'🛑' if was_stop_loss else '📤'} [{pos.symbol}] 平仓完成（{reason}）| "
                f"入场={pos.entry_price} 出场={exit_price} 盈亏≈{pnl:+.2f} USDT"
            )
        else:
            self.risk.record_close(pos.symbol, 0.0, was_stop_loss=was_stop_loss)
            log(f"📤 [{pos.symbol}] 平仓完成（{reason}）")

        # 止盈平仓记录：供「止盈后反手」在 N 小时内翻转下次开仓方向
        if reason == "止盈":
            self.store.state.last_tp_close[pos.symbol] = {
                "side": pos.side,
                "time": datetime.now(timezone.utc).isoformat(),
            }
            log(
                f"[{pos.symbol}] 已记录止盈平仓（{pos.side}），"
                f"{config.AI_TP_REVERSE_HOURS} 小时内的下次开仓将反向"
            )

        self.trade_log.record_close(
            pos.symbol,
            {
                "reason": reason,
                "entry_price": pos.entry_price,
                "exit_price": exit_price,
                "quantity": qty,
                "pnl": round(pnl, 4),
                "side": pos.side,
                "was_stop_loss": was_stop_loss,
                "confidence": pos.confidence,
                "reasoning": pos.reasoning,
            },
        )

        self.store.remove_position(pos.symbol)

    # ---------------- 主循环 ----------------
    def run_once(self):
        """执行一轮完整流程。"""
        if self.universe is None or self.trader is None:
            return

        # 1. 刷新监控池
        self.universe.refresh()

        # 2. 抓取新闻并按币种归类（RSS + CryptoPanic + 币安公告）
        all_news = self.fetcher.fetch_all()

        # 2b. 币安官方公告（上币/下币/合约上线）
        if config.ANNOUNCEMENT_ENABLED:
            try:
                announcements = self.announcement.fetch()
            except Exception as e:
                log(f"公告采集异常: {e}")
                self.trade_log.record_error("announcement", str(e))
                announcements = []
            # 公告与新闻去重后合并
            existing = {n.fingerprint for n in all_news}
            for ann in announcements:
                if ann.fingerprint not in existing:
                    all_news.append(ann)
                    existing.add(ann.fingerprint)

        news_by_symbol: Dict[str, List[NewsItem]] = {}
        pool_bases = set(self.universe.get_base_assets())
        macro_news: List[NewsItem] = []
        for item in all_news:
            # 宏观/行业级新闻不含币种代码，单独收集走 AI 预筛
            if item.is_macro:
                macro_news.append(item)
                continue
            for sym in item.symbols:
                if sym not in pool_bases:
                    continue
                news_by_symbol.setdefault(sym, []).append(item)

        # 按时间倒序，保证最新消息排在前面
        for items in news_by_symbol.values():
            items.sort(key=lambda x: x.published_at, reverse=True)

        if news_by_symbol:
            log(
                f"本轮命中监控池的新闻: "
                + ", ".join(f"{k}({len(v)}条)" for k, v in news_by_symbol.items())
            )
        else:
            log("本轮无命中监控池的新鲜新闻")

        # 2c. 宏观消息 AI 预筛：筛出对币圈有实质影响的条目
        relevant_macro = self.prescreen_macro(macro_news)

        # 2d. 把宏观消息并入宏观标的（默认 BTCUSDT）的新闻集合，一并分析
        if relevant_macro:
            macro_base = self._macro_base_asset()
            macro_items = news_by_symbol.setdefault(macro_base, [])
            merged = {n.fingerprint for n in macro_items}
            for item in relevant_macro:
                if item.fingerprint not in merged:
                    macro_items.append(item)
                    merged.add(item.fingerprint)
            macro_items.sort(key=lambda x: x.published_at, reverse=True)
            log(
                f"宏观消息并入 {config.MACRO_TRADE_SYMBOL}: "
                f"新增 {len(relevant_macro)} 条（该标的共 {len(macro_items)} 条）"
            )

        # 3. 以交易所实际持仓对账（查询失败则保留本地状态，绝不据此删仓）
        self.reconcile_positions()

        # 4. 新闻驱动的开仓
        self.handle_news_signals(news_by_symbol)

        # 5. 持仓管理
        self.manage_positions(news_by_symbol)

        # 5. 保存状态
        self.store.save()

        # 6. 刷新 HTML 监控报告
        if config.REPORT_ENABLED:
            path = refresh_report(self.store.state, self.trade_log.records)
            if path:
                log(f"监控报告已刷新: {path}")

    def run_forever(self):
        """主循环。"""
        log(
            f"AI 新闻机器人启动 | 轮询间隔 {config.NEWS_POLL_INTERVAL_SEC}s "
            f"| 最低置信度 {config.AI_MIN_CONFIDENCE} "
            f"| 最大同时持仓 {config.AI_MAX_CONCURRENT_POSITIONS}"
        )
        while True:
            started = time.time()
            try:
                self.run_once()
            except Exception as e:
                log(f"本轮异常: {e}")
                self.trade_log.record_error("run_once", str(e))
            # 扣除本轮耗时，保证轮询间隔稳定
            elapsed = time.time() - started
            time.sleep(max(1.0, config.NEWS_POLL_INTERVAL_SEC - elapsed))


def main():
    bot = NewsTradingBot()
    try:
        bot.init()
    except Exception as e:
        log(f"初始化失败: {e}")
        return 1

    try:
        bot.run_forever()
    except KeyboardInterrupt:
        log("收到中断信号，准备退出")
        bot.store.save()
    except Exception as e:
        log(f"主循环异常退出: {e}")
        bot.store.save()
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
