# -*- coding: utf-8 -*-
"""
Binance 币安永续合约策略：8 小时涨跌超 7% 反向开单，止盈 6%，止损 5%，最长持仓 3 天。

规则：
- 最近 8 小时内涨幅 >= 阈值 -> 开空，10 倍杠杆，保证金 = 余额 × 比例（默认一半）
- 最近 8 小时内跌幅 >= 阈值 -> 开多，10 倍杠杆，保证金 = 余额 × 比例（默认一半）
- 止盈 6%，止损 5%（按开仓价计算）
- 持仓超过 3 天强制平仓
- 多空条件同时满足（剧烈震荡）时不开仓
- 全局单仓：本程序已有一个仓位未平仓时，不再开第二个仓位
  （其它程序或 App 手动开的仓位不计入，也不由本程序管理止盈止损）

市场：Binance U 本位永续合约 (USDⓈ-M Perpetual)，全仓模式。
持仓模式（单向 / 双向对冲）自动识别，下单时自动携带对应的 positionSide。
依赖：pip install python-binance python-dotenv

环境变量（见 .env.example）：
- BINANCE_API_KEY / BINANCE_API_SECRET   必填
- BINANCE_TESTNET                        1=测试网 0=实盘（默认 0 实盘）
- BINANCE_SYMBOLS                        逗号分隔的合约 symbol，默认 DOGEUSDT,XRPUSDT,ZECUSDT
- BINANCE_LEVERAGE                       杠杆，默认 10
- BINANCE_BALANCE_RATIO                  单仓位占用的保证金比例，默认 0.5（余额的一半）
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

# symbol -> {"stepSize": Decimal, "minQty": Decimal, "minNotional": float}
_SYMBOL_SPECS: Dict[str, Dict] = {}

# 账户是否为双向持仓（对冲）模式。None 表示尚未查询。
_DUAL_SIDE: Optional[bool] = None

# 本程序开出的仓位记录：symbol -> {"side": long/short, "qty": float, "entry": float, "open_ts": float}
# 用于区分「本程序的仓位」与「其它程序 / App 手动开的仓位」。
_STATE_FILE_PATH = os.path.join(os.path.dirname(__file__), "binance_contract_strategy_state.json")
_BOT_POSITIONS: Dict[str, Dict] = {}

# 本程序下单时使用的 clientOrderId 前缀，便于在币安侧识别订单来源
_CLIENT_ORDER_PREFIX = "bcs"


def _load_state():
    """从本地状态文件恢复本程序的持仓记录（进程重启后仍能识别）。"""
    global _BOT_POSITIONS
    try:
        if not os.path.exists(_STATE_FILE_PATH):
            _BOT_POSITIONS = {}
            return
        with open(_STATE_FILE_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        _BOT_POSITIONS = data.get("positions", {}) or {}
    except Exception as e:
        log(f"读取本地状态失败，按无记录处理: {e}")
        _BOT_POSITIONS = {}


def _save_state():
    """把本程序的持仓记录写回本地状态文件。"""
    try:
        tmp = _STATE_FILE_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(
                {"positions": _BOT_POSITIONS, "updated_at": datetime.now().isoformat()},
                f,
                ensure_ascii=False,
                indent=2,
            )
        os.replace(tmp, _STATE_FILE_PATH)
    except Exception as e:
        log(f"写入本地状态失败: {e}")


def _record_bot_position(symbol: str, side: str, qty: float, entry: float):
    """登记本程序开出的仓位。"""
    _BOT_POSITIONS[symbol] = {
        "side": side,
        "qty": qty,
        "entry": entry,
        "open_ts": time.time(),
    }
    _save_state()


def _clear_bot_position(symbol: str):
    """本程序仓位已平掉时清除记录。"""
    if symbol in _BOT_POSITIONS:
        _BOT_POSITIONS.pop(symbol, None)
        _save_state()


def get_bot_positions() -> List[Dict]:
    """
    返回本程序持有的仓位（已与交易所实际持仓对账）。

    对账规则：
    - 本地有记录、交易所已无该 symbol 的持仓 -> 视为已平，清掉记录
    - 本地有记录、交易所有持仓 -> 判定为本程序的仓位
    手动 / 其它程序开的仓位不在记录里，因此不会被计入。
    """
    if not _BOT_POSITIONS:
        return []
    actual = get_all_positions()
    if actual is None:
        # 查询失败时不删除记录，保守地认为本程序仓位仍存在
        return [
            {"symbol": sym, **info} for sym, info in _BOT_POSITIONS.items()
        ]
    actual_by_symbol = {}
    for p in actual:
        sym = p.get("symbol")
        amt = float(p.get("positionAmt", 0) or 0)
        if sym and amt != 0:
            actual_by_symbol[sym] = p
    alive = []
    for sym in list(_BOT_POSITIONS.keys()):
        if sym not in actual_by_symbol:
            log(f"[{sym}] 本程序记录的仓位在交易所已不存在，清理本地记录")
            _clear_bot_position(sym)
            continue
        alive.append({"symbol": sym, **_BOT_POSITIONS[sym]})
    return alive


def is_dual_side_position() -> bool:
    """
    查询账户是否为双向持仓（对冲）模式，并缓存结果。

    双向模式下每笔订单必须带 positionSide（LONG/SHORT），
    否则币安报 -4061 "Order's position side does not match user's setting"；
    单向模式下传 positionSide 同样会报错，所以必须按实际模式区分。
    """
    global _DUAL_SIDE
    if _DUAL_SIDE is not None:
        return _DUAL_SIDE
    if client is None:
        return False
    try:
        data = client.futures_get_position_mode()
        _DUAL_SIDE = bool(data.get("dualSidePosition"))
        log(f"账户持仓模式: {'双向持仓(对冲)' if _DUAL_SIDE else '单向持仓'}")
    except Exception as e:
        log(f"查询持仓模式失败，按单向持仓处理: {e}")
        _DUAL_SIDE = False
    return _DUAL_SIDE


def _open_position_side(side: str) -> Optional[str]:
    """开仓时的 positionSide：双向模式下 BUY->LONG，SELL->SHORT。"""
    if not is_dual_side_position():
        return None
    return "LONG" if side == "BUY" else "SHORT"


def _close_position_side(pos_side: str) -> Optional[str]:
    """
    平仓时的 positionSide：pos_side 是持仓方向（long/short），不是下单方向。
    双向模式下平多传 LONG、平空传 SHORT。
    """
    if not is_dual_side_position():
        return None
    return "LONG" if pos_side == "long" else "SHORT"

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
BALANCE_RATIO = _env_float("BINANCE_BALANCE_RATIO", 0.5)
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
    """加载并缓存合约 symbol 的下单精度信息（stepSize / minQty / minNotional）。"""
    # 已有缓存且无需刷新时直接返回，避免无谓的接口请求
    if _SYMBOL_SPECS and not refresh:
        return _SYMBOL_SPECS
    if client is None:
        raise RuntimeError("client 未初始化")
    info = client.futures_exchange_info()
    specs: Dict[str, Dict] = {}
    for item in info.get("symbols", []):
        sym = item.get("symbol")
        if not sym:
            continue
        filters = {f.get("filterType"): f for f in item.get("filters", [])}
        lot = filters.get("LOT_SIZE", {})
        step = Decimal(str(lot.get("stepSize", "0.001")))
        min_qty = Decimal(str(lot.get("minQty", "0")))
        # 名义金额下限（USDT），市价单同样受此限制
        try:
            min_notional = float(filters.get("MIN_NOTIONAL", {}).get("notional", 0) or 0)
        except (TypeError, ValueError):
            min_notional = 0.0
        specs[sym] = {
            "stepSize": step,
            "minQty": min_qty,
            "minNotional": min_notional,
        }
    _SYMBOL_SPECS.clear()
    _SYMBOL_SPECS.update(specs)
    return _SYMBOL_SPECS


def get_symbol_spec(symbol: str) -> Dict:
    """获取某个 symbol 的精度信息，缺失时按需重新拉取一次。"""
    specs = load_symbol_specs()
    if symbol not in specs:
        try:
            specs = load_symbol_specs(refresh=True)
        except Exception as e:
            log(f"刷新 {symbol} 精度信息失败，使用默认值: {e}")
    return specs.get(
        symbol,
        {"stepSize": Decimal("0.001"), "minQty": Decimal("0"), "minNotional": 0.0},
    )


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


def get_all_positions() -> Optional[List[Dict]]:
    """
    获取全部币种的非空持仓（不传 symbol）。

    返回 None 表示查询失败（未知），调用方应保守地不再开新仓；
    返回空列表才表示确认账户无持仓。
    """
    if client is None:
        return None
    try:
        data = client.futures_position_information()
    except Exception as e:
        log(f"获取全账户持仓失败（本轮不再开新仓）: {e}")
        return None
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
def round_step_size(symbol: str, qty: float, price: float = 0.0) -> float:
    """
    按 stepSize 向下取整下单数量，并校验 minQty 与最小名义金额。

    传入 price 时会校验名义金额是否达到交易所的 MIN_NOTIONAL 下限，
    否则币安会直接拒单。返回 0 表示不可下单。
    """
    if qty <= 0:
        return 0.0
    spec = get_symbol_spec(symbol)
    step = spec["stepSize"]
    min_qty = spec["minQty"]
    min_notional = spec.get("minNotional", 0.0) or 0.0
    if step <= 0:
        return 0.0
    rounded = Decimal(str(qty)).quantize(step, rounding=ROUND_DOWN)
    if rounded < min_qty:
        return 0.0
    if min_notional > 0 and price > 0 and float(rounded) * price < min_notional:
        return 0.0
    return float(rounded)


def place_market_order(symbol: str, side: str, qty: float) -> Dict:
    """
    市价开仓。side: BUY 开多 / SELL 开空。qty 为基础币数量。

    双向持仓模式下必须携带 positionSide，否则报 -4061。
    订单带带时间戳的 clientOrderId，便于在币安侧识别是本程序下的单。    """
    if client is None:
        raise RuntimeError("client 未初始化")
    params = {
        "symbol": symbol,
        "side": side,
        "type": "MARKET",
        "quantity": str(qty),
        "newClientOrderId": f"{_CLIENT_ORDER_PREFIX}-{int(time.time() * 1000)}",
    }
    position_side = _open_position_side(side)
    if position_side:
        params["positionSide"] = position_side
    return client.futures_create_order(**params)


def close_position_market(symbol: str, side: str, qty: float, pos_side: str = "") -> Dict:
    """
    市价平仓。side: 平多用 SELL，平空用 BUY。qty 为基础币数量。

    双向持仓模式下必须携带 positionSide（平多 LONG、平空 SHORT），
    且此时不能再传 reduceOnly（币安报 -1106）；单向模式才用 reduceOnly。
    """
    if client is None:
        raise RuntimeError("client 未初始化")
    params = {
        "symbol": symbol,
        "side": side,
        "type": "MARKET",
        "quantity": str(qty),
    }
    position_side = _close_position_side(pos_side) if pos_side else None
    if position_side:
        params["positionSide"] = position_side
    else:
        params["reduceOnly"] = "true"
    return client.futures_create_order(**params)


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
    # 单个币种开仓就占用余额的 BALANCE_RATIO（默认一半），
    # 实际同一时间只会有一个仓位，后续币种不会重复占用保证金
    margin_per_symbol = balance * BALANCE_RATIO
    notional_per_symbol = margin_per_symbol * LEVERAGE

    # 单仓限制只看「本程序」的仓位：别的程序或 App 手动开的仓位不影响本程序开仓。
    # 本程序仓位由本地状态文件 + 交易所实际持仓对账得出。
    bot_positions = get_bot_positions()
    allow_open = len(bot_positions) == 0
    skip_reason = ""
    if bot_positions:
        held = ",".join(sorted({p.get("symbol", "?") for p in bot_positions}))
        skip_reason = f"本程序已有持仓 {held} 未平仓"

    # 其它来源（手动 / 其它程序）的仓位仅提示，不阻止开仓
    all_positions = get_all_positions()
    if all_positions:
        bot_symbols = {p.get("symbol") for p in bot_positions}
        others = sorted({
            p.get("symbol", "?") for p in all_positions
            if p.get("symbol") not in bot_symbols
        })
        if others:
            log(
                f"提示：检测到非本程序的持仓 {','.join(others)}（手动或其它程序），"
                "不影响本程序开仓判断"
            )

    for symbol in SYMBOLS:
        try:
            opened = _run_once_for_symbol(
                symbol, balance, margin_per_symbol, notional_per_symbol,
                allow_open=allow_open,
                skip_reason=skip_reason,
                is_bot_position=symbol in {p.get("symbol") for p in bot_positions},
            )
            # 本轮刚开出一个仓位后，后面的币种即使满足条件也不再开仓
            if opened:
                allow_open = False
                skip_reason = "本轮刚开仓，平仓前不开新仓"
        except Exception as e:
            log(f"[{symbol}] 本币种本轮异常: {e}")


def _run_once_for_symbol(
    symbol: str,
    balance: float,
    margin: float,
    notional: float,
    allow_open: bool = True,
    skip_reason: str = "",
    is_bot_position: bool = False,
) -> bool:
    """
    对单个交易对执行一轮：持仓则检查止盈止损，无仓则检查 8H 涨跌并可能开仓。

    allow_open 为 False 时不新开仓（单仓限制，只看本程序的仓位）。
    is_bot_position 表示该 symbol 当前的持仓是本程序开出的；
    非本程序的持仓（手动 / 其它程序）不做止盈止损管理，避免误平别人的单。
    返回值表示本轮是否真的开出了新仓位。
    """
    price_now = get_ticker(symbol)
    positions = get_positions(symbol)
    pos = positions[0] if positions else None

    if pos:
        if not is_bot_position:
            log(
                f"[{symbol}] 检测到非本程序的持仓（手动或其它程序），"
                "本程序不管理其止盈止损"
            )
            return False
        # 本程序持仓：止盈止损检查
        avg_px = float(pos.get("entryPrice", 0))
        pos_raw = float(pos.get("positionAmt", 0))
        pos_qty = abs(pos_raw)
        pos_side = "long" if pos_raw > 0 else "short"
        if pos_qty <= 0 or avg_px <= 0:
            return False
        mark_px = float(pos.get("markPrice", 0)) or price_now
        if pos_side == "long":
            tp_px = avg_px * (1 + TP_PCT / 100)
            sl_px = avg_px * (1 - SL_PCT / 100)
            if mark_px >= tp_px:
                log(f"🎯 [{symbol}] 多单止盈: 当前 {mark_px:.4f} >= TP {tp_px:.4f}")
                close_position_market(symbol, "SELL", pos_qty, pos_side)
                _clear_bot_position(symbol)
                return False
            if mark_px <= sl_px:
                log(f"🛑 [{symbol}] 多单止损: 当前 {mark_px:.4f} <= SL {sl_px:.4f}")
                close_position_market(symbol, "SELL", pos_qty, pos_side)
                _clear_bot_position(symbol)
                return False
        else:
            tp_px = avg_px * (1 - TP_PCT / 100)
            sl_px = avg_px * (1 + SL_PCT / 100)
            if mark_px <= tp_px:
                log(f"🎯 [{symbol}] 空单止盈: 当前 {mark_px:.4f} <= TP {tp_px:.4f}")
                close_position_market(symbol, "BUY", pos_qty, pos_side)
                _clear_bot_position(symbol)
                return False
            if mark_px >= sl_px:
                log(f"🛑 [{symbol}] 空单止损: 当前 {mark_px:.4f} >= SL {sl_px:.4f}")
                close_position_market(symbol, "BUY", pos_qty, pos_side)
                _clear_bot_position(symbol)
                return False
        hold_sec = get_position_hold_seconds(pos)
        if hold_sec is not None and hold_sec >= MAX_HOLD_SEC:
            hold_days = hold_sec / 86400
            log(f"⏰ [{symbol}] 持仓超过 {MAX_HOLD_DAYS} 天 ({hold_days:.1f} 天)，强制平仓")
            close_position_market(
                symbol, "SELL" if pos_side == "long" else "BUY", pos_qty, pos_side
            )
            _clear_bot_position(symbol)
            return False
        return False

    # 无持仓：8H 内 15m K 线比较，任一周期满足 ±阈值 即触发
    try:
        hourly_closes = get_candles_8h(symbol)
    except Exception as e:
        log(f"[{symbol}] 跳过本周期: {e}")
        return False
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
        return False
    # 8H 内既有大涨也有大跌（剧烈震荡）：方向不明确，不开仓
    if should_short and should_long:
        log(f"[{symbol}] 8H 内涨跌均超过阈值（震荡），方向不明，跳过开仓")
        return False

    # 单仓限制：本程序已有一个仓位未平仓时，即使本币种满足条件也不开新仓
    if not allow_open:
        log(f"[{symbol}] 满足开仓条件，但{skip_reason or '已有持仓未平仓'}，跳过开仓")
        return False

    qty = round_step_size(symbol, notional_to_qty(notional, price_now), price_now)
    if qty <= 0:
        log(f"[{symbol}] 计算数量不足最小下单量或名义金额不足，跳过开仓")
        return False

    set_leverage_and_margin(symbol, LEVERAGE)

    if should_short:
        log(f"🚀 [{symbol}] 开空下单：保证金≈{margin:.0f} USDT x{LEVERAGE}倍 -> 名义≈{notional:.0f} USDT，数量={qty}")
        res = place_market_order(symbol, "SELL", qty)
        if res and res.get("orderId"):
            log(f"✅ [{symbol}] 开空成功 orderId={res.get('orderId')}")
            _record_bot_position(symbol, "short", qty, price_now)
            return True
        log(f"[{symbol}] 开空失败: {res}")
        return False
    elif should_long:
        log(f"🚀 [{symbol}] 开多下单：保证金≈{margin:.0f} USDT x{LEVERAGE}倍 -> 名义≈{notional:.0f} USDT，数量={qty}")
        res = place_market_order(symbol, "BUY", qty)
        if res and res.get("orderId"):
            log(f"✅ [{symbol}] 开多成功 orderId={res.get('orderId')}")
            _record_bot_position(symbol, "long", qty, price_now)
            return True
        log(f"[{symbol}] 开多失败: {res}")
        return False
    return False


def main():
    try:
        init_binance_sdk()
    except Exception as e:
        log(f"初始化失败: {e}")
        return
    # 恢复本程序的持仓记录，保证进程重启后仍能区分自己的仓位与手动仓位
    _load_state()
    if _BOT_POSITIONS:
        log(f"已恢复本程序持仓记录: {list(_BOT_POSITIONS.keys())}")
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
