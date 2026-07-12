# -*- coding: utf-8 -*-
"""
OKX 永续合约策略：8 小时涨跌超 7% 反向开单，止盈 6%，止损 5%，最长持仓 3 天。

规则：
- 最近 8 小时内涨幅 >= 7% -> 开空，10 倍杠杆，仓位 = 账户余额的 2/3（名义价值）
- 最近 8 小时内跌幅 >= 7% -> 开多，10 倍杠杆，仓位 = 账户余额的 2/3
- 止盈 6%，止损 5%（按开仓价计算）
- 持仓超过 3 天强制平仓

依赖：.env 配置 OKX_API_KEY / OKX_SECRET_KEY / OKX_PASSPHRASE，pip install python-okx python-dotenv
"""
import json
import os
import time
from typing import Optional, List, Dict, Tuple

from dotenv import load_dotenv
import okx.Account as Account
import okx.MarketData as MarketData
import okx.Trade as Trade
import okx.PublicData as PublicData

load_dotenv()

API_KEY = os.getenv("OKX_API_KEY")
API_SECRET = os.getenv("OKX_SECRET_KEY")
API_PASSPHRASE = os.getenv("OKX_PASSPHRASE")
OKX_ENV_FLAG = os.getenv("OKX_ENV_FLAG", "1")
OKX_PUBLIC_BASE = os.getenv("OKX_BASE_URL", "https://www.okx.com")

account_api: Optional[Account.AccountAPI] = None
market_api: Optional[MarketData.MarketAPI] = None
trade_api: Optional[Trade.TradeAPI] = None
public_api: Optional[PublicData.PublicAPI] = None

_LOG_FILE_PATH = os.path.join(os.path.dirname(__file__), "okx_contract_strategy.log")
_LAST_LOG_CLEANUP_TS: float = 0.0


def _cleanup_log_if_needed():
    """
    简单的日志清理策略：按运行时间周期清理。
    - 每次调用都会检查“距离上次清理是否已经超过 7 天”，超过则清空日志文件。
    - 同时也会用日志文件的 mtime 做兜底（防止进程重启后状态丢失）。
    """
    import time
    from datetime import datetime, timedelta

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
    from datetime import datetime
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


def init_okx_sdk():
    global account_api, market_api, trade_api, public_api
    if not (API_KEY and API_SECRET and API_PASSPHRASE):
        raise RuntimeError("环境变量缺失：OKX_API_KEY / OKX_SECRET_KEY / OKX_PASSPHRASE 必须配置")
    account_api = Account.AccountAPI(
        api_key=API_KEY,
        api_secret_key=API_SECRET,
        passphrase=API_PASSPHRASE,
        flag=OKX_ENV_FLAG,
        debug=False,
    )
    market_api = MarketData.MarketAPI(flag=OKX_ENV_FLAG)
    trade_api = Trade.TradeAPI(
        api_key=API_KEY,
        api_secret_key=API_SECRET,
        passphrase=API_PASSPHRASE,
        flag=OKX_ENV_FLAG,
        debug=False,
    )
    public_api = PublicData.PublicAPI(flag=OKX_ENV_FLAG)


def get_ticker(inst_id: str) -> float:
    if market_api is None:
        raise RuntimeError("market_api 未初始化")
    resp = market_api.get_ticker(inst_id)
    if resp.get("code") != "0":
        raise RuntimeError(f"ticker error {resp.get('code')}: {resp.get('msg')}")
    return float(resp["data"][0]["last"])


def get_account_balance(ccy: str = "USDT") -> float:
    if account_api is None:
        raise RuntimeError("account_api 未初始化")
    data = account_api.get_account_balance(ccy)
    details = data["data"][0]["details"]
    for item in details:
        if item["ccy"] == ccy:
            return float(item["availBal"])
    return 0.0


def get_candles_8h(inst_id: str) -> List[float]:
    """
    返回最近 8 小时内每根 15 分钟 K 线的收盘价列表（从新到旧）。
    8 小时 = 32 根 15m，这里取 33 根：[0] 为最新一根，[32] 约为 8 小时前。
    """
    if market_api is None:
        raise RuntimeError("market_api 未初始化")
    # 使用 python-okx SDK 的 MarketAPI.get_candlesticks 获取 15m K 线
    try:
        data = market_api.get_candlesticks(instId=inst_id, bar="15m", limit="33")
    except Exception as e:
        log(f"获取 8H K 线失败: {e}")
        raise
    if data.get("code") != "0" or not data.get("data") or len(data["data"]) < 33:
        raise RuntimeError("8H K 线数据不足")
    # 返回 [ts, o, h, l, c, vol, ...]，data[0] 为最新一根 15m，取收盘价 c
    closes = [float(c[4]) for c in data["data"]]
    return closes


def get_contract_value(inst_id: str) -> float:
    """获取合约面值（每张合约对应的标的数量，如 DOGE 为 10）。"""
    if public_api is None:
        return 10.0
    try:
        # 使用 python-okx PublicData.PublicAPI 获取合约基础信息
        data = public_api.get_instruments(instType="SWAP", instId=inst_id)
    except Exception:
        return 10.0  # 兜底
    if data.get("code") != "0" or not data.get("data"):
        return 10.0
    ct_val = data["data"][0].get("ctVal", "10")
    return float(ct_val)


def set_leverage(inst_id: str, leverage: int):
    if account_api is None:
        return
    try:
        account_api.set_leverage(instId=inst_id, lever=str(leverage), mgnMode="cross")
    except Exception as e:
        log(f"设置杠杆失败: {e}")


def get_positions(inst_id: str) -> List[Dict]:
    if account_api is None:
        return []
    try:
        data = account_api.get_positions(instType="SWAP", instId=inst_id)
        return data.get("data", [])
    except Exception as e:
        log(f"获取持仓失败: {e}")
        return []


def place_market_order(inst_id: str, side: str, sz: float) -> Dict:
    """市价开仓。side: buy 开多 / sell 开空。sz 为合约张数。"""
    if trade_api is None:
        raise RuntimeError("trade_api 未初始化")
    data = trade_api.place_order(
        instId=inst_id,
        tdMode="cross",
        side=side,
        ordType="market",
        sz=str(int(sz)),
    )
    return data


def close_position_market(inst_id: str, side: str, sz: float) -> Dict:
    """市价平仓。side: 平多用 sell，平空用 buy。sz 为合约张数。"""
    if trade_api is None:
        raise RuntimeError("trade_api 未初始化")
    data = trade_api.place_order(
        instId=inst_id,
        tdMode="cross",
        side=side,
        ordType="market",
        sz=str(int(sz)),
        reduceOnly=True,
    )
    return data


# --------------- 策略参数 ---------------
# 支持多币种：列表中的每个永续合约都会独立检查 8H 涨跌并开仓/止盈止损，保证金按币种均分
INST_IDS = [
    "DOGE-USDT-SWAP",
    "XRP-USDT-SWAP",
    "ZEC-USDT-SWAP",
]
LOOKBACK_HOURS = 8
THRESHOLD_PCT = 7.9
LEVERAGE = 10
BALANCE_RATIO = 2 / 3
TP_PCT = 6.0
SL_PCT = 5.0
MAX_HOLD_DAYS = 3
MAX_HOLD_SEC = MAX_HOLD_DAYS * 24 * 60 * 60
CHECK_INTERVAL_SEC = 90


def get_position_hold_seconds(pos: Dict) -> Optional[float]:
    """从 OKX 持仓数据解析持仓时长（秒），优先使用 cTime（开仓时间）。"""
    ts_ms = pos.get("cTime") or pos.get("uTime")
    if not ts_ms:
        return None
    try:
        open_ts = int(ts_ms) / 1000.0
        return time.time() - open_ts
    except (TypeError, ValueError):
        return None


def notional_to_contracts(notional_usdt: float, price: float, ct_val: float) -> float:
    """名义价值 USDT -> 合约张数。notional = sz * ct_val * price => sz = notional / (ct_val * price)"""
    if price <= 0:
        return 0
    return notional_usdt / (ct_val * price)


def run_once():
    # 按运行时间周期检查是否需要每周清理一次日志
    _cleanup_log_if_needed()

    balance = get_account_balance("USDT")
    # 多币种：保证金按币种数量均分，每个币种独立检查持仓/开仓
    margin_per_symbol = balance * BALANCE_RATIO
    notional_per_symbol = margin_per_symbol * LEVERAGE

    for inst_id in INST_IDS:
        try:
            _run_once_for_symbol(inst_id, balance, margin_per_symbol, notional_per_symbol)
        except Exception as e:
            log(f"[{inst_id}] 本币种本轮异常: {e}")


def _run_once_for_symbol(inst_id: str, balance: float, margin: float, notional: float):
    """对单个交易对执行一轮：持仓则检查止盈止损，无仓则检查 8H 涨跌并可能开仓。"""
    price_now = get_ticker(inst_id)
    ct_val = get_contract_value(inst_id)
    positions = get_positions(inst_id)
    pos = next((p for p in positions if p.get("instId") == inst_id and float(p.get("pos", 0) or 0) != 0), None)

    if pos:
        # 已有持仓：止盈止损检查
        avg_px = float(pos.get("avgPx", 0))
        pos_raw = float(pos.get("pos", 0))
        pos_sz = abs(int(pos_raw))
        pos_side = "long" if pos_raw > 0 else "short"
        if pos_sz <= 0:
            return
        mark_px = float(pos.get("markPx", 0)) or price_now
        if pos_side == "long":
            tp_px = avg_px * (1 + TP_PCT / 100)
            sl_px = avg_px * (1 - SL_PCT / 100)
            if mark_px >= tp_px:
                log(f"🎯 [{inst_id}] 多单止盈: 当前 {mark_px:.4f} >= TP {tp_px:.4f}")
                close_position_market(inst_id, "sell", pos_sz)
                return
            if mark_px <= sl_px:
                log(f"🛑 [{inst_id}] 多单止损: 当前 {mark_px:.4f} <= SL {sl_px:.4f}")
                close_position_market(inst_id, "sell", pos_sz)
                return
        else:
            tp_px = avg_px * (1 - TP_PCT / 100)
            sl_px = avg_px * (1 + SL_PCT / 100)
            if mark_px <= tp_px:
                log(f"🎯 [{inst_id}] 空单止盈: 当前 {mark_px:.4f} <= TP {tp_px:.4f}")
                close_position_market(inst_id, "buy", pos_sz)
                return
            if mark_px >= sl_px:
                log(f"🛑 [{inst_id}] 空单止损: 当前 {mark_px:.4f} >= SL {sl_px:.4f}")
                close_position_market(inst_id, "buy", pos_sz)
                return
        hold_sec = get_position_hold_seconds(pos)
        if hold_sec is not None and hold_sec >= MAX_HOLD_SEC:
            hold_days = hold_sec / 86400
            log(f"⏰ [{inst_id}] 持仓超过 {MAX_HOLD_DAYS} 天 ({hold_days:.1f} 天)，强制平仓")
            close_position_market(inst_id, "sell" if pos_side == "long" else "buy", pos_sz)
            return
        return

    # 无持仓：8H 内 15m K 线比较，任一周期满足 ±7% 即触发
    try:
        hourly_closes = get_candles_8h(inst_id)
    except Exception as e:
        log(f"[{inst_id}] 跳过本周期: {e}")
        return
    should_short = False
    should_long = False
    for i, close_i in enumerate(hourly_closes):
        if close_i <= 0:
            continue
        change_pct = (price_now - close_i) / close_i * 100
        if change_pct >= THRESHOLD_PCT:
            should_short = True
            log(f"⚡ [{inst_id}] 触发做空条件: 当前价 {price_now:.4f} 相对第 {i} 根收盘 {close_i:.4f} 涨幅 {change_pct:+.2f}% >= {THRESHOLD_PCT}%")
        if change_pct <= -THRESHOLD_PCT:
            should_long = True
            log(f"⚡ [{inst_id}] 触发做多条件: 当前价 {price_now:.4f} 相对第 {i} 根收盘 {close_i:.4f} 跌幅 {change_pct:+.2f}% <= -{THRESHOLD_PCT}%")
    if not should_short and not should_long:
        min_c, max_c = min(hourly_closes), max(hourly_closes)
        # log(f"[{inst_id}] 近 {LOOKBACK_HOURS}h 当前={price_now:.4f} 区间=[{min_c:.4f},{max_c:.4f}] 未达 ±{THRESHOLD_PCT}%")
        return

    sz = notional_to_contracts(notional, price_now, ct_val)
    if sz < 1:
        log(f"[{inst_id}] 计算张数不足 1，跳过开仓")
        return

    set_leverage(inst_id, LEVERAGE)

    if should_short:
        log(f"🚀 [{inst_id}] 开空下单：保证金≈{margin:.0f} USDT x{LEVERAGE}倍 -> 名义≈{notional:.0f} USDT，张数={sz:.0f}")
        res = place_market_order(inst_id, "sell", sz)
        if res.get("code") == "0":
            log(f"✅ [{inst_id}] 开空成功")
        else:
            log(f"[{inst_id}] 开空失败: {res}")
    elif should_long:
        log(f"🚀 [{inst_id}] 开多下单：保证金≈{margin:.0f} USDT x{LEVERAGE}倍 -> 名义≈{notional:.0f} USDT，张数={sz:.0f}")
        res = place_market_order(inst_id, "buy", sz)
        if res.get("code") == "0":
            log(f"✅ [{inst_id}] 开多成功")
        else:
            log(f"[{inst_id}] 开多失败: {res}")


def main():
    try:
        init_okx_sdk()
    except Exception as e:
        log(f"初始化失败: {e}")
        return
    log(f"OKX 合约策略启动：多币种 {INST_IDS}，8H 涨跌超 7% 反向开单，止盈 6%，止损 5%，最长持仓 {MAX_HOLD_DAYS} 天")
    while True:
        try:
            run_once()
        except Exception as e:
            log(f"本轮异常: {e}")
        time.sleep(CHECK_INTERVAL_SEC)


if __name__ == "__main__":
    main()
