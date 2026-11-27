# Configuration

Everything is configured through environment variables (loaded from `.env` by `python-dotenv`; copy
`.env.example`) plus the constants at the top of `trading_config.py`. Run `python -m squawkbox doctor`
to validate the result.

Precedence: real environment variables win over `.env`. Values in `trading_config.py` that are not
read from the environment are edited in the file.

## Environment variables

### Server and API

| Variable | Default | Meaning |
|---|---|---|
| `SQUAWK_HOST` | `127.0.0.1` | Bind address (`0.0.0.0` in Docker). |
| `SQUAWK_PORT` | `8000` | Bind port. |
| `SQUAWK_API_KEY` | empty | When set, mutating endpoints (`/api/trading/toggle`, `/close-all`, `/close/{id}`) require header `X-API-Key`. When empty they only accept requests from localhost that also send `X-Requested-With: squawkbox` and, if present, an allowlisted/localhost `Origin`/`Referer`; the `/ws` handshake rejects other origins. Set it before exposing the server. Setting it also makes every dashboard read route (`GET /api/*` except `/api/health` and `/api/v1`) and `/ws` require the key (header `X-API-Key`; `/ws` accepts it as a header or as a first message `{"type":"auth","key":"..."}`). The dashboard uses the key stored in `localStorage` (`squawk_api_key`). |
| `SQUAWK_REQUIRE_AUTH_READS` | empty | `1` makes the dashboard read routes and `/ws` require authentication even without `SQUAWK_API_KEY` (then only localhost passes). Default behaviour on localhost is unchanged. |
| `SQUAWK_CORS_ORIGINS` | `http://localhost:8000,http://127.0.0.1:8000` | Comma-separated allowed browser origins. |
| `SQUAWK_DB_PATH` | `trading.db` next to `trading_config.py` | SQLite file. Docker sets `/data/trading.db`. |

### LLM

| Variable | Default | Meaning |
|---|---|---|
| `LLM_PROVIDER` | `ollama` | `ollama` or `openai_compatible`. |
| `OLLAMA_URL` | `http://localhost:11434` | Ollama base URL (provider `ollama`). |
| `OLLAMA_MODEL` | `deepseek-r1:14b` | Model tag; `ollama pull <model>` first. |
| `LLM_BASE_URL` | empty | OpenAI-style base URL including the version path, e.g. `https://api.openai.com/v1`, `http://localhost:1234/v1`. Required for `openai_compatible`. |
| `LLM_API_KEY` | empty | Sent as `Authorization: Bearer`. Optional for local servers. |
| `LLM_MODEL` | empty | Model id for `openai_compatible`. Required. |
| `LLM_MAX_TOKENS` | `1024` | `max_tokens` for `openai_compatible` requests. |
| `LLM_FALLBACK` | `1` | `0` disables the rules-based fallback: no signals while the LLM is down. |
| `RULES_FALLBACK_MAX_CONFIDENCE` | `0.70` | Confidence cap for `rules_fallback` signals. Below `MIN_CONFIDENCE` (0.75) they are informational only. |

### Execution

| Variable | Default | Meaning |
|---|---|---|
| `EXECUTOR` | `paper` | `paper` (simulated) or `binance` (ccxt, USD-M futures). Without API keys `binance` falls back to paper. |
| `BINANCE_API_KEY` | empty | Binance futures API key (testnet key unless live is confirmed). |
| `BINANCE_SECRET` | empty | Matching secret. |
| `BINANCE_LIVE_CONFIRM` | empty | Must equal `I_UNDERSTAND_THE_RISK` **and** `EXECUTOR=binance` for real-money trading. Anything else keeps the testnet. |
| `MAX_DAILY_LOSS_USD` | `500` | Daily loss circuit breaker in dollars. `0` disables this leg. |
| `MAX_DAILY_LOSS_PCT` | `5` | Daily loss circuit breaker as a percent of the day's starting equity. `0` disables this leg. The effective limit is the **tighter** of the two. |

### Alerts

| Variable | Default | Meaning |
|---|---|---|
| `DISCORD_WEBHOOK_URL` | empty | Discord channel webhook. |
| `SLACK_WEBHOOK_URL` | empty | Slack incoming webhook. |
| `TELEGRAM_BOT_TOKEN` | empty | Bot token from @BotFather (HTTP Bot API; unrelated to the Telethon user session). |
| `TELEGRAM_CHAT_ID` | empty | Target chat/channel id. Both bot variables are required. |
| `NOTIFY_MIN_CONFIDENCE` | `0.75` | Signals below this are not alerted (trade-open alerts use the signal's confidence). |
| `NOTIFY_MIN_PRIORITY` | `2` | Minimum filter priority (0-3) for signal alerts. |
| `NOTIFY_TRADES` | `1` | `0` disables trade open/close alerts. |
| `NOTIFY_FAST_HEADLINES` | `1` | `0` disables the immediate alert for fast-lane headlines (sources at or above `SQUAWK_FAST_LANE_MIN_RELIABILITY` whose filter priority reaches `NOTIFY_MIN_PRIORITY`). It is sent before the LLM runs. |
| `NOTIFY_CARDS` | `1` | `0` disables alerts for signal cards and card invalidations (cards still need confidence at or above `NOTIFY_MIN_CONFIDENCE`). |
| `NOTIFY_RELEASES` | `1` | `0` disables alerts for actionable DATA_RELEASE signals (surprise outside the in-line band, known polarity). |
| `NOTIFY_RATE_PER_MIN` | `20` | Per-channel token bucket; excess alerts are skipped and counted. |
| `NOTIFY_MAX_RETRIES` | `3` | Retries after the first attempt (network errors, HTTP 5xx and 429). |
| `NOTIFY_BACKOFF_SEC` | `1.0` | Base delay, doubled each retry. |
| `NOTIFY_QUEUE_SIZE` | `100` | Pending alerts; the oldest is dropped when full. |

### Ingestion

| Variable | Default | Meaning |
|---|---|---|
| `SQUAWK_DISABLED_SOURCES` | empty | Comma-separated source ids to switch off (see `GET /api/sources`). |
| `SQUAWK_CONTACT` | `squawkbox@example.com` | Contact string in the User-Agent for hosts that require one (SEC EDGAR). Set your own. |
| `SQUAWK_DEDUP_THRESHOLD` | `0.62` | Similarity (0-1) above which two headlines are the same story. |
| `SQUAWK_DEDUP_WINDOW_SEC` | `600` | Rolling window for cross-source dedup. |
| `SQUAWK_MAX_ITEM_AGE_MIN` | `180` | Feed items older than this are ignored. |
| `SQUAWK_LATENCY_MAX_LAG_SEC` | `3600` | A source's published time older than this (relative to when we first saw the item) is treated as backlog, not detection latency, and gives no `detect_lag_ms`. |
| `SQUAWK_LATENCY_RETENTION_HOURS` | `168` | How long latency rows are kept in SQLite (pruned at startup). |
| `SQUAWK_CALENDAR` | `1` | `0` disables the economic calendar and release-time burst polling. |
| `SQUAWK_CALENDAR_URL` | `https://nfs.faireconomy.media/ff_calendar_thisweek.json` | Calendar JSON (list of objects with `title`, `country` currency code, `date` ISO-8601, `impact`, `forecast`, `previous`). |
| `SQUAWK_CALENDAR_REFRESH_SEC` | `900` | Minimum seconds between calendar requests (floor 300). Failures back off exponentially and `Retry-After` is honoured. |
| `SQUAWK_CALENDAR_CURRENCIES` | `USD,EUR,GBP,JPY,CAD,AUD,NZD,CHF` | Currencies shown by `/api/calendar` and eligible for burst polling. |
| `SQUAWK_CALENDAR_MIN_IMPACT` | `High` | Default minimum impact (`High`, `Medium`, `Low`) for `/api/calendar`. Burst polling is always high-impact only. |
| `SQUAWK_BURST_LEAD_SEC` | `60` | Burst polling starts this many seconds before a scheduled high-impact release. |
| `SQUAWK_BURST_TIMEOUT_SEC` | `120` | ...and stops this many seconds after the scheduled time if the release was not seen. |
| `SQUAWK_BURST_INTERVAL_SEC` | `2` | Poll interval (floor 1) for the sources of an event while its burst window is open. 429 throttling and `Retry-After` still apply. |
| `SQUAWK_FAST_LANE_MIN_RELIABILITY` | `0.95` | A headline whose source reliability is at or above this is a "fast lane" headline: flagged in the UI and alerted immediately, before the LLM. Everything is broadcast to the dashboard immediately regardless. |
| `SQUAWK_FAST_TIER` | `1` | `0` switches the fast polling tier off: every source then polls at its normal `poll_interval` with a single poller. |
| `SQUAWK_FAST_MIN_INTERVAL_SEC` | `3` | Floor (seconds, minimum 1) for any fast-tier poller, whatever the registry says. |
| `TG_API_ID`, `TG_API_HASH` | empty | Telegram user-session ingester (optional; needs both, from my.telegram.org). |
| `TG_SESSION` | `terminal_session` | Telethon session file name. |

### Signal cards

| Variable | Default | Meaning |
|---|---|---|
| `SQUAWK_CARDS` | `1` | `0` switches signal cards off (no cards, no conflict or invalidation tracking). |
| `SQUAWK_CARD_MIN_CONFIDENCE` | `0.60` | LLM cards below this confidence are dropped. Release and rules cards carry their own heuristic confidence. |
| `SQUAWK_CARD_RULES_MIN_RELIABILITY` | `0.60` | A playbook (rules) card needs a source at least this reliable, or two confirming sources: the playbook is crude, so weak unconfirmed sources are ignored. |
| `SQUAWK_CARD_INVALIDATION_WINDOW_MIN` | `30` | A retraction, denial or contradicting headline inside this window after the card marks it `invalidated`. Later ones are ordinary news. |
| `SQUAWK_CARD_CONFLICT_WINDOW_MIN` | `60` | Cards created within this many minutes of each other that take opposite directions on the same asset are listed in each other's `conflicts`. |

| `SQUAWK_TRACK_RECORD` | `1` | `0` switches the track record off (no price recording; `/api/track-record` stays empty). |
| `SQUAWK_TRACK_STALE_SEC` | `180` | A reference or horizon price is accepted only if the last completed 1-minute bar ended within this many seconds of the target (floor 60). Otherwise the sample is dropped (market closed, feed gap), never filled. |

The impact playbook that drives the rules path lives in `squawkbox/data/macro_playbook.toml` (see ARCHITECTURE.md).

### Daily briefing

| Variable | Default | Meaning |
|---|---|---|
| `SQUAWK_BRIEFING` | `0` | `1` sends the briefing through the alert channels (Discord, Slack, Telegram bot) on the schedule below. `python -m squawkbox briefing` and `GET /api/briefing` work regardless. |
| `SQUAWK_BRIEFING_TIME` | `07:30` | Local time (`HH:MM`) in `SQUAWK_BRIEFING_TZ`. |
| `SQUAWK_BRIEFING_TZ` | `America/New_York` | IANA time zone of the schedule and of "yesterday" (the previous weekday) in the track-record section. Needs the `tzdata` package on Windows (a dependency). |
| `SQUAWK_BRIEFING_DAYS` | `mon,tue,wed,thu,fri` | Days it is sent: names or ranges such as `mon-fri` or `sun,mon-thu`. |
| `SQUAWK_BRIEFING_LOOKBACK_HOURS` | `16` | How far back the top-cards section looks (1-72). |
| `SQUAWK_BRIEFING_TOP` | `10` | How many cards the top-cards section shows (1-50). |

### Watchlists and filings

| Variable | Default | Meaning |
|---|---|---|
| `SQUAWK_WATCHLIST_FILE` | `watchlist.json` next to the database | JSON watchlist (`tickers`, `companies`, `themes`); read at startup and rewritten by `PUT /api/watchlist`. |
| `SQUAWK_FILINGS` | `1` | `0` stops classifying SEC 8-K items and resolving tickers (8-Ks then appear as plain `SEC_FILING` headlines). |
| `SQUAWK_FILINGS_MIN_SEVERITY` | `3` | An 8-K for a ticker that is not on a watchlist needs this item severity (1-3) to make a card; watchlisted tickers always do. |
| `SQUAWK_TICKER_CACHE_HOURS` | `24` | Age after which the cached SEC `company_tickers.json` is downloaded again. |

### Subscriber API

| Variable | Default | Meaning |
|---|---|---|
| `SQUAWK_SUBSCRIBER_API` | `1` | `0` does not mount `/api/v1` at all. |
| `SQUAWK_SSE_KEEPALIVE_SEC` | `15` | Interval of `: ping` comments on `/api/v1/stream`. |
| `SQUAWK_SSE_REPLAY_MAX` | `1000` | Most events replayed from `Last-Event-ID`; a longer backlog sends a `gap` event and skips the oldest. |
| `SQUAWK_WEBHOOK_MAX_ATTEMPTS` | `5` | Delivery attempts per webhook event (exponential backoff, `Retry-After` honoured). |
| `SQUAWK_WEBHOOK_TIMEOUT_SEC` | `10` | HTTP timeout of one webhook POST. |
| `SQUAWK_WEBHOOK_ALLOW_INSECURE` | `0` | `1` allows `http://` and private or loopback webhook targets. Development only; otherwise https to a public address is enforced when configuring and again when delivering. |

Keys, plans and webhooks are managed with `squawkbox keys ...` and documented in [SUBSCRIBER_API.md](SUBSCRIBER_API.md).

## `trading_config.py` constants

Edit the file to change these.

### Signal thresholds

| Constant | Default | Meaning |
|---|---|---|
| `TRADING_ENABLED` | `True` | Master switch at boot (also toggled from the dashboard). |
| `MIN_CONFIDENCE` | `0.75` | Signals below this are rejected. |
| `HIGH_CONFIDENCE` | `0.85` | Confidence at or above gets the `medium` position tier. |
| `ULTRA_CONFIDENCE` | `0.93` | Confidence at or above gets the `large` position tier. |
| `MIN_PRIORITY_FOR_TRADING` | `2` | Headlines below this filter priority are not sent to the LLM. |

### Risk

| Constant | Default | Meaning |
|---|---|---|
| `MAX_OPEN_POSITIONS` | `3` | Simultaneous open trades. |
| `MAX_DAILY_TRADES` | `15` | Trades opened per UTC day. |
| `POSITION_SIZE_TIERS` | small 0.30, medium 0.60, large 1.00 | Fraction of the instrument's `max_position_usd`. |
| `DEFAULT_STOP_LOSS_PCT` | `0.5` | Used when an instrument has no `stop_loss_pct` (also for adopted exchange positions). |
| `DEFAULT_TAKE_PROFIT_RATIO` | `2.0` | Target distance = stop distance x ratio. |
| `ENABLE_TRAILING_STOP` | `True` | Ratchet the stop behind the best price. |
| `TRAILING_STOP_ACTIVATION_PCT` | `0.3` | Profit needed before trailing starts. |
| `TRAILING_STOP_DISTANCE_PCT` | `0.2` | Distance of the trailing stop from the best price. |
| `MAX_TRADE_DURATION_SEC` | `3600` | Positions are closed after this long. |
| `COOLDOWN_PER_INSTRUMENT_SEC` | `120` | Minimum gap between trades on one instrument. |
| `COOLDOWN_AFTER_LOSS_SEC` | `180` | Global pause after a losing close. |
| `CONFLICTING_SIGNAL_WINDOW_SEC` | `20` | Opposite signals on one instrument within this window cancel each other. |
| `LLM_REPROBE_SEC` | `15` | Minimum interval between LLM health probes while it is down. |

Not configurable: the per-instrument signal throttle (300 s, `SignalManager._signal_throttle_sec`).
`TRADE_DURATION_CHECK_SEC`, `LOG_TRADES_TO_FILE` and `TRADE_LOG_PATH` exist in the file but are not
currently read by any code.

### LLM runtime

| Constant | Default | Meaning |
|---|---|---|
| `OLLAMA_TIMEOUT` | `60` | Seconds per LLM request (applies to every provider). |
| `OLLAMA_MAX_CONCURRENT` | `2` | Parallel LLM calls. |

### Instruments

`PAPER_STARTING_EQUITY` (`10000.0`) is the paper account's starting balance. `INSTRUMENT_CONFIG` maps
an instrument to its sizing and stop:

| Instrument | Symbol | `max_position_usd` | `stop_loss_pct` |
|---|---|---|---|
| BTC | BTCUSDT | 2000 | 2.0 |
| ETH | ETHUSDT | 1500 | 2.5 |
| NQ | NQ | 3000 | 1.0 |
| ES | ES | 3000 | 0.8 |
| GOLD | XAUUSD | 1500 | 1.5 |
| OIL | CL | 1000 | 2.0 |
| SPY | SPY | 2000 | 1.0 |
| DXY | DX | 1000 | 0.5 |

Magnitude adjusts stop and target: `LARGE` x1.5, `SMALL` x0.7. An entry may add `"ccxt_symbol"` to opt an
instrument into `BinanceExecutor`; by default only BTC (`BTC/USDT:USDT`) and ETH (`ETH/USDT:USDT`) trade there.

## Where state lives

| What | Where |
|---|---|
| Signals, trades, equity snapshots | SQLite at `SQUAWK_DB_PATH` |
| Daily P&L and trade count (circuit breaker) | `risk_state` table, one row per UTC day |
| Source health, dedup state, LLM cache | Memory (rebuilt on restart) |
| Generated speech clips | `static/audio/` |
| Secrets | `.env` (git-ignored) or the process environment |

## Command line

| Command | Purpose |
|---|---|
| `python -m squawkbox run` | Start the server. |
| `python -m squawkbox doctor [--offline] [--all-feeds] [--json]` | Validate configuration and connectivity; exit code 1 on failure. |
| `python -m squawkbox backtest ...` | See [BACKTESTING.md](BACKTESTING.md). |
| `python -m squawkbox export ...` | Dump `trading.db` signals to the replay format. |
| `python -m squawkbox briefing [--hours N] [--top N] [--tz TZ] [--format md|html|json] [--out FILE] [--send] [--fetch-calendar]` | The daily briefing, printed or written to a file; `--send` also delivers it through the alert channels. |
| `python -m squawkbox keys create|list|revoke|webhook|plans` | Subscriber API keys and webhooks; see [SUBSCRIBER_API.md](SUBSCRIBER_API.md). |
| `python -m squawkbox healthcheck` | Exit 0 when `/api/health` answers 200 (Docker `HEALTHCHECK`). |
| `squawkbox ...` | Same commands after `pip install -e .`. |
| `make run`, `make doctor`, `make check`, `make docker-up` | Shortcuts (`make help`). |
