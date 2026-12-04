# -*- coding: utf-8 -*-
"""
Binance 币安永续合约策略：8 小时涨跌超 7% 反向开单，止盈 6%，止损 5%，最长持仓 3 天。

规则（与 okx_contract_strategy.py 完全一致）：
- 最近 8 小时内涨幅 >= 7.9% -> 开空，10 倍杠杆，仓位 = 账户余额的 2/3（名义价值）
- 最近 8 小时内跌幅 >= 7.9% -> 开多，10 倍杠杆，仓位 = 账户余额的 2/3
- 止盈 6%，止损 5%（按开仓价计算）
- 持仓超过 3 天强制平仓

市场：Binance U 本位永续合约 (USDⓈ-M Perpetual)，全仓模式，单向持仓。
依赖：pip install python-binance python-dotenv

环境变量（见 .env.example）：
- BINANCE_API_KEY / BINANCE_API_SECRET   必填
- BINANCE_TESTNET                        1=测试网 0=实盘（默认 0 实盘）
- BINANCE_SYMBOLS                        逗号分隔的合约 symbol，默认 DOGEUSDT,XRPUSDT,ZECUSDT
- BINANCE_LEVERAGE                       杠杆，默认 10
- BINANCE_BALANCE_RATIO                  保证金占总余额比例，默认 2/3
- BINANCE_TP_PCT / BINANCE_SL_PCT        止盈/止损百分比，默认 6 / 5
- BINANCE_MAX_HOLD_DAYS                  最长持仓天数，默认 3
- BINANCE_CHECK_INTERVAL                 轮询间隔（秒），默认 90
- BINANCE_THRESHOLD_PCT                  8H 涨跌幅阈值，默认 7.9
"""
import json
import os
import time
from datetime import datetime, timedelta
from decimal import Decimal, ROUND_DOWN
from typing import Optional, List, Dict

from dotenv import load_dotenv
from binance.client import Client

load_dotenv()

API_KEY = os.getenv("BINANCE_API_KEY")
API_SECRET = os.getenv("BINANCE_API_SECRET")
# 1 = 测试网，0 = 实盘
USE_TESTNET = os.getenv("BINANCE_TESTNET", "0").strip() == "1"


def _env_float(name: str, default: float) -> float:
    """读取 .env 中的浮点数，未配置或非法时返回默认值。"""
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def _env_int(name: str, default: int) -> int:
    """读取 .env 中的整数，未配置或非法时返回默认值。"""
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return int(float(raw))
    except ValueError:
        return default


def _env_symbols(default: List[str]) -> List[str]:
    """读取 .env 中的交易对列表，逗号分隔，格式形如 DOGEUSDT。"""
    raw = os.getenv("BINANCE_SYMBOLS")
    if raw is None or raw.strip() == "":
        return default
    symbols = [s.strip().upper() for s in raw.split(",") if s.strip()]
    return symbols if symbols else default


client: Optional[Client] = None

# symbol -> {"stepSize": Decimal, "minQty": Decimal}
_SYMBOL_SPECS: Dict[str, Dict[str, Decimal]] = {}

_LOG_FILE_PATH = os.path.join(os.path.dirname(__file__), "binance_contract_strategy.log")
_LAST_LOG_CLEANUP_TS: float = 0.0


# --------------- 日志 ---------------
def _cleanup_log_if_needed():
    """
    简单的日志清理策略：按运行时间周期清理。
    - 每次调用都会检查“距离上次清理是否已经超过 7 天”，超过则清空日志文件。
    - 同时也会用日志文件的 mtime 做兜底（防止进程重启后状态丢失）。
    """
    global _LAST_LOG_CLEANUP_TS

    try:
        now_ts = time.time()
        seven_days = 7 * 24 * 60 * 60

        # 运行期内按时间间隔控制清理频率
        if _LAST_LOG_CLEANUP_TS and (now_ts - _LAST_LOG_CLEANUP_TS) < seven_days:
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
        else:
            _LAST_LOG_CLEANUP_TS = now_ts
    except Exception:
        # 清理失败不影响主流程
        pass


def log(msg: str):
    """同时打印到控制台并追加写入本地日志文件。"""
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    line = f"[{ts}] {msg}"
    # 控制台输出（方便前台调试）
    print(line)
    # 追加写入文件
    try:
        with open(_LOG_FILE_PATH, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        # 写文件失败时忽略，避免影响策略运行
        pass


# --------------- 策略参数 ---------------
# 支持多币种：列表中的每个永续合约都会独立检查 8H 涨跌并开仓/止盈止损，保证金按币种均分
DEFAULT_SYMBOLS = [
    "DOGEUSDT",
    "XRPUSDT",
    "ZECUSDT",
]
SYMBOLS: List[str] = _env_symbols(DEFAULT_SYMBOLS)
LOOKBACK_HOURS = 8
THRESHOLD_PCT = _env_float("BINANCE_THRESHOLD_PCT", 7.9)
LEVERAGE = _env_int("BINANCE_LEVERAGE", 10)
BALANCE_RATIO = _env_float("BINANCE_BALANCE_RATIO", 2 / 3)
TP_PCT = _env_float("BINANCE_TP_PCT", 6.0)
SL_PCT = _env_float("BINANCE_SL_PCT", 5.0)
MAX_HOLD_DAYS = _env_int("BINANCE_MAX_HOLD_DAYS", 3)
MAX_HOLD_SEC = MAX_HOLD_DAYS * 24 * 60 * 60
CHECK_INTERVAL_SEC = _env_int("BINANCE_CHECK_INTERVAL", 90)
# Binance 合约 15m K 线：8 小时 = 32 根，这里取 33 根：[0] 为最新一根，[32] 约为 8 小时前
CANDLE_LIMIT = 33
CANDLE_INTERVAL = "15m"


def init_binance_sdk():
    """初始化 Binance SDK 客户端，并缓存各 symbol 的下单精度。"""
    global client
    if not (API_KEY and API_SECRET):
        raise RuntimeError("环境变量缺失：BINANCE_API_KEY / BINANCE_API_SECRET 必须配置")
    client = Client(api_key=API_KEY, api_secret=API_SECRET, testnet=USE_TESTNET)
    # 预热：拉一次 exchange_info 缓存 stepSize / minQty
    load_symbol_specs(refresh=True)
    log(
        f"Binance SDK 初始化完成，模式={'测试网' if USE_TESTNET else '实盘'}，"
        f"交易对={SYMBOLS}"
    )


def load_symbol_specs(refresh: bool = False):
    """加载并缓存合约 symbol 的下单精度信息（stepSize / minQty）。"""
    # 已有缓存且无需刷新时直接返回，避免无谓的接口请求
    if _SYMBOL_SPECS and not refresh:
        return _SYMBOL_SPECS
    if client is None:
        raise RuntimeError("client 未初始化")
    info = client.futures_exchange_info()
    specs: Dict[str, Dict[str, Decimal]] = {}
    for item in info.get("symbols", []):
        sym = item.get("symbol")
        if not sym:
            continue
        filters = {f.get("filterType"): f for f in item.get("filters", [])}
        lot = filters.get("LOT_SIZE", {})
        step = Decimal(str(lot.get("stepSize", "0.001")))
        min_qty = Decimal(str(lot.get("minQty", "0")))
        specs[sym] = {"stepSize": step, "minQty": min_qty}
    _SYMBOL_SPECS.clear()
    _SYMBOL_SPECS.update(specs)
    return _SYMBOL_SPECS


def get_symbol_spec(symbol: str) -> Dict[str, Decimal]:
    """获取某个 symbol 的精度信息，缺失时按需重新拉取一次。"""
    specs = load_symbol_specs()
    if symbol not in specs:
        try:
            specs = load_symbol_specs(refresh=True)
        except Exception as e:
            log(f"刷新 {symbol} 精度信息失败，使用默认值: {e}")
    return specs.get(symbol, {"stepSize": Decimal("0.001"), "minQty": Decimal("0")})


# --------------- 行情 ---------------
def get_ticker(symbol: str) -> float:
    """获取最新成交价。"""
    if client is None:
        raise RuntimeError("client 未初始化")
    data = client.futures_symbol_ticker(symbol=symbol)
    return float(data["price"])


def get_mark_price(symbol: str) -> float:
    """获取标记价格（用于止盈止损判定），失败时回退到最新成交价。"""
    if client is None:
        raise RuntimeError("client 未初始化")
    try:
        data = client.futures_mark_price(symbol=symbol)
        return float(data["markPrice"])
    except Exception:
        return get_ticker(symbol)


def get_candles_8h(symbol: str) -> List[float]:
    """
    返回最近 8 小时内每根 15 分钟 K 线的收盘价列表（从新到旧）。
    8 小时 = 32 根 15m，这里取 33 根：[0] 为最新一根，[32] 约为 8 小时前。
    """
    if client is None:
        raise RuntimeError("client 未初始化")
    try:
        klines = client.futures_klines(
            symbol=symbol,
            interval=CANDLE_INTERVAL,
            limit=CANDLE_LIMIT,
        )
    except Exception as e:
        log(f"获取 8H K 线失败: {e}")
        raise
    if not klines or len(klines) < CANDLE_LIMIT:
        raise RuntimeError("8H K 线数据不足")
    # Binance K 线返回 [openTime, open, high, low, close, volume, ...]
    closes = [float(k[4]) for k in klines]
    return closes


# --------------- 账户 ---------------
def get_account_balance(ccy: str = "USDT") -> float:
    """获取合约账户可用余额。"""
    if client is None:
        raise RuntimeError("client 未初始化")
    data = client.futures_account_balance()
    for item in data:
        if item.get("asset") == ccy:
            return float(item.get("availableBalance", 0))
    return 0.0


def get_positions(symbol: str) -> List[Dict]:
    """获取某个 symbol 的持仓信息（仅返回非空持仓）。"""
    if client is None:
        return []
    try:
        data = client.futures_position_information(symbol=symbol)
    except Exception as e:
        log(f"获取持仓失败: {e}")
        return []
    return [p for p in data if float(p.get("positionAmt", 0) or 0) != 0]


def set_leverage_and_margin(symbol: str, leverage: int = LEVERAGE):
    """设置全仓模式与杠杆。已设置过时 Binance 会返回错误码，属于正常情况，忽略即可。"""
    if client is None:
        return
    try:
        client.futures_change_margin_type(symbol=symbol, marginType="CROSS")
    except Exception as e:
        # -4046: 保证金模式无需修改（已是最接近的目标模式）
        code = getattr(e, "code", None)
        if code not in (-4046, -4047):
            log(f"设置全仓模式失败(可忽略): {e}")
    try:
        client.futures_change_leverage(symbol=symbol, leverage=leverage)
    except Exception as e:
        log(f"设置杠杆失败(可忽略): {e}")


def get_position_hold_seconds(pos: Dict) -> Optional[float]:
    """
    解析持仓时长（秒）。Binance 的 positionInfo.updateTime 是持仓的最后更新时间，
    这里作为开仓时间的近似值使用。
    返回 None 表示无法判断持仓时长（此时不会触发超时强平）。
    """
    ts_ms = pos.get("updateTime")
    if not ts_ms:
        return None
    try:
        open_ts = int(ts_ms) / 1000.0
    except (TypeError, ValueError):
        return None
    # 过滤非法/异常时间戳（例如 0 或明显早于 2000 年的时间），避免误判为超期强平
    if open_ts <= 946684800 or open_ts > time.time() + 60:
        return None
    return time.time() - open_ts


# --------------- 下单 ---------------
def round_step_size(symbol: str, qty: float) -> float:
    """按 stepSize 向下取整下单数量，并校验是否满足 minQty。"""
    if qty <= 0:
        return 0.0
    spec = get_symbol_spec(symbol)
    step = spec["stepSize"]
    min_qty = spec["minQty"]
    if step <= 0:
        return 0.0
    rounded = Decimal(str(qty)).quantize(step, rounding=ROUND_DOWN)
    if rounded < min_qty:
        return 0.0
    return float(rounded)


def place_market_order(symbol: str, side: str, qty: float) -> Dict:
    """市价开仓。side: BUY 开多 / SELL 开空。qty 为基础币数量。"""
    if client is None:
        raise RuntimeError("client 未初始化")
    return client.futures_create_order(
        symbol=symbol,
        side=side,
        type="MARKET",
        quantity=str(qty),
    )


def close_position_market(symbol: str, side: str, qty: float) -> Dict:
    """市价平仓。side: 平多用 SELL，平空用 BUY。qty 为基础币数量。"""
    if client is None:
        raise RuntimeError("client 未初始化")
    return client.futures_create_order(
        symbol=symbol,
        side=side,
        type="MARKET",
        quantity=str(qty),
        reduceOnly="true",
    )


# --------------- 策略 ---------------
def notional_to_qty(notional_usdt: float, price: float) -> float:
    """名义价值 USDT -> 基础币数量。quantity = notional / price"""
    if price <= 0:
        return 0.0
    return notional_usdt / price


def run_once():
    # 按运行时间周期检查是否需要每周清理一次日志
    _cleanup_log_if_needed()

    balance = get_account_balance("USDT")
    # 多币种：保证金按币种数量均分，每个币种独立检查持仓/开仓
    margin_per_symbol = balance * BALANCE_RATIO
    notional_per_symbol = margin_per_symbol * LEVERAGE

    for symbol in SYMBOLS:
        try:
            _run_once_for_symbol(symbol, balance, margin_per_symbol, notional_per_symbol)
        except Exception as e:
            log(f"[{symbol}] 本币种本轮异常: {e}")


def _run_once_for_symbol(symbol: str, balance: float, margin: float, notional: float):
    """对单个交易对执行一轮：持仓则检查止盈止损，无仓则检查 8H 涨跌并可能开仓。"""
    price_now = get_ticker(symbol)
    positions = get_positions(symbol)
    pos = positions[0] if positions else None

    if pos:
        # 已有持仓：止盈止损检查
        avg_px = float(pos.get("entryPrice", 0))
        pos_raw = float(pos.get("positionAmt", 0))
        pos_qty = abs(pos_raw)
        pos_side = "long" if pos_raw > 0 else "short"
        if pos_qty <= 0 or avg_px <= 0:
            return
        mark_px = float(pos.get("markPrice", 0)) or price_now
        if pos_side == "long":
            tp_px = avg_px * (1 + TP_PCT / 100)
            sl_px = avg_px * (1 - SL_PCT / 100)
            if mark_px >= tp_px:
                log(f"🎯 [{symbol}] 多单止盈: 当前 {mark_px:.4f} >= TP {tp_px:.4f}")
                close_position_market(symbol, "SELL", pos_qty)
                return
            if mark_px <= sl_px:
                log(f"🛑 [{symbol}] 多单止损: 当前 {mark_px:.4f} <= SL {sl_px:.4f}")
                close_position_market(symbol, "SELL", pos_qty)
                return
        else:
            tp_px = avg_px * (1 - TP_PCT / 100)
            sl_px = avg_px * (1 + SL_PCT / 100)
            if mark_px <= tp_px:
                log(f"🎯 [{symbol}] 空单止盈: 当前 {mark_px:.4f} <= TP {tp_px:.4f}")
                close_position_market(symbol, "BUY", pos_qty)
                return
            if mark_px >= sl_px:
                log(f"🛑 [{symbol}] 空单止损: 当前 {mark_px:.4f} >= SL {sl_px:.4f}")
                close_position_market(symbol, "BUY", pos_qty)
                return
        hold_sec = get_position_hold_seconds(pos)
        if hold_sec is not None and hold_sec >= MAX_HOLD_SEC:
            hold_days = hold_sec / 86400
            log(f"⏰ [{symbol}] 持仓超过 {MAX_HOLD_DAYS} 天 ({hold_days:.1f} 天)，强制平仓")
            close_position_market(symbol, "SELL" if pos_side == "long" else "BUY", pos_qty)
            return
        return

    # 无持仓：8H 内 15m K 线比较，任一周期满足 ±阈值 即触发
    try:
        hourly_closes = get_candles_8h(symbol)
    except Exception as e:
        log(f"[{symbol}] 跳过本周期: {e}")
        return
    should_short = False
    should_long = False
    for i, close_i in enumerate(hourly_closes):
        if close_i <= 0:
            continue
        change_pct = (price_now - close_i) / close_i * 100
        if change_pct >= THRESHOLD_PCT:
            should_short = True
            log(f"⚡ [{symbol}] 触发做空条件: 当前价 {price_now:.4f} 相对第 {i} 根收盘 {close_i:.4f} 涨幅 {change_pct:+.2f}% >= {THRESHOLD_PCT}%")
        if change_pct <= -THRESHOLD_PCT:
            should_long = True
            log(f"⚡ [{symbol}] 触发做多条件: 当前价 {price_now:.4f} 相对第 {i} 根收盘 {close_i:.4f} 跌幅 {change_pct:+.2f}% <= -{THRESHOLD_PCT}%")
    if not should_short and not should_long:
        return

    qty = round_step_size(symbol, notional_to_qty(notional, price_now))
    if qty <= 0:
        log(f"[{symbol}] 计算数量不足最小下单量，跳过开仓")
        return

    set_leverage_and_margin(symbol, LEVERAGE)

    if should_short:
        log(f"🚀 [{symbol}] 开空下单：保证金≈{margin:.0f} USDT x{LEVERAGE}倍 -> 名义≈{notional:.0f} USDT，数量={qty}")
        res = place_market_order(symbol, "SELL", qty)
        if res and res.get("orderId"):
            log(f"✅ [{symbol}] 开空成功 orderId={res.get('orderId')}")
        else:
            log(f"[{symbol}] 开空失败: {res}")
    elif should_long:
        log(f"🚀 [{symbol}] 开多下单：保证金≈{margin:.0f} USDT x{LEVERAGE}倍 -> 名义≈{notional:.0f} USDT，数量={qty}")
        res = place_market_order(symbol, "BUY", qty)
        if res and res.get("orderId"):
            log(f"✅ [{symbol}] 开多成功 orderId={res.get('orderId')}")
        else:
            log(f"[{symbol}] 开多失败: {res}")


def main():
    try:
        init_binance_sdk()
    except Exception as e:
        log(f"初始化失败: {e}")
        return
    log(
        f"Binance 合约策略启动：多币种 {SYMBOLS}，8H 涨跌超 {THRESHOLD_PCT}% 反向开单，"
        f"止盈 {TP_PCT}%，止损 {SL_PCT}%，最长持仓 {MAX_HOLD_DAYS} 天"
    )
    while True:
        try:
            run_once()
        except Exception as e:
            log(f"本轮异常: {e}")
        time.sleep(CHECK_INTERVAL_SEC)


if __name__ == "__main__":
    main()
