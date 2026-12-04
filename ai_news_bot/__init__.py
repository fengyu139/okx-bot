# -*- coding: utf-8 -*-
"""
AI 新闻驱动型量化交易机器人。

与常规技术指标量化不同：本机器人让 AI 实时阅读全球加密货币新闻，
判断市场情绪与消息影响，自动决定开多 / 开空 / 观望，
并通过币安 U 本位永续合约 API 执行交易。

模块划分：
- config.py        配置加载（.env + 默认值）
- logging_setup.py 日志（控制台 + 文件 + 周期清理）
- news_source.py   新闻抓取（RSS + CryptoPanic）、去重、归类
- llm_client.py    DeepSeek 调用封装
- analyzer.py      prompt 构造与信号解析校验
- universe.py      币安 USDT 永续监控池
- trader.py        下单 / 平仓 / 止盈止损执行
- risk.py          风控护栏
- state.py         状态持久化
- main.py          主循环
"""

__version__ = "1.0.0"
