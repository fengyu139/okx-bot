# -*- coding: utf-8 -*-
"""
币安官方公告采集。

上币、下币、合约上线这类公告对行情影响直接（尤其是新币上线首日）。
本模块把币安 CMS 的公告列表转成 NewsItem，与新闻流统一处理。

接口（无需 API Key）：
    GET https://www.binance.com/bapi/composite/v1/public/cms/article/list/query
        ?type=1&catalogId=48&pageNo=1&pageSize=20
"""
import re
from datetime import datetime, timezone, timedelta
from typing import Dict, List, Optional

import requests

from . import config
from .logging_setup import log
from .news_source import NewsItem, match_symbols_in_text

# 公告标题里常见的币种写法（Binance Will List XXX (TICKER) with ...）
# 优先匹配括号里的交易对代码，这是币安公告的标准写法，最可靠
_TICKER_IN_PAREN = re.compile(r"\(([A-Z0-9]{2,10})\)")
# 无括号时的兜底模式（要求全大写，避免把 Monad 这种名称当成代码）
_LISTING_PATTERNS = [
    re.compile(r"Binance Will List\s+([A-Z0-9]{2,15})\s"),
    re.compile(r"Binance Will Add\s+([A-Z0-9]{2,15})\s+on\s"),
    re.compile(r"Launch(?:es|ing)?\s+(?:Multiple\s+)?([A-Z0-9]{2,15})\s+(?:Perpetual|Contracts?|Futures)"),
    re.compile(r"([A-Z0-9]{2,15})\s+(?:Perpetual|Contract)\s+will\s+launch"),
]

# 明显不是币种代码的词，避免误判
_NOT_TICKERS = {
    "Binance", "USDT", "USDC", "BUSD", "FDUSD", "TUSD", "USD", "EUR",
    "API", "KYC", "AML", "PnL", "FAQ", "APP", "API", "TVL", "DEX", "CEX",
    "NFT", "DAO", "IPO", "OTC", "P2P", "VIP", "MWR", "BEP", "BSC", "ERC",
}


class AnnouncementFetcher:
    """币安公告采集器。"""

    def __init__(self):
        self.session = requests.Session()
        self.session.headers.update(
            {
                "User-Agent": "okx-ai-news-bot/1.0 (+https://github.com/okx-bot)",
                "Accept": "application/json",
            }
        )

    def _extract_articles(self, payload: Dict) -> List[Dict]:
        """
        从 CMS 响应中取出公告列表。

        响应结构：data.catalogs[].articles[]
        """
        articles: List[Dict] = []
        data = payload.get("data") or {}
        for catalog in data.get("catalogs") or []:
            for art in catalog.get("articles") or []:
                articles.append(art)
        return articles

    def _parse_time(self, ms) -> Optional[datetime]:
        """把毫秒时间戳转为 datetime。"""
        try:
            return datetime.fromtimestamp(int(ms) / 1000, tz=timezone.utc)
        except (TypeError, ValueError):
            return None

    def _extract_symbols(self, title: str, body: str) -> List[str]:
        """从公告标题里提取涉及的币种符号。"""
        symbols = set()

        # 1. 优先取括号里的交易对代码（币安公告标准写法，最可靠）
        for m in _TICKER_IN_PAREN.finditer(title):
            token = m.group(1).upper()
            if token not in _NOT_TICKERS and token.isalnum():
                symbols.add(token)

        # 2. 兜底：按上币/上线模板匹配（要求全大写）
        for pattern in _LISTING_PATTERNS:
            for m in pattern.finditer(title):
                token = m.group(1).upper()
                if token not in _NOT_TICKERS and token.isalnum():
                    symbols.add(token)

        # 3. 兜底：用通用的符号/全名匹配
        for s in match_symbols_in_text(f"{title} {body}"):
            symbols.add(s)

        return sorted(symbols)

    def fetch(self) -> List[NewsItem]:
        """抓取公告并转换为 NewsItem 列表。"""
        if not config.ANNOUNCEMENT_ENABLED:
            return []
        try:
            resp = self.session.get(
                config.ANNOUNCEMENT_URL,
                params={
                    "type": 1,
                    "catalogId": config.ANNOUNCEMENT_CATALOG_ID,
                    "pageNo": 1,
                    "pageSize": config.ANNOUNCEMENT_PAGE_SIZE,
                },
                timeout=config.NEWS_FETCH_TIMEOUT,
            )
            resp.raise_for_status()
            payload = resp.json()
        except Exception as e:
            log(f"币安公告抓取失败: {e}")
            return []

        articles = self._extract_articles(payload)
        cutoff = datetime.now(timezone.utc) - timedelta(
            minutes=config.ANNOUNCEMENT_MAX_AGE_MIN
        )

        items: List[NewsItem] = []
        for art in articles:
            title = (art.get("title") or "").strip()
            if not title:
                continue
            published = self._parse_time(art.get("releaseDate"))
            if published is None or published < cutoff:
                continue
            body = re.sub(r"<[^>]+>", " ", art.get("body") or "")
            body = re.sub(r"\s+", " ", body).strip()[: config.NEWS_SUMMARY_MAX_CHARS]
            symbols = self._extract_symbols(title, body)
            if not symbols:
                continue
            items.append(
                NewsItem(
                    title=f"[币安公告] {title}",
                    summary=body,
                    url=f"https://www.binance.com/en/support/announcement/{art.get('id', '')}",
                    source="Binance Announcement",
                    published_at=published,
                    symbols=symbols,
                    attribution="binance_announcement",
                )
            )

        if items:
            log(f"币安公告采集: {len(items)} 条命中监控币种")
        return items
