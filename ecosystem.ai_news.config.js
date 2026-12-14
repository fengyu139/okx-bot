module.exports = {
  apps: [
    {
      name: 'ai-news-bot',
      script: 'ai_news_bot/main.py',
      interpreter: 'python3',
      cwd: __dirname,
      env: {
        // ===== 行情验证（硬性拦截） =====
        MARKET_VALIDATION_ENABLED: '1',
        MARKET_MIN_VOLUME_RATIO: '0.5',
        MARKET_MIN_ATR_PCT: '0.0',
        MARKET_MAX_ATR_PCT: '8.0',
        MARKET_MAX_FUNDING_RATE: '0.001',
        MARKET_MAX_CHANGE_PCT_24H: '25.0',

        // ===== 币安公告 =====
        ANNOUNCEMENT_ENABLED: '1',
        ANNOUNCEMENT_CATALOG_ID: '48',
        ANNOUNCEMENT_PAGE_SIZE: '20',
        ANNOUNCEMENT_MAX_AGE_MIN: '4320',

        // ===== 交易记录与报告 =====
        REPORT_ENABLED: '1',
        // ===== LLM（密钥只放 .env） =====
        LLM_PROVIDER: 'deepseek',
        OPENAI_MODEL: 'gpt-4o-mini',
        OPENAI_BASE_URL: 'https://api.openai.com/v1',
        DEEPSEEK_MODEL: 'deepseek-chat',
        DEEPSEEK_BASE_URL: 'https://api.deepseek.com',
        DEEPSEEK_TEMPERATURE: '0.2',
        DEEPSEEK_MAX_TOKENS: '1500',
        DEEPSEEK_MAX_RETRIES: '3',

        // ===== 新闻源 =====
        NEWS_MAX_AGE_MIN: '360',
        NEWS_MAX_ITEMS: '40',
        NEWS_POLL_INTERVAL_SEC: '180',
        NEWS_SUMMARY_MAX_CHARS: '600',
        NEWS_FETCH_RETRIES: '3',
        NEWS_FETCH_RETRY_DELAY_SEC: '5',

        // ===== 宏观新闻 =====
        MACRO_NEWS_ENABLED: '1',
        MACRO_PRESCREEN_MAX_ITEMS: '15',
        AI_MACRO_MIN_CONFIDENCE: '0.7',
        MACRO_TRADE_SYMBOL: 'BTCUSDT',

        // ===== 监控池 =====
        UNIVERSE_SIZE: '20',
        UNIVERSE_REFRESH_HOURS: '6',

        // ===== 交易参数 =====
        AI_LEVERAGE: '10',
        // 可用余额按剩余名额均分，三仓时依次使用 1/3、1/2、全部
        AI_MAX_CONCURRENT_POSITIONS: '3',
        AI_MIN_CONFIDENCE: '0.6',
        AI_MAX_HOLD_HOURS: '72',
        AI_MIN_TRADE_INTERVAL_MIN: '30',
        AI_COOLDOWN_AFTER_LOSS_MIN: '60',
        AI_RECHECK_INTERVAL_MIN: '20',

        // ===== 风控上限 =====
        AI_TP_PCT_MIN: '2.0',
        AI_TP_PCT_MAX: '20.0',
        AI_SL_PCT_MIN: '1.0',
        AI_SL_PCT_MAX: '10.0',
        AI_HOLD_HOURS_MIN: '1',
        AI_HOLD_HOURS_MAX: '168',
        AI_MAX_DAILY_TRADES: '10',
        AI_MAX_DAILY_LOSS_PCT: '5.0',

        // 注意：DEEPSEEK_API_KEY / BINANCE_API_KEY / BINANCE_API_SECRET
        // 请放在项目根目录的 .env 中，不要写在这里
      },
      error_file: './logs/ai-news-error.log',
      out_file: './logs/ai-news-out.log',
      log_date_format: 'YYYY-MM-DD HH:mm:ss',
      max_memory_restart: '300M'
    }
  ]
};
