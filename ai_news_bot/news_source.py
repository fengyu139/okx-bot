# -*- coding: utf-8 -*-
"""
新闻抓取与归类。

数据源：
- RSS 聚合（Cointelegraph / CoinDesk / Decrypt / TheBlock 等）—— 主来源，无需 API Key
- CryptoPanic API —— 补充来源，自带币种标签，币种归类更精准

关键点：
- 币种归类优先用 CryptoPanic 返回的 currencies 标签；RSS 走「符号/全名」匹配
- 跨源去重（标题归一化后哈希）
- 过滤过期新闻
"""
import hashlib
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone, timedelta
from typing import Dict, List, Optional, Set, Tuple

import feedparser
import requests

from . import config
from .logging_setup import log

# 常见币种符号 -> 全名，用于 RSS 文本匹配
# 只收录主流币，避免维护成本过高；未收录的币种可通过 CryptoPanic 标签覆盖
_SYMBOL_ALIASES: Dict[str, List[str]] = {
    "BTC": ["bitcoin", "btc"],
    "ETH": ["ethereum", "ether", "eth"],
    "SOL": ["solana", "sol"],
    "XRP": ["ripple", "xrp"],
    "BNB": ["binance coin", "bnb"],
    "DOGE": ["dogecoin", "doge"],
    "ADA": ["cardano", "ada"],
    "AVAX": ["avalanche", "avax"],
    "DOT": ["polkadot", "dot"],
    "MATIC": ["polygon", "matic"],
    "LINK": ["chainlink", "link"],
    "LTC": ["litecoin", "ltc"],
    "TRX": ["tron", "trx"],
    "XLM": ["stellar", "xlm"],
    "ATOM": ["cosmos", "atom"],
    "UNI": ["uniswap", "uni"],
    "APT": ["aptos", "apt"],
    "ARB": ["arbitrum", "arb"],
    "OP": ["optimism", "op"],
    "NEAR": ["near protocol", "near"],
    "SUI": ["sui"],
    "SHIB": ["shiba inu", "shib"],
    "PEPE": ["pepe"],
    "WIF": ["dogwifhat", "wif"],
    "TON": ["toncoin", "ton"],
    "ZEC": ["zcash", "zec"],
    "HYPE": ["hyperliquid", "hype"],
    "ENA": ["ethena", "ena"],
    "ALGO": ["algorand", "algo"],
    "RUNE": ["thorchain", "rune"],
    "AAVE": ["aave"],
    "MKR": ["maker", "mkr"],
    "ETC": ["ethereum classic", "etc"],
    "BCH": ["bitcoin cash", "bch"],
    "XMR": ["monero", "xmr"],
    "FIL": ["filecoin", "fil"],
    "ICP": ["internet computer", "icp"],
    "RENDER": ["render", "rndr"],
    "INJ": ["injective", "inj"],
    "STX": ["stacks", "stx"],
    "SEI": ["sei"],
    "TIA": ["celestia", "tia"],
    "JUP": ["jupiter", "jup"],
}

# 预编译匹配正则：\b 符号 \b，避免 BTC 误配 WBTC / BTCSTORM
_SYMBOL_PATTERNS: Dict[str, re.Pattern] = {}
for _sym, _aliases in _SYMBOL_ALIASES.items():
    _parts = [re.escape(_sym)] + [re.escape(a) for a in _aliases]
    # 全名用词边界；纯符号要求两侧非字母数字
    _pattern = r"(?<![A-Za-z0-9])(?:" + "|".join(_parts) + r")(?![A-Za-z0-9])"
    _SYMBOL_PATTERNS[_sym] = re.compile(_pattern, re.IGNORECASE)


@dataclass
class NewsItem:
    """单条新闻。"""

    title: str
    summary: str
    url: str
    source: str
    published_at: datetime
    # 该新闻可能涉及的币种符号（大写，如 BTC）
    symbols: List[str] = field(default_factory=list)
    # 归类依据：cryptopanic 标签 / rss 匹配
    attribution: str = "rss"
    # 是否为宏观/行业级新闻（央行政策、监管、巨头高管变动等）。
    # 这类消息通常不含币种代码，不做币种归类，改由 AI 判断对币圈的影响。
    is_macro: bool = False

    @property
    def fingerprint(self) -> str:
        """标题归一化后的哈希，用于跨源去重。"""
        return news_fingerprint(self.title)

    def to_dict(self) -> Dict:
        return {
            "title": self.title,
            "summary": self.summary,
            "url": self.url,
            "source": self.source,
            "published_at": self.published_at.isoformat(),
            "symbols": self.symbols,
            "attribution": self.attribution,
            "is_macro": self.is_macro,
        }


def news_fingerprint(title: str) -> str:
    """标题归一化后取哈希，作为跨源去重依据。"""
    normalized = re.sub(r"[^a-z0-9]+", "", title.lower())
    return hashlib.md5(normalized.encode("utf-8")).hexdigest()


def _parse_datetime(value) -> Optional[datetime]:
    """把各种时间格式解析为带时区的 datetime。"""
    if value is None:
        return None
    if isinstance(value, datetime):
        dt = value
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    try:
        # feedparser 的 published_parsed 是 UTC struct_time
        import calendar

        if isinstance(value, (tuple, list)) and len(value) >= 6:
            return datetime.fromtimestamp(calendar.timegm(value[:6]), tz=timezone.utc)
    except Exception:
        pass
    if isinstance(value, str):
        text = value.strip()
        for fmt in ("%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%dT%H:%M:%SZ", "%Y-%m-%d %H:%M:%S"):
            try:
                dt = datetime.strptime(text, fmt)
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                return dt
            except ValueError:
                continue
    return None


def match_symbols_in_text(text: str) -> List[str]:
    """在文本中匹配币种符号与全名。"""
    if not text:
        return []
    found = []
    for sym, pattern in _SYMBOL_PATTERNS.items():
        if pattern.search(text):
            found.append(sym)
    return found


def _strip_html(text: str) -> str:
    """去掉 RSS summary 里的 HTML 标签。"""
    if not text:
        return ""
    text = re.sub(r"<[^>]+>", " ", text)
    text = re.sub(r"&[a-zA-Z#0-9]+;", " ", text)
    return re.sub(r"\s+", " ", text).strip()


class NewsFetcher:
    """新闻抓取器：汇总 RSS 与 CryptoPanic，统一去重与归类。"""

    def __init__(self):
        # 本次进程内已被永久拒绝（403/404/410）的源，避免每轮重复请求并刷屏日志。
        # 403 多为 Cloudflare 对服务器出口 IP 的封禁，换 UA 也无法绕过。
        self._disabled_feeds: Set[str] = set()
        self.session = requests.Session()
        self.session.headers.update(
            {
                # 使用诚实的 RSS 阅读器 UA，而不是伪装成浏览器。
                # CoinDesk 等站点会对「自称浏览器但无真实浏览器指纹」的直连请求限流（429），
                # 实测改用阅读器 UA 后所有源均可正常抓取。
                "User-Agent": "okx-ai-news-bot/1.0 (+https://github.com/okx-bot)",
                "Accept": "application/rss+xml, application/xml, application/json, text/xml, */*",
            }
        )

    # ---------------- RSS ----------------
    def fetch_rss(self, feed_url: str, is_macro: bool = False) -> List[NewsItem]:
        """抓取并解析单个 RSS 源。is_macro=True 表示这是宏观/行业级新闻源。"""
        items: List[NewsItem] = []
        resp = None
        # 已在本次进程内确认被永久拒绝的源，直接跳过，不再刷屏
        if feed_url in self._disabled_feeds:
            return items
        # 部分站点（如 CryptoSlate）有较严格的限流，遇到 429 做退避重试
        for attempt in range(1, config.NEWS_FETCH_RETRIES + 1):
            try:
                resp = self.session.get(feed_url, timeout=config.NEWS_FETCH_TIMEOUT)
                # 403/404/410 属于源站封禁或源已失效，重试无意义
                if resp.status_code in (403, 404, 410):
                    self._disabled_feeds.add(feed_url)
                    log(
                        f"RSS 源不可用({resp.status_code}) {feed_url}，"
                        f"本次运行内跳过（可在 .env 的 NEWS_RSS_FEEDS 中移除）"
                    )
                    return []
                if resp.status_code == 429:
                    if attempt < config.NEWS_FETCH_RETRIES:
                        delay = config.NEWS_FETCH_RETRY_DELAY_SEC * attempt
                        log(f"RSS 源限流(429) {feed_url}，{delay}s 后重试")
                        time.sleep(delay)
                        continue
                resp.raise_for_status()
                break
            except Exception as e:
                if attempt < config.NEWS_FETCH_RETRIES and "429" in str(e):
                    delay = config.NEWS_FETCH_RETRY_DELAY_SEC * attempt
                    log(f"RSS 源限流(429) {feed_url}，{delay}s 后重试")
                    time.sleep(delay)
                    continue
                log(f"RSS 抓取失败 {feed_url}: {e}")
                return []

        if resp is None or not getattr(resp, "ok", False):
            log(f"RSS 抓取失败 {feed_url}: 连续 {config.NEWS_FETCH_RETRIES} 次被限流")
            return []

        try:
            parsed = feedparser.parse(resp.content)
            source = parsed.feed.get("title") or feed_url
            for entry in parsed.entries:
                title = _strip_html(entry.get("title", "")).strip()
                if not title:
                    continue
                published = _parse_datetime(
                    entry.get("published_parsed")
                    or entry.get("updated_parsed")
                    or entry.get("published")
                )
                if published is None:
                    continue
                summary = _strip_html(entry.get("summary", ""))[: config.NEWS_SUMMARY_MAX_CHARS]
                items.append(
                    NewsItem(
                        title=title,
                        summary=summary,
                        url=entry.get("link", ""),
                        source=source,
                        published_at=published,
                        attribution="macro" if is_macro else "rss",
                        is_macro=is_macro,
                    )
                )
        except Exception as e:
            log(f"RSS 解析失败 {feed_url}: {e}")
        return items

    # ---------------- CryptoPanic ----------------
    def fetch_cryptopanic(self) -> List[NewsItem]:
        """抓取 CryptoPanic 行情/新闻，带币种标签。"""
        items: List[NewsItem] = []
        if not config.CRYPTOPANIC_ENABLED or not config.CRYPTOPANIC_TOKEN:
            return items
        try:
            resp = self.session.get(
                config.CRYPTOPANIC_URL,
                params={
                    "auth_token": config.CRYPTOPANIC_TOKEN,
                    "kind": "news",
                },
                timeout=config.NEWS_FETCH_TIMEOUT,
            )
            resp.raise_for_status()
            data = resp.json()
            allowed = set(config.CRYPTOPANIC_CURRENCIES)
            for post in data.get("results", []) or []:
                title = _strip_html(post.get("title", "")).strip()
                if not title:
                    continue
                published = _parse_datetime(post.get("published_at"))
                if published is None:
                    continue
                currencies = [c.upper() for c in (post.get("currencies") or [])]
                if allowed and not (set(currencies) & allowed):
                    continue
                source_info = post.get("source") or {}
                source_name = source_info.get("title") if isinstance(source_info, dict) else str(source_info)
                items.append(
                    NewsItem(
                        title=title,
                        summary=_strip_html(post.get("body", ""))[: config.NEWS_SUMMARY_MAX_CHARS],
                        url=post.get("url", ""),
                        source=source_name or "cryptopanic",
                        published_at=published,
                        symbols=currencies,
                        attribution="cryptopanic",
                    )
                )
        except Exception as e:
            log(f"CryptoPanic 抓取失败: {e}")
        return items

    # ---------------- 汇总 ----------------
    def fetch_all(self) -> List[NewsItem]:
        """抓取所有来源，合并去重并按新鲜度过滤。"""
        all_items: List[NewsItem] = []
        for feed_url in config.NEWS_RSS_FEEDS:
            all_items.extend(self.fetch_rss(feed_url))
        all_items.extend(self.fetch_cryptopanic())

        # 宏观/行业级新闻源（央行政策、监管、巨头高管变动等）
        if config.MACRO_NEWS_ENABLED:
            for feed_url in config.MACRO_RSS_FEEDS:
                all_items.extend(self.fetch_rss(feed_url, is_macro=True))

        # 跨源去重：同一标题只保留第一条
        seen: Set[str] = set()
        deduped: List[NewsItem] = []
        for item in all_items:
            fp = item.fingerprint
            if fp in seen:
                continue
            seen.add(fp)
            deduped.append(item)

        # 过滤过期新闻
        cutoff = datetime.now(timezone.utc) - timedelta(minutes=config.NEWS_MAX_AGE_MIN)
        fresh = [i for i in deduped if i.published_at >= cutoff]

        # RSS 来源补齐币种归类（CryptoPanic 的标签已在抓取时带上）
        for item in fresh:
            if item.attribution == "cryptopanic":
                continue
            # 宏观新闻不做币种归类，symbols 保持为空
            if item.is_macro:
                continue
            item.symbols = match_symbols_in_text(f"{item.title} {item.summary}")

        # 保留规则：
        # - 个股新闻：必须能归类到币种
        # - 宏观新闻：无需币种代码，保留待 AI 判断其对币圈的影响
        matched = [i for i in fresh if i.symbols or i.is_macro]
        matched.sort(key=lambda x: x.published_at, reverse=True)

        macro_count = sum(1 for i in matched if i.is_macro)
        log(
            f"新闻抓取完成：原始 {len(all_items)} 条 -> 去重 {len(deduped)} 条 "
            f"-> {config.NEWS_MAX_AGE_MIN}分钟内 {len(fresh)} 条 -> 可归类 {len(matched)} 条 "
            f"(含宏观 {macro_count} 条)"
        )
        return matched[: config.NEWS_MAX_ITEMS]

    def fetch_macro(self) -> List[NewsItem]:
        """只返回宏观/行业级新闻（用于单独做 AI 预筛）。"""
        if not config.MACRO_NEWS_ENABLED:
            return []
        items: List[NewsItem] = []
        for feed_url in config.MACRO_RSS_FEEDS:
            items.extend(self.fetch_rss(feed_url, is_macro=True))

        seen: Set[str] = set()
        deduped: List[NewsItem] = []
        for item in items:
            fp = item.fingerprint
            if fp in seen:
                continue
            seen.add(fp)
            deduped.append(item)

        cutoff = datetime.now(timezone.utc) - timedelta(minutes=config.NEWS_MAX_AGE_MIN)
        fresh = [i for i in deduped if i.published_at >= cutoff]
        fresh.sort(key=lambda x: x.published_at, reverse=True)
        return fresh[: config.MACRO_PRESCREEN_MAX_ITEMS]

    def fetch_for_symbols(self, symbols: List[str]) -> Dict[str, List[NewsItem]]:
        """按币种分组返回新闻。symbols 为大写基础币符号列表。"""
        result: Dict[str, List[NewsItem]] = {s: [] for s in symbols}
        for item in self.fetch_all():
            for sym in item.symbols:
                if sym in result:
                    result[sym].append(item)
        return result
