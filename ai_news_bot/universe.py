# -*- coding: utf-8 -*-
"""
币安 USDT 永续合约监控池。

重要：币安现在把代币化股票（如 SOXLUSDT / NVDAUSDT）、大宗商品（XAUUSDT）、
指数（DEFIUSDT）等也放在 USDT 永续合约接口里。若不按 underlyingType 过滤，
会把股票当加密货币来做新闻交易。

因此这里强制要求 underlyingType == "COIN"，只保留真实加密货币。
"""
import time
from typing import Dict, List, Optional

from binance.client import Client

from . import config
from .logging_setup import log


class Universe:
    """监控池：按 24h 成交额排序的 USDT 永续真实币种。"""

    def __init__(self, client: Client):
        self.client = client
        self.symbols: List[str] = []  # 如 BTCUSDT
        self.base_assets: List[str] = []  # 如 BTC
        self.market: Dict[str, Dict] = {}  # symbol -> 行情快照
        self._refreshed_at: float = 0.0

    def _is_crypto_perpetual(self, s: Dict) -> bool:
        """只保留真实币种的 USDT 永续合约。"""
        return (
            s.get("contractType") == "PERPETUAL"
            and s.get("status") == "TRADING"
            and s.get("quoteAsset") == "USDT"
            and s.get("underlyingType") == "COIN"
        )

    def refresh(self, force: bool = False) -> List[str]:
        """
        刷新监控池。默认按 UNIVERSE_REFRESH_HOURS 缓存，避免频繁请求。
        返回 USDT 永续 symbol 列表。
        """
        now = time.time()
        if (
            not force
            and self.symbols
            and (now - self._refreshed_at) < config.UNIVERSE_REFRESH_HOURS * 3600
        ):
            return self.symbols

        try:
            info = self.client.futures_exchange_info()
            coin_symbols = {
                s["symbol"] for s in info.get("symbols", []) if self._is_crypto_perpetual(s)
            }
            tickers = self.client.futures_ticker()
            # futures_ticker 传 symbol 时返回 dict，不传时返回 list
            if isinstance(tickers, dict):
                tickers = [tickers]
            perp = [t for t in tickers if t.get("symbol") in coin_symbols]
            perp.sort(key=lambda t: float(t.get("quoteVolume", 0)), reverse=True)
            top = perp[: config.UNIVERSE_SIZE]

            self.symbols = [t["symbol"] for t in top]
            self.base_assets = [t["symbol"][:-4] for t in top]
            self.market = {}
            for t in top:
                try:
                    self.market[t["symbol"]] = {
                        "price": float(t.get("lastPrice", 0)),
                        "change_pct": float(t.get("priceChangePercent", 0)),
                        "quote_volume": round(float(t.get("quoteVolume", 0)), 2),
                    }
                except (TypeError, ValueError):
                    continue
            self._refreshed_at = now
            log(
                f"监控池已更新（{len(self.symbols)} 个币种）: "
                f"{', '.join(self.base_assets[:10])}"
                f"{' ...' if len(self.base_assets) > 10 else ''}"
            )
        except Exception as e:
            log(f"监控池刷新失败: {e}")
        return self.symbols

    def get_market(self, symbol: str) -> Optional[Dict]:
        """获取某 symbol 的行情快照。"""
        return self.market.get(symbol)

    def get_base_assets(self) -> List[str]:
        """返回基础币符号列表（大写，如 BTC）。"""
        return list(self.base_assets)

    def contains_base(self, base_asset: str) -> bool:
        """判断某基础币是否在监控池内。"""
        return base_asset.upper() in self.base_assets

    def symbol_for_base(self, base_asset: str) -> Optional[str]:
        """基础币 -> 合约 symbol。"""
        base = base_asset.upper()
        if base in self.base_assets:
            return base + "USDT"
        return None
