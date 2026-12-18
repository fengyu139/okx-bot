# -*- coding: utf-8 -*-
"""
配置加载：全部参数支持通过 .env 覆盖，未配置时使用代码内默认值。

用法：
    from ai_news_bot import config
    print(config.DEEPSEEK_MODEL)
"""
import os
from typing import List

from dotenv import load_dotenv

load_dotenv()


def _env_str(name: str, default: str = "") -> str:
    raw = os.getenv(name)
    if raw is None:
        return default
    raw = raw.strip()
    return raw if raw else default


def _env_float(name: str, default: float) -> float:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return int(float(raw))
    except ValueError:
        return default


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _env_optional_float(name: str, default=None):
    """
    读取可选浮点数。未配置或非法时返回 default（可为 None）。

    与 _env_float 的区别是允许默认值为 None，用于「配置了就启用、没配就不检查」的语义。
    """
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def _env_list(name: str, default: List[str]) -> List[str]:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    items = [s.strip() for s in raw.split(",") if s.strip()]
    return items if items else default


# ---------------- LLM（支持 deepseek / openai 切换） ----------------
# 切换模型只需改 .env：
#   LLM_PROVIDER=openai
#   OPENAI_API_KEY=sk-...
#   OPENAI_MODEL=gpt-4o-mini
# 不配置时保持原行为：DeepSeek + deepseek-chat
LLM_PROVIDER = _env_str("LLM_PROVIDER", "deepseek").strip().lower()
# 统一配置（新方案，优先）
LLM_API_KEY = _env_str("LLM_API_KEY")
LLM_MODEL = _env_str("LLM_MODEL")
LLM_BASE_URL = _env_str("LLM_BASE_URL")
LLM_TIMEOUT = _env_int("LLM_TIMEOUT", 60)
LLM_MAX_TOKENS = _env_int("LLM_MAX_TOKENS", 1500)
LLM_TEMPERATURE = _env_float("LLM_TEMPERATURE", 0.2)
LLM_MAX_RETRIES = _env_int("LLM_MAX_RETRIES", 3)
LLM_INPUT_PRICE_PER_M = _env_float("LLM_INPUT_PRICE_PER_M", 0.0)
LLM_OUTPUT_PRICE_PER_M = _env_float("LLM_OUTPUT_PRICE_PER_M", 0.0)

# OpenAI 配置（api.openai.com 时可省略 BASE_URL）
OPENAI_API_KEY = _env_str("OPENAI_API_KEY")
OPENAI_MODEL = _env_str("OPENAI_MODEL", "gpt-4o-mini")
OPENAI_BASE_URL = _env_str("OPENAI_BASE_URL", "https://api.openai.com/v1")
# 计价（美元/百万 token），用于成本估算，可按实际账单调整
OPENAI_INPUT_PRICE_PER_M = _env_float("OPENAI_INPUT_PRICE_PER_M", 0.15)
OPENAI_OUTPUT_PRICE_PER_M = _env_float("OPENAI_OUTPUT_PRICE_PER_M", 0.60)
OPENAI_TIMEOUT = _env_int("OPENAI_TIMEOUT", 60)
OPENAI_MAX_TOKENS = _env_int("OPENAI_MAX_TOKENS", 1500)
OPENAI_TEMPERATURE = _env_float("OPENAI_TEMPERATURE", 0.2)
OPENAI_MAX_RETRIES = _env_int("OPENAI_MAX_RETRIES", 3)

# DeepSeek 旧配置保留兼容
DEEPSEEK_API_KEY = _env_str("DEEPSEEK_API_KEY")
DEEPSEEK_MODEL = _env_str("DEEPSEEK_MODEL", "deepseek-chat")
DEEPSEEK_BASE_URL = _env_str("DEEPSEEK_BASE_URL", "https://api.deepseek.com")
DEEPSEEK_TIMEOUT = _env_int("DEEPSEEK_TIMEOUT", 60)
DEEPSEEK_MAX_TOKENS = _env_int("DEEPSEEK_MAX_TOKENS", 1500)
DEEPSEEK_TEMPERATURE = _env_float("DEEPSEEK_TEMPERATURE", 0.2)
DEEPSEEK_MAX_RETRIES = _env_int("DEEPSEEK_MAX_RETRIES", 3)
DEEPSEEK_INPUT_PRICE_PER_M = _env_float("DEEPSEEK_INPUT_PRICE_PER_M", 0.27)
DEEPSEEK_OUTPUT_PRICE_PER_M = _env_float("DEEPSEEK_OUTPUT_PRICE_PER_M", 1.10)

if LLM_PROVIDER == "openai":
    LLM_API_KEY = LLM_API_KEY or OPENAI_API_KEY
    LLM_MODEL = LLM_MODEL or OPENAI_MODEL
    LLM_BASE_URL = LLM_BASE_URL or OPENAI_BASE_URL
    LLM_TIMEOUT = LLM_TIMEOUT if os.getenv("LLM_TIMEOUT") is not None else OPENAI_TIMEOUT
    LLM_MAX_TOKENS = LLM_MAX_TOKENS if os.getenv("LLM_MAX_TOKENS") is not None else OPENAI_MAX_TOKENS
    if os.getenv("LLM_TEMPERATURE") is None:
        LLM_TEMPERATURE = OPENAI_TEMPERATURE
    LLM_MAX_RETRIES = LLM_MAX_RETRIES if os.getenv("LLM_MAX_RETRIES") is not None else OPENAI_MAX_RETRIES
    LLM_INPUT_PRICE_PER_M = LLM_INPUT_PRICE_PER_M or OPENAI_INPUT_PRICE_PER_M
    LLM_OUTPUT_PRICE_PER_M = LLM_OUTPUT_PRICE_PER_M or OPENAI_OUTPUT_PRICE_PER_M
elif LLM_PROVIDER == "deepseek":
    LLM_API_KEY = LLM_API_KEY or DEEPSEEK_API_KEY
    LLM_MODEL = LLM_MODEL or DEEPSEEK_MODEL
    LLM_BASE_URL = LLM_BASE_URL or DEEPSEEK_BASE_URL
    if os.getenv("LLM_TIMEOUT") is None:
        LLM_TIMEOUT = DEEPSEEK_TIMEOUT
    if os.getenv("LLM_MAX_TOKENS") is None:
        LLM_MAX_TOKENS = DEEPSEEK_MAX_TOKENS
    if os.getenv("LLM_TEMPERATURE") is None:
        LLM_TEMPERATURE = DEEPSEEK_TEMPERATURE
    if os.getenv("LLM_MAX_RETRIES") is None:
        LLM_MAX_RETRIES = DEEPSEEK_MAX_RETRIES
    LLM_INPUT_PRICE_PER_M = LLM_INPUT_PRICE_PER_M or DEEPSEEK_INPUT_PRICE_PER_M
    LLM_OUTPUT_PRICE_PER_M = LLM_OUTPUT_PRICE_PER_M or DEEPSEEK_OUTPUT_PRICE_PER_M
else:
    raise ValueError(
        f"不支持的 LLM_PROVIDER: {LLM_PROVIDER}（可选 deepseek / openai）"
    )

# ---------------- 新闻源 ----------------
NEWS_RSS_FEEDS: List[str] = _env_list(
    "NEWS_RSS_FEEDS",
    [
        "https://cointelegraph.com/rss",
        "https://www.coindesk.com/arc/outboundfeeds/rss/",
        "https://decrypt.co/feed",
        "https://www.theblock.co/rss.xml",
        "https://bitcoinmagazine.com/feed",
        "https://cryptoslate.com/feed/",
        "https://www.newsbtc.com/feed/",
        "https://beincrypto.com/feed/",
        "https://cryptobriefing.com/feed/",
    ],
)
CRYPTOPANIC_TOKEN = _env_str("CRYPTOPANIC_TOKEN")
CRYPTOPANIC_ENABLED = _env_bool("CRYPTOPANIC_ENABLED", bool(CRYPTOPANIC_TOKEN))
CRYPTOPANIC_URL = _env_str("CRYPTOPANIC_URL", "https://cryptopanic.com/api/v1/posts/")
# 限定 CryptoPanic 只返回这些币种（留空表示不限制）
CRYPTOPANIC_CURRENCIES: List[str] = _env_list("CRYPTOPANIC_CURRENCIES", [])

# ---------------- 宏观新闻源 ----------------
# 宏观/行业级新闻（央行政策、监管、巨头高管变动、传统金融事件等）。
# 这类消息通常不含币种代码，需要单独采集并交由 AI 判断对币圈的影响。
MACRO_NEWS_ENABLED = _env_bool("MACRO_NEWS_ENABLED", True)
MACRO_RSS_FEEDS: List[str] = _env_list(
    "MACRO_RSS_FEEDS",
    [
        "https://www.federalreserve.gov/feeds/press_all.xml",
        "https://www.cnbc.com/id/100003114/device/rss/rss.html",
        "https://feeds.a.dj.com/rss/RSSMarketsMain.xml",
        "https://feeds.content.dowjones.io/public/rss/mw_topstories",
    ],
)
# 宏观新闻单次预筛最多送入 LLM 的条数，避免 prompt 过长
MACRO_PRESCREEN_MAX_ITEMS = _env_int("MACRO_PRESCREEN_MAX_ITEMS", 15)
NEWS_FETCH_TIMEOUT = _env_int("NEWS_FETCH_TIMEOUT", 20)
# 遇到 429 限流时的重试次数与退避基数（秒）
NEWS_FETCH_RETRIES = _env_int("NEWS_FETCH_RETRIES", 3)
NEWS_FETCH_RETRY_DELAY_SEC = _env_int("NEWS_FETCH_RETRY_DELAY_SEC", 5)
NEWS_MAX_AGE_MIN = _env_int("NEWS_MAX_AGE_MIN", 360)
NEWS_MAX_ITEMS = _env_int("NEWS_MAX_ITEMS", 40)
NEWS_POLL_INTERVAL_SEC = _env_int("NEWS_POLL_INTERVAL_SEC", 180)
# 单条新闻正文最大送入 LLM 的字符数，防止 token 爆炸
NEWS_SUMMARY_MAX_CHARS = _env_int("NEWS_SUMMARY_MAX_CHARS", 600)

# ---------------- 监控池 ----------------
UNIVERSE_SIZE = _env_int("UNIVERSE_SIZE", 20)
UNIVERSE_REFRESH_HOURS = _env_int("UNIVERSE_REFRESH_HOURS", 6)

# ---------------- 币安交易 ----------------
BINANCE_API_KEY = _env_str("BINANCE_API_KEY")
BINANCE_API_SECRET = _env_str("BINANCE_API_SECRET")
BINANCE_TESTNET = _env_bool("BINANCE_TESTNET", False)
AI_LEVERAGE = _env_int("AI_LEVERAGE", 10)
AI_MAX_CONCURRENT_POSITIONS = _env_int("AI_MAX_CONCURRENT_POSITIONS", 3)
# 最后一仓（占满可用余额）的保证金缓冲系数。
# 100% 会把可用余额全部用掉，交易所因手续费/浮动亏损再报 -2019，故留 5% 缓冲。
AI_LAST_POSITION_MARGIN_RATIO = _env_float("AI_LAST_POSITION_MARGIN_RATIO", 0.95)
AI_MIN_CONFIDENCE = _env_float("AI_MIN_CONFIDENCE", 0.6)
# 宏观驱动信号的独立置信度门槛（比个股更严：宏观消息噪音大、传导有时滞）
AI_MACRO_MIN_CONFIDENCE = _env_float("AI_MACRO_MIN_CONFIDENCE", 0.7)
# 宏观信号统一使用的开仓标的
MACRO_TRADE_SYMBOL = _env_str("MACRO_TRADE_SYMBOL", "BTCUSDT")
AI_MAX_HOLD_HOURS = _env_int("AI_MAX_HOLD_HOURS", 72)
AI_MIN_TRADE_INTERVAL_MIN = _env_int("AI_MIN_TRADE_INTERVAL_MIN", 30)
AI_COOLDOWN_AFTER_LOSS_MIN = _env_int("AI_COOLDOWN_AFTER_LOSS_MIN", 60)
AI_RECHECK_INTERVAL_MIN = _env_int("AI_RECHECK_INTERVAL_MIN", 20)
# 止盈后反手：同一币种在 N 小时内止盈平仓过，下次开仓强制反向上次止盈仓位的方向
AI_TP_REVERSE_ENABLED = _env_bool("AI_TP_REVERSE_ENABLED", True)
AI_TP_REVERSE_HOURS = _env_int("AI_TP_REVERSE_HOURS", 6)
# 12h 涨跌幅反向：信号方向与 12h 走势一致且涨跌幅超过阈值时反向开仓
# （例：看多但该币 12h 已涨超 6% -> 改开空）
AI_12H_REVERSE_ENABLED = _env_bool("AI_12H_REVERSE_ENABLED", True)
AI_12H_REVERSE_THRESHOLD_PCT = _env_float("AI_12H_REVERSE_THRESHOLD_PCT", 6.0)

# ---------------- 风控上限 ----------------
# 单笔止盈 / 止损的合理区间（%），超出则钳制，防止 AI 给出离谱数值
AI_TP_PCT_MIN = _env_float("AI_TP_PCT_MIN", 2.0)
AI_TP_PCT_MAX = _env_float("AI_TP_PCT_MAX", 20.0)
AI_SL_PCT_MIN = _env_float("AI_SL_PCT_MIN", 1.0)
AI_SL_PCT_MAX = _env_float("AI_SL_PCT_MAX", 10.0)
# AI 建议持仓时长区间（小时）
AI_HOLD_HOURS_MIN = _env_int("AI_HOLD_HOURS_MIN", 1)
AI_HOLD_HOURS_MAX = _env_int("AI_HOLD_HOURS_MAX", 168)
# 单日最大交易次数
AI_MAX_DAILY_TRADES = _env_int("AI_MAX_DAILY_TRADES", 10)
# 单日最大亏损（占初始余额百分比），超过则当日停止开新仓
AI_MAX_DAILY_LOSS_PCT = _env_float("AI_MAX_DAILY_LOSS_PCT", 5.0)

# ---------------- 路径 ----------------
PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LOG_FILE_PATH = os.path.join(PROJECT_ROOT, "logs", "ai-news-bot.log")
STATE_FILE_PATH = os.path.join(PROJECT_ROOT, "states", "ai_news_state.json")

# ---------------- MongoDB 存储 ----------------
# 配置了 MONGODB_URI 则优先用 MongoDB 保存状态与交易流水；
# 连接失败时自动降级为本地文件（STATE_FILE_PATH / TRADE_LOG_PATH），程序不中断。
MONGODB_URI = _env_str("MONGODB_URI")
MONGODB_DB = _env_str("MONGODB_DB", "ai-news")
MONGODB_TIMEOUT_MS = _env_int("MONGODB_TIMEOUT_MS", 5000)

# ---------------- 行情验证（硬性拦截） ----------------
# 成交量比下限：最近 15m 量 / 前 20 根均量。低于则视为缩量，流动性不足拒绝开仓
MARKET_MIN_VOLUME_RATIO = _env_float("MARKET_MIN_VOLUME_RATIO", 0.5)
# ATR 百分比下限（%）：低于则波动太小，止损易被日常波动扫掉
MARKET_MIN_ATR_PCT = _env_float("MARKET_MIN_ATR_PCT", 0.0)
# ATR 百分比上限（%）：高于则单次波动过大，风险超预算
MARKET_MAX_ATR_PCT = _env_float("MARKET_MAX_ATR_PCT", 8.0)
# 资金费率绝对值上限：超过说明情绪极端拥挤
MARKET_MAX_FUNDING_RATE = _env_float("MARKET_MAX_FUNDING_RATE", 0.001)
# 持仓量变化下限（%，近 1 小时）：大幅减仓说明流动性撤离
# 设为空字符串或负无穷则不检查（见 _env_optional_float）
MARKET_MIN_OI_CHANGE_PCT = _env_optional_float("MARKET_MIN_OI_CHANGE_PCT", None)
# 24h 涨跌幅绝对值上限（%）：避免追极端行情
MARKET_MAX_CHANGE_PCT_24H = _env_float("MARKET_MAX_CHANGE_PCT_24H", 25.0)
# 行情验证开关：设为 0 可整体关闭硬性拦截（仅建议调试时使用）
MARKET_VALIDATION_ENABLED = _env_bool("MARKET_VALIDATION_ENABLED", True)

# 止盈止损执行方式：
#   local（默认）—— 不挂交易所条件单，程序按标记价格监控，触发后手动市价平仓，盈亏可完整记录
#   exchange      —— 挂交易所 STOP_MARKET / TAKE_PROFIT_MARKET 条件单（成交后本地无盈亏记录）
TPSL_MODE = _env_str("TPSL_MODE", "local").strip().lower()

# ---------------- 币安公告 ----------------
# 是否采集币安官方公告（上币/下币/合约上线）
ANNOUNCEMENT_ENABLED = _env_bool("ANNOUNCEMENT_ENABLED", True)
ANNOUNCEMENT_CATALOG_ID = _env_str("ANNOUNCEMENT_CATALOG_ID", "48")
ANNOUNCEMENT_URL = _env_str(
    "ANNOUNCEMENT_URL",
    "https://www.binance.com/bapi/composite/v1/public/cms/article/list/query",
)
ANNOUNCEMENT_PAGE_SIZE = _env_int("ANNOUNCEMENT_PAGE_SIZE", 20)
# 公告最多回溯多少小时纳入分析（默认 72 小时，覆盖周末等新闻淡期）
ANNOUNCEMENT_MAX_AGE_MIN = _env_int("ANNOUNCEMENT_MAX_AGE_MIN", 4320)

# ---------------- 交易记录与报告 ----------------
# 结构化交易流水（JSONL）
TRADE_LOG_PATH = os.path.join(PROJECT_ROOT, "logs", "ai-news-trades.jsonl")
# HTML 监控报告输出路径
REPORT_PATH = os.path.join(PROJECT_ROOT, "logs", "ai-news-report.html")
# 每轮结束后是否刷新 HTML 报告
REPORT_ENABLED = _env_bool("REPORT_ENABLED", True)


def validate() -> None:
    """检查必需配置，缺失时抛错。"""
    missing = []
    if not LLM_API_KEY:
        missing.append(
            "LLM_API_KEY 或 " + ("OPENAI_API_KEY" if LLM_PROVIDER == "openai" else "DEEPSEEK_API_KEY")
        )
    if not BINANCE_API_KEY:
        missing.append("BINANCE_API_KEY")
    if not BINANCE_API_SECRET:
        missing.append("BINANCE_API_SECRET")
    if missing:
        raise RuntimeError("环境变量缺失，请在 .env 中配置：" + ", ".join(missing))
