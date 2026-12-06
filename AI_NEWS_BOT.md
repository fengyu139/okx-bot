# AI 新闻驱动型量化交易机器人

让 AI 实时阅读全球加密货币新闻，判断市场情绪与消息影响，自动决定开多 / 开空 / 观望，
并通过币安 U 本位永续合约 API 执行交易。

与传统技术指标量化的根本区别：**信号来自 AI 对新闻的理解，而不是 K 线、均线、成交量的计算。**

---

## 工作流程

```
监控池（币安 USDT 永续 Top20 真实币种）
        ↓
① 新闻采集：9 个 RSS 源 + CryptoPanic + 币安公告 + 宏观源（美联储/CNBC/WSJ）
        ↓
② 宏观消息 AI 预筛：筛出对币圈有实质影响的条目
        ↓
③ AI 分析：方向 / 置信度 / 驱动类型 / 影响 / 可信 / 时效 / 止盈止损
        ↓
④ 行情验证：价格 / 成交量 / ATR 波动率 / 资金费率 / 持仓量 —— 不通过则拦截
        ↓
⑤ 风控裁决：仓位比例 / 持仓上限 / 冷却期 / 单日熔断 / 置信度门槛（按 driver）
        ↓
⑥ 币安执行：市价开仓 + 交易所端止盈止损
        ↓
⑦ 记录与监控：JSONL 流水 + HTML 报告 + 实时日志
```

---

## 一、前置准备

### 1. 安装依赖

```bash
cd /Users/test/Desktop/work/preject/myGit/okx-bot
python3 -m pip install --user --break-system-packages -r requirements.txt
```

> macOS 系统 Python 受 PEP 668 保护，必须带 `--user --break-system-packages`，
> 或改用虚拟环境（见下方「五、启动」）。

### 2. 申请 DeepSeek API Key（必需）

1. 注册登录 https://platform.deepseek.com
2. 充值（最低通常几元起，新用户有赠送额度）
3. 进入「API Keys」页面创建密钥，复制保存（只显示一次）
4. 填入 `.env` 的 `DEEPSEEK_API_KEY`

模型选 `deepseek-chat`（V3 系列），性价比高，中英文新闻都能读。

### 3. 币安 API Key（必需）

见 https://www.binance.com/my/settings/api-management

必须勾选 **Enable Futures**（合约权限），否则下单会报权限错误。
建议同时勾选 Enable Reading，关闭用不到的现货交易权限。

账户必须是 **单向持仓模式（One-way Mode）**，本机器人按此模式编写。

### 4. CryptoPanic token（可选）

https://cryptopanic.com/developers 申请，免费版有额度限制。

不填也能运行，此时只用 RSS 源。但 CryptoPanic 自带币种标签，
币种归类比 RSS 关键词匹配准确得多，建议填上。

---

## 二、配置

在项目根目录 `.env` 中配置（参考 `.env.example`）。

### 关键配置项

| 变量 | 默认 | 说明 |
|---|---|---|
| `DEEPSEEK_API_KEY` | 空 | **必填**，DeepSeek 密钥 |
| `BINANCE_API_KEY` / `BINANCE_API_SECRET` | 空 | **必填**，币安密钥 |
| `BINANCE_TESTNET` | `0` | 设为 `1` 使用测试网 |
| `AI_LEVERAGE` | `10` | 合约杠杆 |
| `AI_POSITION_RATIO` | `0.7` | 单笔保证金占余额比例 |
| `AI_MAX_CONCURRENT_POSITIONS` | `3` | 最大同时持仓数 |
| `AI_MIN_CONFIDENCE` | `0.6` | 开仓最低 AI 置信度 |
| `AI_MAX_HOLD_HOURS` | `72` | 最大持仓时长（小时） |
| `AI_MIN_TRADE_INTERVAL_MIN` | `30` | 同币种最短开仓间隔（分钟） |
| `AI_COOLDOWN_AFTER_LOSS_MIN` | `60` | 止损后冷却（分钟） |
| `AI_RECHECK_INTERVAL_MIN` | `20` | 持仓中 AI 复查间隔（分钟） |
| `NEWS_MAX_AGE_MIN` | `360` | 新闻新鲜度窗口（分钟） |
| `NEWS_POLL_INTERVAL_SEC` | `180` | 轮询间隔（秒） |
| `UNIVERSE_SIZE` | `20` | 监控池大小（成交额 Top N） |
| `AI_MAX_DAILY_TRADES` | `10` | 单日最大交易次数 |
| `AI_MAX_DAILY_LOSS_PCT` | `5.0` | 单日亏损熔断阈值（%） |
| `MARKET_VALIDATION_ENABLED` | `1` | 行情验证总开关 |
| `MARKET_MIN_VOLUME_RATIO` | `0.5` | 成交量比下限 |
| `MARKET_MIN_ATR_PCT` | `0.0` | ATR 百分比下限（0=不检查） |
| `MARKET_MAX_ATR_PCT` | `8.0` | ATR 百分比上限 |
| `MARKET_MAX_FUNDING_RATE` | `0.001` | 资金费率绝对值上限 |
| `MARKET_MIN_OI_CHANGE_PCT` | 空 | 持仓量变化下限（留空=不检查） |
| `MARKET_MAX_CHANGE_PCT_24H` | `25.0` | 24h 涨跌幅上限（%） |
| `MACRO_NEWS_ENABLED` | `1` | 是否采集宏观/行业级新闻 |
| `AI_MACRO_MIN_CONFIDENCE` | `0.7` | 宏观驱动信号的置信度门槛 |
| `MACRO_TRADE_SYMBOL` | `BTCUSDT` | 宏观信号的开仓标的 |
| `ANNOUNCEMENT_ENABLED` | `1` | 是否采集币安官方公告 |
| `REPORT_ENABLED` | `1` | 是否每轮刷新 HTML 报告 |

其余项（模型名、RSS 源列表、止盈止损区间等）见 `.env.example` 注释。

---

## 三、系统架构与各层职责

### ① 新闻采集系统

| 来源 | 说明 | 归类方式 |
|---|---|---|
| 9 个 RSS 源 | Cointelegraph、CoinDesk、Decrypt、TheBlock、Bitcoin Magazine、CryptoSlate、NewsBTC、BeInCrypto、Crypto Briefing | 符号 + 全名正则匹配（带词边界，`WBTC` 不会误配 `BTC`） |
| CryptoPanic API | 可选，需 token | **自带币种标签，归类最准** |
| 币安官方公告 | 无需 Key | 优先提取标题括号内的交易对代码，如 `(MON)` |
| **宏观源** | 美联储、CNBC、WSJ、市场脉搏 | 不做币种归类，标记 `is_macro`，由 AI 判断对币圈的影响 |

采集频率 `NEWS_POLL_INTERVAL_SEC`（默认 180 秒），新闻新鲜度窗口 `NEWS_MAX_AGE_MIN`（默认 360 分钟）。

**关于 User-Agent**：使用诚实的 RSS 阅读器 UA（`okx-ai-news-bot/1.0`），而不是伪装成浏览器。
实测 CoinDesk 会对「自称浏览器但无真实浏览器指纹」的直连请求限流（HTTP 429），改用阅读器 UA 后所有源均可正常抓取。

**关于限流重试**：部分站点（如 CryptoSlate）有独立的反爬策略，与 UA 无关。
遇到 429 时会按 `NEWS_FETCH_RETRY_DELAY_SEC` 递增退避重试 `NEWS_FETCH_RETRIES` 次，
重试仍失败才跳过该源（不影响其他源）。

#### 宏观消息的两阶段处理

宏观新闻（如「印度央行超预期加息 50 基点」「Nvidia CEO 参议院听证会」）通常不含币种代码，
会被原有的「必须有 symbols」规则丢弃。现在它们单独走一条链路：

```mermaid
flowchart LR
    macroFeed[宏观源 RSS] --> collect[收集为 is_macro 新闻]
    collect --> fresh{是否有未处理的新条目?}
    fresh -->|否| skip[跳过，不消耗 AI]
    fresh -->|是| prescreen[AI 预筛<br/>一次调用批量处理]
    prescreen --> relevant[筛出对币圈有实质影响的条目<br/>并标注 bullish/bearish]
    relevant --> merge[并入 BTCUSDT 的新闻集合]
    merge --> analyze[与个股新闻合并做一次完整分析]
    analyze --> driver{AI 判断 driver}
    driver -->|macro| highGate[门槛 0.7]
    driver -->|其他| normalGate[门槛 0.6]
```

预筛用独立的轻量 prompt（`PRESCREEN_SYSTEM_PROMPT`），`max_tokens` 限制为 1200，成本很低。
实测 9 条宏观新闻筛出 2 条相关，单次成本约 $0.0004。

**注意**：被预筛筛掉的新闻也会标记为已处理，不会反复消耗 AI。

### ② AI 新闻分析系统

输出结构化 JSON，除方向与置信度外，还包含三个独立维度：

| 字段 | 含义 |
|---|---|
| `impact` | **影响程度**：这条消息对价格的冲击有多大 |
| `credibility` | **可信度**：来源可靠程度（官方 > 权威媒体 > 匿名爆料 > 社媒） |
| `timeliness` | **时效性**：消息新鲜程度 |
| `news_type` | 消息性质：`official` / `rumor` / `opinion` / `analysis` / `noise` |
| `driver` | **驱动类型**：`macro`（整个币圈）/ `sector`（板块）/ `idiosyncratic`（个体） |

这三个维度会组合成**质量分** `quality_score = confidence × 影响 × 可信 × 时效`，
写入流水与报告，便于事后统计「哪类消息质量高」。

#### 驱动类型与双门槛

`driver` 决定了信号所需的置信度门槛：

| driver | 含义 | 门槛 |
|---|---|---|
| `macro` | 央行政策、监管、宏观经济数据、传统金融冲击、行业巨头高管变动 | `AI_MACRO_MIN_CONFIDENCE`（默认 **0.7**） |
| `sector` | 某条公链生态、某类资产叙事（AI/RWA/DePIN）、某协议被攻击 | `AI_MIN_CONFIDENCE`（默认 0.6） |
| `idiosyncratic` | 只影响特定币种（上币下币、融资、解锁、团队动向） | `AI_MIN_CONFIDENCE`（默认 0.6） |

宏观门槛更高的原因：宏观消息噪音大，且传导到币价常有时滞，
对「降息」这类消息过度敏感容易追高。

实例（真实运行日志）：

```
AI 分析 [BTCUSDT]: action=SHORT confidence=0.68 驱动=macro 影响=high 门槛=0.70
    依据: Metaplanet撤回10万BTC目标并拟售15%持仓（约6600枚），ETF净流出7.156亿美元，
          叠加印度央行超预期加息50基点，多重利空共振，BTC已跌破51000。
```

AI 正确识别出「印度央行加息」这条宏观消息是驱动因素，标记 `driver=macro`，
并因 `0.68 < 0.70` 被门槛拦下。

### ③ 市场行情验证（硬性拦截）

**核心思想：新闻面只是候选，盘面是裁判。**

开仓前用真实盘面数据做一次硬性检查，任一不满足即拒绝开仓：

| 检查项 | 默认阈值 | 拒绝原因 |
|---|---|---|
| 成交量比 | ≥ 0.5 | 缩量，流动性不足，滑点与假突破风险高 |
| ATR 百分比 | ≤ 8% | 波动过大，单次风险超出预算 |
| 资金费率 | ≤ 0.1% | 多空情绪极端拥挤 |
| 资金费率 vs 方向 | 方向冲突时拒绝 | 做多遇高正费率 / 做空遇高负费率 |
| 持仓量变化 | ≥ 0%（近 1h） | 大幅减仓说明流动性撤离 |
| 24h 涨跌幅 | ≤ 25% | 不追极端拉升/砸盘的标的 |

行情数据取自 `fapi/v1/ticker/24hr`（价格/涨跌/成交额）、`fapi/v1/klines`（ATR/量比）、
`fapi/v1/premiumIndex`（资金费率）、`fapi/v1/openInterest` + `openInterestHist`（持仓量）。

> **成交量比的口径**：分子取**最近一根已收盘**的 15m K 线（`klines[-2]`），分母取前 20 根已收盘 K 线均量。
> 不能用 `klines[-1]` —— 那是当前正在走、尚未收盘的那根，其成交量只是「从该 K 线开始到此刻」的累计量。
> 分子用残缺量、分母用完整量，比值会严重偏小：15m K 线刚开盘时量比几乎必然低于阈值，
> 导致随机误杀正常信号（机器人每 3 分钟轮询一次，每根 15m K 线会被检查约 8 次）。

> 所有检查项都可单独关闭（设为 0 或留空），也可用 `MARKET_VALIDATION_ENABLED=0` 整体关闭。

### ④ 交易决策与风控

AI 只输出「方向 + 置信度 + 止盈止损 + 持仓时长」，**仓位大小由风控层裁决**。

开仓前逐项检查，任一不通过即拒绝并记录原因：

1. AI 信号可交易（方向合法且置信度 ≥ `AI_MIN_CONFIDENCE`）
2. 当日交易次数未超 `AI_MAX_DAILY_TRADES`
3. 当日亏损未触发 `AI_MAX_DAILY_LOSS_PCT` 熔断
4. 同时持仓数未超 `AI_MAX_CONCURRENT_POSITIONS`
5. 该币种当前无持仓
6. 距上次开仓超过 `AI_MIN_TRADE_INTERVAL_MIN`
7. 该币种不在止损冷却期（`AI_COOLDOWN_AFTER_LOSS_MIN`）
8. 账户余额充足

**止盈止损优先挂在交易所端**（`STOP_MARKET` / `TAKE_PROFIT_MARKET`），
即使进程崩溃仓位仍有保护。每轮会检查保护单是否还活着，失效则自动重挂。
挂单失败时降级为本地监控价位。

### ⑤ 币安合约自动执行

| 操作 | 接口 |
|---|---|
| 市价开仓/平仓 | `futures_create_order`（平仓带 `reduceOnly=true`） |
| 止盈止损 | `futures_create_algo_order`（`STOP_MARKET` / `TAKE_PROFIT_MARKET`） |
| 杠杆/保证金 | `futures_change_leverage` + `futures_change_margin_type`（全仓，幂等） |
| 条件单管理 | `futures_get_open_algo_orders` / `futures_cancel_algo_order` |

### ⑥ 交易记录与监控

| 通道 | 路径 | 内容 |
|---|---|---|
| 实时日志 | `logs/ai-news-bot.log` | 全流程文字日志，每 7 天自动清理 |
| 结构化流水 | `logs/ai-news-trades.jsonl` | 新闻、AI 判断、风控拒绝、行情拒绝、订单、盈亏、异常 |
| **HTML 报告** | `logs/ai-news-report.html` | 监控面板：概览卡片 + 持仓表 + AI 信号分布 + 流水明细 |

流水事件类型：`news` / `ai_signal` / `risk_reject` / `market_reject` / `open` / `close` / `error` / `info`

查看报告：

```bash
open logs/ai-news-report.html
```

---

## 三、启动

### 直接运行

```bash
cd /Users/test/Desktop/work/preject/myGit/okx-bot
python3 -m ai_news_bot.main
```

也可以从 `ai_news_bot/` 目录直接运行脚本（会自动处理包路径）：

```bash
python3 ai_news_bot/main.py
```

> 注意：脚本用 `python3` 而不是 `python`。macOS 系统 Python 不提供 `python` 命令。

### 虚拟环境方式（推荐）

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python -m ai_news_bot.main
```

### PM2 托管

```bash
pm2 start ecosystem.ai_news.config.js
pm2 logs ai-news-bot
pm2 stop ai-news-bot
```

---

## 四、文件与日志

| 路径 | 用途 |
|---|---|
| `logs/ai-news-bot.log` | 业务日志（每 7 天自动清理） |
| `logs/ai-news-trades.jsonl` | 结构化交易流水（每行一条 JSON） |
| `logs/ai-news-report.html` | HTML 监控报告（每轮刷新） |
| `logs/ai-news-out.log` / `ai-news-error.log` | PM2 输出与错误 |
| `states/ai_news_state.json` | 持仓、已处理新闻、每日统计、AI 成本 |

状态文件在每轮结束时原子化写入，进程重启后可恢复，不会重复开仓或重复分析同一条新闻。

---

## 五、成本估算

每次 AI 调用约消耗 1500~2500 token（12 条新闻的完整 prompt + JSON 输出）。

按 `deepseek-chat` 定价（输入约 $0.27 / 百万 token，输出约 $1.10 / 百万 token）：

| 场景 | 调用频率 | 日成本估算 |
|---|---|---|
| 冷清市场（无新闻） | 几乎不调用 | < $0.01 |
| 活跃市场 | 每天 10~30 次 | $0.05 ~ $0.15 |
| 高频 + 持仓复查 | 每天 50+ 次 | $0.20 ~ $0.50 |

实际用量记录在日志的 `AI 调用累计` 统计里，也存在状态文件中。

想降低成本：调大 `NEWS_POLL_INTERVAL_SEC`、调大 `AI_RECHECK_INTERVAL_MIN`、
调小 `DEEPSEEK_MAX_TOKENS`。

---

## 六、风控设计

AI 只负责输出「方向 + 置信度 + 止盈止损 + 持仓时长」，
**是否交易、交易多大完全由硬性规则裁决**。开仓前逐项检查，任一不通过即拒绝并记录原因：

1. AI 信号可交易（方向合法且置信度 ≥ 阈值）
2. 当日交易次数未超上限
3. 当日亏损未触发熔断
4. 同时持仓数未超上限
5. 该币种当前无持仓
6. 距上次开仓超过最短间隔
7. 该币种不在止损冷却期
8. 账户余额充足

**止盈止损优先挂在交易所端**（`STOP_MARKET` / `TAKE_PROFIT_MARKET`），
即使进程崩溃仓位仍有保护。每轮会检查保护单是否还活着，失效则自动重挂。
挂单失败时降级为本地监控价位。

---

## 七、重要注意事项

### 币安代币化股票

币安现在把代币化股票（`SOXLUSDT`、`NVDAUSDT`）、大宗商品（`XAUUSDT`）、
指数（`DEFIUSDT`）也放在 USDT 永续合约接口里。

本机器人已强制按 `underlyingType == "COIN"` 过滤，只交易真实加密货币。
**若你自行修改这个过滤条件，可能会拿股票当加密货币做新闻交易。**

### AI 的固有局限

- **存在幻觉**：模型可能编造新闻里没有的细节，或过度解读
- **对传闻敏感**：未经证实的消息可能被当成强信号，这是最大的风险来源
- **看不到盘面**：本机器人不分析 K 线，纯新闻驱动在无消息时会完全空仓
- **胜率不可类比**：与技术指标策略不同，新闻策略的胜率与收益不可直接比较

**务必先用小资金 + 测试网验证，确认真实表现后再放大仓位。**

### 新闻源覆盖度

9 个 RSS 源覆盖主流英文媒体。若关注中文或小众币种新闻，
可在 `NEWS_RSS_FEEDS` 中追加自己的源。

当前实现的币种归类靠「符号 + 全名」匹配（带词边界，`WBTC` 不会误配 `BTC`），
主流通用币已覆盖；冷门币种建议依赖 CryptoPanic 的标签。

---

## 八、模块结构

```
ai_news_bot/
  __init__.py
  config.py         配置加载（.env + 默认值）
  logging_setup.py  日志（控制台 + 文件 + 周期清理）
  news_source.py    新闻抓取（RSS + CryptoPanic）、去重、归类
  announcement.py   币安官方公告采集
  llm_client.py     DeepSeek 调用、JSON 解析、重试、成本统计
  analyzer.py       prompt 构造、信号解析与严格校验
  universe.py       币安监控池（Top N 真实币种）
  market_data.py    行情验证（ATR / 量比 / 资金费率 / 持仓量）+ 硬性拦截
  trader.py         下单 / 平仓 / 止盈止损执行
  risk.py           风控护栏
  state.py          状态持久化
  trade_log.py      交易流水（JSONL）+ HTML 监控报告
  main.py           主循环
```

### AI 输出格式

```json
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
```

解析采用**保守降级**策略：JSON 解析失败、或 `action` 不合法，一律降级为 `HOLD`；
数值越界则钳制到允许区间。宁可漏单，不可乱单。

### 交易流水格式（JSONL）

```json
{"ts":"2026-12-04T10:00:00+00:00","event":"open","symbol":"BTCUSDT","message":"开仓 long","data":{"entry_price":52000,"stop_price":49920,"take_profit_price":56160,"pnl":null}}
```

事件类型：`news` / `ai_signal` / `risk_reject` / `market_reject` / `open` / `close` / `error` / `info`

---

## 九、常见问题

**Q: 日志显示「无命中监控池的新鲜新闻」**
A: 正常。可能当前确实没有相关的新鲜新闻，或新闻涉及的币种不在 Top20 监控池内。
调大 `NEWS_MAX_AGE_MIN` 或 `UNIVERSE_SIZE` 可缓解。

**Q: 一直不开仓**
A: 依次检查：`DEEPSEEK_API_KEY` 是否正确、AI 置信度是否达到 `AI_MIN_CONFIDENCE`、
风控日志里的拒绝原因。日志会明确写出每次拒绝的理由。

**Q: AI 调用报错 401**
A: `DEEPSEEK_API_KEY` 填错或账户无余额。

**Q: 下单报错权限相关**
A: 币安 API Key 没勾选 Enable Futures，或账户是双向持仓模式（Hedge Mode）。

**Q: 止盈止损没挂上**
A: 看日志的「挂止损单失败」提示。挂单失败会自动降级为本地监控，
但进程崩溃时本地监控也会失效，需要留意日志。

**Q: 日志显示「行情验证未通过」**
A: 说明盘面条件不满足，这是**故意的拦截**。具体原因在 `failed` 字段里，
例如 `change_pct` 表示 24h 涨跌超限、`volume_ratio` 表示缩量。
如果觉得太严，可以调低 `.env` 里对应的阈值。

**Q: 币安公告没采到**
A: 公告本身较少（每天几条），且只有涉及具体币种代码的才会纳入分析。
可以调大 `ANNOUNCEMENT_MAX_AGE_MIN` 回溯更多历史。

**Q: 怎么查看监控报告**
A: `open logs/ai-news-report.html`，每轮结束后自动刷新。
