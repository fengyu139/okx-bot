# -*- coding: utf-8 -*-
"""
交易记录与监控报告。

两条落盘通道：
1. JSONL 流水（logs/ai-news-trades.jsonl）—— 结构化、可审计、可统计
2. HTML 报告（logs/ai-news-report.html）—— 人工查看的监控面板

记录的完整链路：新闻 -> AI 判断 -> 风控 -> 行情验证 -> 订单 -> 盈亏 -> 异常。
"""
import html
import json
import os
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from . import config
from .logging_setup import log

# 事件类型
EVENT_NEWS = "news"
EVENT_AI_SIGNAL = "ai_signal"
EVENT_RISK_REJECT = "risk_reject"
EVENT_MARKET_REJECT = "market_reject"
EVENT_OPEN = "open"
EVENT_CLOSE = "close"
EVENT_ORDER_FAILED = "order_failed"
EVENT_ERROR = "error"
EVENT_INFO = "info"


class TradeLogger:
    """交易流水记录器。"""

    def __init__(self, path: Optional[str] = None):
        self.path = path or config.TRADE_LOG_PATH
        self.records: List[Dict[str, Any]] = []
        self._load_existing()

    def _load_existing(self):
        """载入已有流水，供 HTML 报告使用。"""
        try:
            if os.path.exists(self.path):
                with open(self.path, "r", encoding="utf-8") as f:
                    for line in f:
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            self.records.append(json.loads(line))
                        except (json.JSONDecodeError, ValueError):
                            continue
        except Exception:
            pass

    def record(
        self,
        event: str,
        symbol: str = "",
        data: Optional[Dict[str, Any]] = None,
        message: str = "",
    ):
        """写入一条流水记录。"""
        entry = {
            "ts": datetime.now(timezone.utc).isoformat(),
            "event": event,
            "symbol": symbol,
            "message": message,
        }
        if data:
            entry["data"] = data
        self.records.append(entry)
        try:
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            with open(self.path, "a", encoding="utf-8") as f:
                f.write(json.dumps(entry, ensure_ascii=False) + "\n")
        except Exception as e:
            log(f"交易流水写入失败: {e}")
        return entry

    # ---------- 语义化快捷方法 ----------
    def record_news(self, symbol: str, news_items: List):
        """记录一批新闻。"""
        self.record(
            EVENT_NEWS,
            symbol,
            {
                "count": len(news_items),
                "items": [
                    {
                        "title": n.title[:120],
                        "source": n.source,
                        "published_at": n.published_at.isoformat(),
                        "url": n.url,
                    }
                    for n in news_items[:12]
                ],
            },
            f"采集到 {len(news_items)} 条相关新闻",
        )

    def record_signal(self, signal):
        """记录 AI 判断结果。"""
        self.record(
            EVENT_AI_SIGNAL,
            signal.symbol,
            signal.to_dict(),
            f"AI: {signal.action} conf={signal.confidence:.2f} "
            f"驱动={signal.driver} 影响={signal.impact} 可信={signal.credibility} "
            f"时效={signal.timeliness} 门槛={signal.required_confidence:.2f} "
            f"质量分={signal.quality_score()}",
        )

    def record_risk_reject(self, symbol: str, reason: str, extra: Optional[Dict] = None):
        """记录风控拒绝。"""
        self.record(EVENT_RISK_REJECT, symbol, extra or {}, f"风控拒绝: {reason}")

    def record_market_reject(self, symbol: str, reason: str, snapshot: Optional[Dict] = None):
        """记录行情验证拒绝。"""
        self.record(
            EVENT_MARKET_REJECT, symbol, snapshot or {}, f"行情验证拒绝: {reason}"
        )

    def record_open(self, symbol: str, payload: Dict[str, Any]):
        """记录开仓。"""
        self.record(EVENT_OPEN, symbol, payload, f"开仓 {payload.get('side', '')}")

    def record_close(self, symbol: str, payload: Dict[str, Any]):
        """记录平仓。"""
        self.record(EVENT_CLOSE, symbol, payload, f"平仓 {payload.get('reason', '')}")

    def record_order_failed(self, symbol: str, action: str, error: str, extra: Optional[Dict] = None):
        """记录下单失败（开仓/平仓/保护单），用于在监控报告中体现失败原因。"""
        data = {"action": action, "error": error}
        if extra:
            data.update(extra)
        self.record(
            EVENT_ORDER_FAILED,
            symbol,
            data,
            f"{action}失败: {error}",
        )

    def record_error(self, context: str, error: str):
        """记录异常。"""
        self.record(EVENT_ERROR, "", {"context": context, "error": error}, f"异常: {error}")


# ---------------- HTML 报告 ----------------

_EVENT_LABELS = {
    EVENT_NEWS: "新闻",
    EVENT_AI_SIGNAL: "AI 判断",
    EVENT_RISK_REJECT: "风控拒绝",
    EVENT_MARKET_REJECT: "行情拒绝",
    EVENT_OPEN: "开仓",
    EVENT_CLOSE: "平仓",
    EVENT_ORDER_FAILED: "下单失败",
    EVENT_ERROR: "异常",
    EVENT_INFO: "信息",
}

_EVENT_COLORS = {
    EVENT_NEWS: "#6b7280",
    EVENT_AI_SIGNAL: "#2563eb",
    EVENT_RISK_REJECT: "#d97706",
    EVENT_MARKET_REJECT: "#d97706",
    EVENT_OPEN: "#059669",
    EVENT_CLOSE: "#7c3aed",
    EVENT_ORDER_FAILED: "#dc2626",
    EVENT_ERROR: "#dc2626",
    EVENT_INFO: "#6b7280",
}


def _esc(value: Any) -> str:
    """HTML 转义。"""
    return html.escape(str(value), quote=True)


def _fmt_num(value: Any, digits: int = 2, suffix: str = "") -> str:
    """数字格式化，非法值显示为 -。"""
    try:
        return f"{float(value):.{digits}f}{suffix}"
    except (TypeError, ValueError):
        return "-"


def build_html_report(
    records: List[Dict[str, Any]],
    state,
    output_path: Optional[str] = None,
) -> str:
    """
    生成 HTML 监控报告。

    包含：概览统计、当前持仓表、交易流水明细。
    """
    path = output_path or config.REPORT_PATH
    now = datetime.now(timezone.utc)

    # ---- 统计 ----
    opens = [r for r in records if r.get("event") == EVENT_OPEN]
    closes = [r for r in records if r.get("event") == EVENT_CLOSE]
    errors = [r for r in records if r.get("event") == EVENT_ERROR]
    order_failed = [r for r in records if r.get("event") == EVENT_ORDER_FAILED]
    risk_rejects = [r for r in records if r.get("event") == EVENT_RISK_REJECT]
    market_rejects = [r for r in records if r.get("event") == EVENT_MARKET_REJECT]
    signals = [r for r in records if r.get("event") == EVENT_AI_SIGNAL]

    realized = 0.0
    for r in closes:
        pnl = (r.get("data") or {}).get("pnl")
        if pnl is not None:
            try:
                realized += float(pnl)
            except (TypeError, ValueError):
                pass

    daily = state.daily
    positions = state.positions

    # ---- 概览卡片 ----
    cards = [
        ("当前持仓", len(positions), ""),
        ("开仓次数", len(opens), ""),
        ("平仓次数", len(closes), ""),
        ("累计已实现盈亏", f"{realized:+.2f}", "USDT"),
        ("当日交易次数", daily.trade_count, ""),
        ("当日盈亏", f"{daily.realized_pnl:+.2f}", "USDT"),
        ("胜 / 负", f"{daily.win_count} / {daily.loss_count}", ""),
        ("风控拒绝", len(risk_rejects), ""),
        ("行情拒绝", len(market_rejects), ""),
        ("AI 调用", state.ai_call_count, ""),
        ("AI 累计成本", f"{state.ai_total_cost:.4f}", "USD"),
        ("下单失败", len(order_failed), ""),
        ("异常次数", len(errors), ""),
    ]
    cards_html = "".join(
        f'<div class="card"><div class="card-label">{_esc(label)}</div>'
        f'<div class="card-value">{_esc(value)}<span class="card-unit">{_esc(unit)}</span></div></div>'
        for label, value, unit in cards
    )

    # ---- 持仓表 ----
    if positions:
        pos_rows = []
        for sym, p in positions.items():
            side_label = "多" if p.side == "long" else "空"
            pos_rows.append(
                f"<tr><td><b>{_esc(sym)}</b></td><td>{side_label}</td>"
                f"<td>{_fmt_num(p.entry_price, 4)}</td>"
                f"<td>{_fmt_num(p.quantity, 5)}</td>"
                f"<td>{_fmt_num(p.ai_stop_price, 4)}</td>"
                f"<td>{_fmt_num(p.ai_tp_price, 4)}</td>"
                f"<td>{_fmt_num(p.confidence, 2)}</td>"
                f"<td>{_esc(p.open_time[:19].replace('T', ' '))}</td>"
                f"<td class='reason'>{_esc(p.reasoning[:80])}</td></tr>"
            )
        positions_html = (
            "<table><thead><tr><th>币种</th><th>方向</th><th>入场价</th><th>数量</th>"
            "<th>止损价</th><th>止盈价</th><th>置信度</th><th>开仓时间</th><th>依据</th>"
            "</tr></thead><tbody>" + "".join(pos_rows) + "</tbody></table>"
        )
    else:
        positions_html = '<div class="empty">当前无持仓</div>'

    # ---- 流水明细 ----
    rows = []
    for r in reversed(records[-300:]):
        event = r.get("event", "")
        label = _EVENT_LABELS.get(event, event)
        color = _EVENT_COLORS.get(event, "#6b7280")
        data = r.get("data") or {}
        detail = r.get("message", "")
        # 信号行额外展示三个维度
        if event == EVENT_AI_SIGNAL:
            detail = (
                f"{detail} | 类型={data.get('news_type', '-')} "
                f"驱动={data.get('driver', '-')} "
                f"TP={data.get('take_profit_pct', '-')}% SL={data.get('stop_loss_pct', '-')}%"
            )
        elif event == EVENT_OPEN:
            detail = (
                f"{detail} | 入场={data.get('entry_price', '-')} "
                f"止损={data.get('stop_price', '-')} 止盈={data.get('take_profit_price', '-')}"
            )
        elif event == EVENT_CLOSE:
            detail = f"{detail} | 出场={data.get('exit_price', '-')} 盈亏={data.get('pnl', '-')}"
        elif event == EVENT_ORDER_FAILED:
            detail = (
                f"{detail} | 操作={data.get('action', '-')} "
                f"错误={data.get('error', '-')}"
            )
        ts = str(r.get("ts", ""))[:19].replace("T", " ")
        rows.append(
            f"<tr><td class='ts'>{_esc(ts)}</td>"
            f"<td><span class='tag' style='background:{color}'>{_esc(label)}</span></td>"
            f"<td>{_esc(r.get('symbol', '-'))}</td>"
            f"<td class='reason'>{_esc(detail)}</td></tr>"
        )
    flow_html = (
        "<table><thead><tr><th>时间</th><th>类型</th><th>币种</th><th>详情</th>"
        "</tr></thead><tbody>" + "".join(rows) + "</tbody></table>"
    )
    if not rows:
        flow_html = '<div class="empty">暂无记录</div>'

    # ---- AI 信号质量分布 ----
    quality_rows = []
    if signals:
        by_type: Dict[str, int] = {}
        by_action: Dict[str, int] = {}
        by_driver: Dict[str, int] = {}
        for r in signals:
            d = r.get("data") or {}
            ntype = d.get("news_type", "unknown")
            by_type[ntype] = by_type.get(ntype, 0) + 1
            act = d.get("action", "unknown")
            by_action[act] = by_action.get(act, 0) + 1
            drv = d.get("driver", "unknown")
            by_driver[drv] = by_driver.get(drv, 0) + 1
        for t, c in sorted(by_type.items(), key=lambda x: -x[1]):
            quality_rows.append(f"<tr><td>消息类型: {_esc(t)}</td><td>{c} 次</td></tr>")
        for a, c in sorted(by_action.items(), key=lambda x: -x[1]):
            quality_rows.append(f"<tr><td>动作: {_esc(a)}</td><td>{c} 次</td></tr>")
        for drv, c in sorted(by_driver.items(), key=lambda x: -x[1]):
            label = {"macro": "宏观驱动", "sector": "板块驱动", "idiosyncratic": "个体驱动"}.get(
                drv, drv
            )
            quality_rows.append(f"<tr><td>驱动类型: {_esc(label)}</td><td>{c} 次</td></tr>")
    quality_html = (
        "<table><thead><tr><th>维度</th><th>次数</th></tr></thead><tbody>"
        + "".join(quality_rows)
        + "</tbody></table>"
        if quality_rows
        else '<div class="empty">暂无信号</div>'
    )

    doc = f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>AI 新闻交易机器人 · 监控报告</title>
<style>
  * {{ box-sizing: border-box; }}
  body {{
    margin: 0; padding: 24px;
    font-family: -apple-system, BlinkMacSystemFont, "PingFang SC", "Microsoft YaHei", sans-serif;
    background: #0f172a; color: #e2e8f0; line-height: 1.5;
  }}
  h1 {{ font-size: 20px; margin: 0 0 4px; }}
  .sub {{ color: #94a3b8; font-size: 13px; margin-bottom: 20px; }}
  .cards {{ display: grid; grid-template-columns: repeat(auto-fill, minmax(155px, 1fr)); gap: 12px; margin-bottom: 24px; }}
  .card {{ background: #1e293b; border: 1px solid #334155; border-radius: 8px; padding: 12px 14px; }}
  .card-label {{ font-size: 12px; color: #94a3b8; margin-bottom: 4px; }}
  .card-value {{ font-size: 20px; font-weight: 600; }}
  .card-unit {{ font-size: 12px; color: #94a3b8; margin-left: 3px; font-weight: 400; }}
  h2 {{ font-size: 15px; margin: 24px 0 10px; color: #cbd5e1; }}
  table {{ width: 100%; border-collapse: collapse; background: #1e293b; border-radius: 8px; overflow: hidden; font-size: 13px; }}
  th, td {{ padding: 8px 10px; text-align: left; border-bottom: 1px solid #334155; }}
  th {{ background: #263449; color: #94a3b8; font-weight: 500; font-size: 12px; }}
  tr:last-child td {{ border-bottom: none; }}
  .tag {{ display: inline-block; padding: 1px 8px; border-radius: 4px; color: #fff; font-size: 11px; }}
  .ts {{ color: #64748b; white-space: nowrap; font-variant-numeric: tabular-nums; }}
  .reason {{ color: #94a3b8; max-width: 520px; }}
  .empty {{ background: #1e293b; border: 1px dashed #334155; border-radius: 8px; padding: 20px; color: #64748b; text-align: center; }}
</style>
</head>
<body>
<h1>AI 新闻驱动交易机器人 · 监控报告</h1>
<div class="sub">生成时间 {_esc(now.strftime('%Y-%m-%d %H:%M:%S'))} UTC · 模式 {_esc('测试网' if config.BINANCE_TESTNET else '实盘')} · 模型 {_esc(config.LLM_PROVIDER)}/{_esc(config.LLM_MODEL)}</div>

<div class="cards">{cards_html}</div>

<h2>当前持仓</h2>
{positions_html}

<h2>AI 信号分布</h2>
{quality_html}

<h2>交易流水（最近 300 条）</h2>
{flow_html}
</body>
</html>"""

    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(doc)
    except Exception as e:
        log(f"HTML 报告生成失败: {e}")
        return ""
    return path


def refresh_report(state, records: List[Dict[str, Any]], output_path: Optional[str] = None):
    """刷新 HTML 报告（失败不影响主流程）。"""
    if not config.REPORT_ENABLED:
        return ""
    try:
        return build_html_report(records, state, output_path)
    except Exception as e:
        log(f"报告刷新异常: {e}")
        return ""
