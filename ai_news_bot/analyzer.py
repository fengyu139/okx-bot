# -*- coding: utf-8 -*-
"""
新闻分析器：构造 prompt，让 AI 读新闻给出交易信号，并把输出解析为严格校验过的结构。

设计要点：
- AI 只输出「方向 + 置信度 + 止盈止损 + 持仓时长」，不决定仓位大小
- 任何不合规字段都用保守默认值兜底，action 一律降级为 HOLD（宁可漏单不可乱单）
"""
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Dict, List, Optional

from . import config
from .logging_setup import log
from .llm_client import DeepSeekClient, LLMResult
from .news_source import NewsItem

# 合法枚举
ACTIONS = ("LONG", "SHORT", "HOLD")
SENTIMENTS = ("bullish", "bearish", "neutral")
RISK_LEVELS = ("low", "medium", "high")
IMPACT_LEVELS = ("low", "medium", "high")
CREDIBILITY_LEVELS = ("low", "medium", "high")
TIMELINESS_LEVELS = ("low", "medium", "high")
NEWS_TYPES = ("official", "rumor", "opinion", "analysis", "noise")
# 驱动类型：宏观（影响整个币圈）/ 行业（影响板块）/ 个体（只影响特定币种）
DRIVERS = ("macro", "sector", "idiosyncratic")

SYSTEM_PROMPT = """你是一名资深的加密货币市场新闻分析师。

你的任务：根据给定的加密货币相关新闻，判断该币种短中期（数小时到数天）的消息面方向，
并输出结构化的交易信号。

分析原则：
1. 只依据给定新闻做判断，不要臆测新闻中没有的信息，不要补充你的先验知识。
2. 严格区分「已发生的事实」与「传闻 / 观点 / 推测」。传闻类信息的权重应显著降低。
3. 区分「利好该币种」与「利好整个行业但对该币种无直接影响」。
4. 关注消息的时效性：越新的消息权重越高。注意每条新闻都标注了来源与时间。
5. 来源可信度有高低：官方公告 > 权威媒体报道 > 匿名爆料 > 社媒传言。
6. 如果新闻内容对价格方向没有明确指向（例如纯技术科普、泛泛的行业评论、明显无关的噪音），
   必须返回 HOLD，不要为了给结论而强行判断。
7. confidence 反映你对判断的把握程度。证据不足或有明显矛盾时给出低分（低于 0.5）。
8. take_profit_pct 与 stop_loss_pct 是相对入场价的百分比，必须在合理范围内：
   take_profit_pct 在 2 到 20 之间，stop_loss_pct 在 1 到 10 之间。
9. reasoning 用不超过 80 个字说明判断依据，必须引用新闻中的具体事实。

你必须只输出一个 JSON 对象，不要输出任何其它文字或解释。JSON 结构如下：
{
  "action": "LONG | SHORT | HOLD",
  "confidence": 0.0,
  "sentiment": "bullish | bearish | neutral",
  "reasoning": "判断依据，不超过80字",
  "risk_level": "low | medium | high",
  "take_profit_pct": 6.0,
  "stop_loss_pct": 5.0,
  "holding_hours": 48,
  "impact": "low | medium | high",
  "credibility": "low | medium | high",
  "timeliness": "low | medium | high",
  "news_type": "official | rumor | opinion | analysis | noise",
  "driver": "macro | sector | idiosyncratic"
}

各字段含义：
- action: 交易方向。HOLD 表示无明确方向
- confidence: 整体把握程度 (0~1)
- sentiment: 消息面情绪倾向
- reasoning: 判断依据，必须引用新闻中的具体事实
- risk_level: 该信号的风险等级
- take_profit_pct / stop_loss_pct: 相对入场价的百分比
- holding_hours: 建议持仓时长（小时）
- impact: 这批消息对价格的影响程度（利空砸盘 / 重大利好 / 影响有限）
- credibility: 消息来源的可信度（官方公告 > 权威媒体报道 > 匿名爆料 > 社媒传言）
- timeliness: 消息的时效性（几小时内的新消息 > 几天前的旧闻）
- news_type: 消息性质，用于区分事实与噪音
- driver: 驱动类型，判断这批消息的影响范围：
    - macro（宏观）：影响整个加密市场，例如央行货币政策、利率决议、监管政策、
      宏观经济数据、传统金融重大事件、加密行业巨头高管变动或公司危机。
      这类消息会同时影响所有主流币种，标的币种的行情数据仅供参照。
    - sector（行业）：影响某个板块或生态，例如某条公链的 DeFi 生态、
      某类资产（AI/RWA/DePIN）的整体叙事、某协议被攻击。
    - idiosyncratic（个体）：只影响特定币种，例如该币种的上币下币、
      该币种项目的融资、解锁、团队动向。

注意：如果给定的新闻里包含宏观消息，必须在 reasoning 中明确指出是哪一条宏观消息
驱动了判断，以及它对该币种是利好还是利空。
"""

PRESCREEN_SYSTEM_PROMPT = """你是一名加密市场宏观消息分析师。

你会收到一批来自财经媒体与官方渠道的宏观/行业级新闻（央行政策、宏观经济数据、
监管动向、传统金融重大事件、行业巨头高管变动等）。

你的任务：筛出其中**对比特币及整个加密市场有实质影响**的条目，并标注方向。

判断标准：
- 有实质影响：央行加息/降息/流动性变化、CPI 与就业等关键数据、监管政策变化、
  银行/巨头系统性风险、影响全行业的重大技术事故或安全事件、
  头部企业高管变动或重大危机、传统金融市场的重大冲击事件。
- 无实质影响：个股财报、体育娱乐、地区冲突中与金融无关的部分、
  泛泛的行业评论、日常天气预报、无关的科技新闻、与加密市场无明确传导路径的内容。

对于有实质影响的条目，给出方向：
- bullish（利好）：流动性宽松、监管友好、风险偏好上升、机构采用增加等
- bearish（利空）：流动性收紧、监管收紧、风险规避上升、机构抛售等
- neutral：有影响但方向不明

只输出一个 JSON 对象，不要输出任何其它文字或解释。JSON 结构如下：
{
  "relevant": [
    {
      "index": 0,
      "direction": "bullish | bearish | neutral",
      "impact": "low | medium | high",
      "reason": "不超过40字的中文说明"
    }
  ]
}

index 是该新闻在输入列表中的序号（从 0 开始）。只列出有实质影响的条目，
没有则返回空数组。"""

RECHECK_SYSTEM_PROMPT = """你是一名资深的加密货币市场新闻分析师，正在复查一笔已开立的仓位。

你会收到：当前持仓信息（方向、入场价、当前价、已设止盈止损）以及该币种最近的新闻。

请判断这笔持仓的逻辑是否仍然成立：
- 如果新闻面已经明确反转（利空却持多、或利好却持空），返回 CLOSE 平仓。
- 如果新闻面仍支持原方向，返回 HOLD 继续持有。
- 如果没有新的、足以改变判断的消息，返回 HOLD。

同样只输出一个 JSON 对象，不要输出任何其它文字：
{
  "action": "HOLD | CLOSE",
  "confidence": 0.0,
  "reasoning": "复查判断依据，不超过80字"
}"""


@dataclass
class AISignal:
    """经过校验的交易信号。"""

    symbol: str
    action: str = "HOLD"
    confidence: float = 0.0
    sentiment: str = "neutral"
    reasoning: str = ""
    risk_level: str = "medium"
    take_profit_pct: float = 5.0
    stop_loss_pct: float = 3.0
    holding_hours: int = 24
    # 影响程度：低/中/高
    impact: str = "medium"
    # 可信度：消息来源可靠程度
    credibility: str = "medium"
    # 时效性：消息新鲜度
    timeliness: str = "medium"
    # 消息性质：official / rumor / opinion / analysis / noise
    news_type: str = "analysis"
    # 驱动类型：macro（整个币圈）/ sector（板块）/ idiosyncratic（个体）
    driver: str = "idiosyncratic"
    # 解析过程中是否发生过降级（用于日志与审计）
    degraded: bool = False
    cost: float = 0.0

    @property
    def required_confidence(self) -> float:
        """
        该信号所需的最低置信度。

        宏观驱动的信号门槛更高：宏观消息噪音大、且传导到币价常有时滞，
        对「降息」这类消息过度敏感容易追高。
        """
        if self.driver == "macro":
            return config.AI_MACRO_MIN_CONFIDENCE
        return config.AI_MIN_CONFIDENCE

    @property
    def is_tradeable(self) -> bool:
        """是否构成可执行的开仓信号。"""
        return (
            self.action in ("LONG", "SHORT")
            and self.confidence >= self.required_confidence
        )

    def to_dict(self) -> Dict:
        return {
            "symbol": self.symbol,
            "action": self.action,
            "confidence": round(self.confidence, 4),
            "sentiment": self.sentiment,
            "reasoning": self.reasoning,
            "risk_level": self.risk_level,
            "take_profit_pct": self.take_profit_pct,
            "stop_loss_pct": self.stop_loss_pct,
            "holding_hours": self.holding_hours,
            "impact": self.impact,
            "credibility": self.credibility,
            "timeliness": self.timeliness,
            "news_type": self.news_type,
            "driver": self.driver,
            "degraded": self.degraded,
            "cost": round(self.cost, 6),
        }

    def quality_score(self) -> float:
        """
        综合质量分 = 置信度 × 影响程度 × 可信度 × 时效性 的加权。

        用于日志与交易记录，便于事后统计「哪类消息质量高」。
        """
        level_weight = {"low": 0.6, "medium": 0.8, "high": 1.0}
        impact_w = level_weight.get(self.impact, 0.8)
        cred_w = level_weight.get(self.credibility, 0.8)
        time_w = level_weight.get(self.timeliness, 0.8)
        return round(self.confidence * impact_w * cred_w * time_w, 4)


@dataclass
class RecheckDecision:
    """持仓复查结论。"""

    should_close: bool = False
    confidence: float = 0.0
    reasoning: str = ""
    degraded: bool = False
    cost: float = 0.0


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def _build_news_block(news_items: List[NewsItem], max_items: int = 12) -> str:
    """把新闻列表拼成 prompt 里的文本块。宏观新闻会加 [宏观] 前缀标记。"""
    lines = []
    for i, item in enumerate(news_items[:max_items], 1):
        age_min = int(
            (datetime.now(timezone.utc) - item.published_at).total_seconds() / 60
        )
        age_desc = f"{age_min}分钟前" if age_min < 60 else f"{age_min // 60}小时前"
        tag = " [宏观/行业级]" if item.is_macro else ""
        lines.append(f"[{i}]{tag} (来源: {item.source} | 时间: {age_desc}) {item.title}")
        if item.summary:
            lines.append(f"    摘要: {item.summary[:300]}")
    return "\n".join(lines)


def _build_market_context(symbol: str, market: Optional[Dict]) -> str:
    """拼接市场行情上下文，辅助 AI 判断。"""
    if not market:
        return "行情数据: 无"
    return (
        f"行情数据: 现价 {market.get('price')} | 24h涨跌 {market.get('change_pct')}%"
        f" | 24h成交额 {market.get('quote_volume')} USDT"
    )


def parse_signal(symbol: str, result: LLMResult) -> AISignal:
    """
    把模型输出解析为严格校验过的 AISignal。

    任何字段不合规都用保守默认值兜底；若 action 不合法则直接降级为 HOLD。
    """
    signal = AISignal(symbol=symbol)
    if result.data is None:
        signal.degraded = True
        signal.reasoning = f"AI 返回解析失败: {result.error}"
        return signal

    data = result.data
    degraded = False

    # action
    raw_action = str(data.get("action", "")).strip().upper()
    if raw_action in ACTIONS:
        signal.action = raw_action
    else:
        signal.action = "HOLD"
        degraded = True
        log(f"[{symbol}] AI action 非法({raw_action!r})，降级为 HOLD")

    # confidence
    try:
        conf = float(data.get("confidence", 0))
        if conf != conf or conf < 0 or conf > 1:  # NaN 或越界
            raise ValueError
        signal.confidence = conf
    except (TypeError, ValueError):
        signal.confidence = 0.0
        degraded = True
        log(f"[{symbol}] AI confidence 非法，降级为 0")

    # sentiment
    raw_sent = str(data.get("sentiment", "")).strip().lower()
    if raw_sent in SENTIMENTS:
        signal.sentiment = raw_sent
    else:
        signal.sentiment = "neutral"
        degraded = True

    # risk_level
    raw_risk = str(data.get("risk_level", "")).strip().lower()
    if raw_risk in RISK_LEVELS:
        signal.risk_level = raw_risk
    else:
        signal.risk_level = "medium"
        degraded = True

    # impact（影响程度）
    raw_impact = str(data.get("impact", "")).strip().lower()
    if raw_impact in IMPACT_LEVELS:
        signal.impact = raw_impact
    else:
        signal.impact = "medium"
        degraded = True

    # credibility（可信度）
    raw_cred = str(data.get("credibility", "")).strip().lower()
    if raw_cred in CREDIBILITY_LEVELS:
        signal.credibility = raw_cred
    else:
        signal.credibility = "medium"
        degraded = True

    # timeliness（时效性）
    raw_time = str(data.get("timeliness", "")).strip().lower()
    if raw_time in TIMELINESS_LEVELS:
        signal.timeliness = raw_time
    else:
        signal.timeliness = "medium"
        degraded = True

    # news_type（消息性质）
    raw_ntype = str(data.get("news_type", "")).strip().lower()
    if raw_ntype in NEWS_TYPES:
        signal.news_type = raw_ntype
    else:
        signal.news_type = "analysis"
        degraded = True

    # driver（驱动类型）
    raw_driver = str(data.get("driver", "")).strip().lower()
    if raw_driver in DRIVERS:
        signal.driver = raw_driver
    else:
        signal.driver = "idiosyncratic"
        degraded = True

    # reasoning
    reasoning = str(data.get("reasoning", "") or "").strip()
    signal.reasoning = reasoning[:200]

    # take_profit_pct / stop_loss_pct：钳制到合理区间
    try:
        tp = float(data.get("take_profit_pct", 5.0))
        clamped_tp = _clamp(tp, config.AI_TP_PCT_MIN, config.AI_TP_PCT_MAX)
        if abs(clamped_tp - tp) > 1e-9:
            degraded = True
        signal.take_profit_pct = round(clamped_tp, 2)
    except (TypeError, ValueError):
        signal.take_profit_pct = 5.0
        degraded = True

    try:
        sl = float(data.get("stop_loss_pct", 3.0))
        clamped_sl = _clamp(sl, config.AI_SL_PCT_MIN, config.AI_SL_PCT_MAX)
        if abs(clamped_sl - sl) > 1e-9:
            degraded = True
        signal.stop_loss_pct = round(clamped_sl, 2)
    except (TypeError, ValueError):
        signal.stop_loss_pct = 3.0
        degraded = True

    # holding_hours
    try:
        hours = int(float(data.get("holding_hours", 24)))
        clamped_hours = max(config.AI_HOLD_HOURS_MIN, min(config.AI_HOLD_HOURS_MAX, hours))
        if clamped_hours != hours:
            degraded = True
        signal.holding_hours = clamped_hours
    except (TypeError, ValueError):
        signal.holding_hours = 24
        degraded = True

    signal.degraded = degraded
    signal.cost = result.cost
    return signal


def analyze_news(
    client: DeepSeekClient,
    symbol: str,
    news_items: List[NewsItem],
    market: Optional[Dict] = None,
) -> AISignal:
    """让 AI 分析某个币种的新闻，产出交易信号。"""
    if not news_items:
        return AISignal(symbol=symbol, reasoning="无相关新闻，跳过分析")

    news_block = _build_news_block(news_items)
    market_block = _build_market_context(symbol, market)
    # 若新闻中含宏观消息，提示 AI 这批消息可能驱动整个币圈
    has_macro = any(n.is_macro for n in news_items)
    macro_hint = (
        "\n注意：本批新闻中包含宏观/行业级消息（标记为 [宏观/行业级]）。"
        "如果判断是由宏观消息驱动的，请把 driver 设为 macro，"
        "并在 reasoning 中说明该宏观消息对比特币及加密市场的传导逻辑。"
        "\n"
        if has_macro
        else ""
    )
    user_prompt = (
        f"标的币种: {symbol}\n"
        f"{market_block}\n\n"
        f"以下是关于 {symbol} 的相关新闻（按时间倒序）：\n"
        f"{news_block}\n\n"
        f"{macro_hint}"
        f"请判断 {symbol} 的消息面方向并输出 JSON。"
    )

    result = client.chat_json(SYSTEM_PROMPT, user_prompt)
    signal = parse_signal(symbol, result)
    log(
        f"AI 分析 [{symbol}]: action={signal.action} confidence={signal.confidence:.2f} "
        f"sentiment={signal.sentiment} 驱动={signal.driver} 影响={signal.impact} "
        f"可信={signal.credibility} 时效={signal.timeliness} 类型={signal.news_type} "
        f"tp={signal.take_profit_pct}% sl={signal.stop_loss_pct}% "
        f"hold={signal.holding_hours}h 门槛={signal.required_confidence:.2f}"
        f"{' [已降级]' if signal.degraded else ''}"
    )
    log(f"    依据: {signal.reasoning}")
    return signal


@dataclass
class MacroRelevance:
    """宏观消息的预筛结果。"""

    news_item: NewsItem
    direction: str = "neutral"  # bullish / bearish / neutral
    impact: str = "medium"  # low / medium / high
    reason: str = ""
    cost: float = 0.0


def prescreen_macro_news(
    client: DeepSeekClient,
    news_items: List[NewsItem],
) -> List[MacroRelevance]:
    """
    宏观相关性预筛。

    把一批宏观/行业级新闻一次性交给 AI，让它筛出「对比特币及整个加密市场
    有实质影响」的条目并标注方向。返回保留下来的条目及其方向判断。

    调用失败时保守返回空列表（宁可漏单不可乱单）。
    """
    if not news_items:
        return []

    lines = []
    for i, item in enumerate(news_items):
        age_min = int(
            (datetime.now(timezone.utc) - item.published_at).total_seconds() / 60
        )
        age_desc = f"{age_min}分钟前" if age_min < 60 else f"{age_min // 60}小时前"
        lines.append(f"[{i}] (来源: {item.source} | 时间: {age_desc}) {item.title}")
        if item.summary:
            lines.append(f"    摘要: {item.summary[:200]}")

    user_prompt = (
        "以下是宏观/行业级新闻列表，请筛出对比特币及整个加密市场有实质影响的条目：\n"
        + "\n".join(lines)
        + "\n\n请输出 JSON。"
    )

    # 预筛只需结构化输出，用较小的 max_tokens 控制成本
    result = client.chat_json(
        PRESCREEN_SYSTEM_PROMPT,
        user_prompt,
        temperature=0.1,
        max_tokens=1200,
    )
    if result.data is None:
        log(f"宏观消息预筛失败: {result.error}")
        return []

    relevant = result.data.get("relevant")
    if not isinstance(relevant, list):
        log("宏观消息预筛返回格式异常，忽略本轮宏观新闻")
        return []

    kept: List[MacroRelevance] = []
    for entry in relevant:
        if not isinstance(entry, dict):
            continue
        try:
            idx = int(entry.get("index"))
        except (TypeError, ValueError):
            continue
        if idx < 0 or idx >= len(news_items):
            continue

        direction = str(entry.get("direction", "neutral")).strip().lower()
        if direction not in ("bullish", "bearish", "neutral"):
            direction = "neutral"
        impact = str(entry.get("impact", "medium")).strip().lower()
        if impact not in IMPACT_LEVELS:
            impact = "medium"
        reason = str(entry.get("reason", "") or "").strip()[:80]

        kept.append(
            MacroRelevance(
                news_item=news_items[idx],
                direction=direction,
                impact=impact,
                reason=reason,
                cost=result.cost,
            )
        )

    # 方向明确的排前面，让有限的 prompt 容量优先保留有效信息
    order = {"bearish": 0, "bullish": 1, "neutral": 2}
    kept.sort(key=lambda m: order.get(m.direction, 3))

    if kept:
        log(
            f"宏观消息预筛：{len(news_items)} 条 -> 保留 {len(kept)} 条相关"
            f"（成本 ${result.cost:.6f}）"
        )
        for m in kept:
            log(f"    [{m.direction}] {m.news_item.title[:60]} | {m.reason}")
    else:
        log(f"宏观消息预筛：{len(news_items)} 条均无实质影响")

    return kept


def recheck_position(
    client: DeepSeekClient,
    symbol: str,
    side: str,
    entry_price: float,
    current_price: float,
    stop_price: Optional[float],
    take_profit_price: Optional[float],
    news_items: List[NewsItem],
) -> RecheckDecision:
    """让 AI 复查持仓逻辑是否仍然成立。"""
    if not news_items:
        return RecheckDecision(should_close=False, reasoning="无新消息，保持持仓")

    direction = "多单" if side == "long" else "空单"
    news_block = _build_news_block(news_items, max_items=8)
    user_prompt = (
        f"当前持仓: {symbol} {direction}\n"
        f"入场价: {entry_price} | 当前价: {current_price}\n"
        f"止损价: {stop_price if stop_price else '未设置'} | "
        f"止盈价: {take_profit_price if take_profit_price else '未设置'}\n\n"
        f"最近关于 {symbol} 的新闻：\n"
        f"{news_block}\n\n"
        f"请判断该持仓的消息面逻辑是否仍然成立，若已明确反转则返回 CLOSE。"
    )

    result = client.chat_json(RECHECK_SYSTEM_PROMPT, user_prompt)
    decision = RecheckDecision(cost=result.cost)
    if result.data is None:
        decision.degraded = True
        decision.reasoning = f"AI 返回解析失败: {result.error}"
        log(f"[{symbol}] 复查解析失败，保持持仓（安全默认）")
        return decision

    raw_action = str(result.data.get("action", "")).strip().upper()
    if raw_action == "CLOSE":
        decision.should_close = True
    else:
        decision.should_close = False
    try:
        decision.confidence = float(result.data.get("confidence", 0))
    except (TypeError, ValueError):
        decision.confidence = 0.0
        decision.degraded = True
    decision.reasoning = str(result.data.get("reasoning", "") or "").strip()[:200]
    log(
        f"AI 复查 [{symbol}]: {'平仓' if decision.should_close else '继续持有'} "
        f"confidence={decision.confidence:.2f} 依据: {decision.reasoning}"
    )
    return decision
