# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project uses
[Semantic Versioning](https://semver.org/).

## [Unreleased]

### Added

- **Daily briefing.** `python -m squawkbox briefing` (and `GET /api/briefing`) builds a pre-market digest: the top cards of the last
  16 hours with thesis and invalidation, cards withdrawn since, upcoming high-impact calendar events and yesterday's track record
  (sample sizes and the "insufficient data" flag included), as Markdown, HTML or JSON. `--send` delivers it through the Discord, Slack
  and Telegram channels, and `SQUAWK_BRIEFING=1` does so on a schedule (`SQUAWK_BRIEFING_TIME`, `SQUAWK_BRIEFING_TZ`,
  `SQUAWK_BRIEFING_DAYS`) with restart-safe once-a-day delivery. Adds the `tzdata` dependency for Windows.

- **Watchlists and SEC 8-K intelligence.** A watchlist of tickers, companies and themes (JSON file plus `GET/PUT /api/watchlist`, and
  per-subscriber terms via `PUT /api/v1/watchlist`) raises the priority of matching headlines, lets uncategorised ones through (never
  noise) and produces a card for the matched tickers. The EDGAR 8-K feed is now classified by item code (`form8k_items.toml`: 1.01,
  1.03, 2.02, 3.01, 4.02, 5.02, 8.01 and the rest, each with a severity and a lean; only items adverse on their face get a
  direction) and each filing is resolved to a ticker through the SEC's `company_tickers.json` (checked live, no key, cached, SEC
  User-Agent policy honoured), giving an asset-specific card such as `8-K COMPANY (TICKER): Item 3.01 ...`. The feed shape was
  verified by fetching it. Settings: `SQUAWK_WATCHLIST_FILE`, `SQUAWK_FILINGS`, `SQUAWK_FILINGS_MIN_SEVERITY`, `SQUAWK_TICKER_CACHE_HOURS`.

- **Subscriber API.** Multi-key access for selling the cards. `squawkbox keys create|list|revoke|webhook|plans` manages keys
  stored as `sha256` hashes (plaintext shown once, never logged, constant-time compare) with a plan (`basic`, `pro`, `internal`),
  a per-key rate limit and category / asset entitlements. `GET /api/v1/cards` polls with a `since` cursor,
  `GET /api/v1/stream` is Server-Sent Events with replay from `Last-Event-ID`, and per-subscriber webhooks are signed
  (`X-Squawk-Signature`, HMAC-SHA256 over `timestamp.body`), retried with backoff and filtered by minimum confidence, categories,
  assets and a watchlist. Per-key token-bucket rate limits, failed-auth throttling, SSRF-safe webhook URLs. See
  [docs/SUBSCRIBER_API.md](docs/SUBSCRIBER_API.md). Dashboard endpoints and their CSRF protections are unchanged.
  Settings: `SQUAWK_SUBSCRIBER_API`, `SQUAWK_SSE_KEEPALIVE_SEC`, `SQUAWK_SSE_REPLAY_MAX`, `SQUAWK_WEBHOOK_MAX_ATTEMPTS`,
  `SQUAWK_WEBHOOK_TIMEOUT_SEC`, `SQUAWK_WEBHOOK_ALLOW_INSECURE`.

- **Track record.** `track_record.py` records, for every card leg, the reference price (close of the last 1-minute bar
  completed at the card's timestamp) and the forward return in the signalled direction at +1, +5, +15 and +60 minutes, from
  Binance public klines and Yahoo 1-minute bars. Assets with no free feed (US 2y yield, non-US yields) are marked `unpriced`
  and excluded, stale or missing prices drop the sample, and nothing is guessed. `GET /api/track-record` aggregates hit rate (with
  Wilson interval), mean and median return overall and by category, source, confidence bucket, asset and origin, every figure
  with its sample size and an "insufficient data (<30)" flag; all horizons are always shown. A Track record tab sits next to
  Signals. Persisted in `track_legs` / `track_returns`. Settings: `SQUAWK_TRACK_RECORD`, `SQUAWK_TRACK_STALE_SEC`.

- **Fundamental signal cards.** `signal_card.py` turns every actionable DATA_RELEASE and every headline that reaches the
  signal stage into a structured card: affected assets with a direction each (indices, 2y/10y yields, USD/DXY, gold, oil,
  BTC/ETH, currencies, named sectors and tickers), thesis, horizon, confidence, source reliability and confirmations,
  `invalidation` and `conflicts`. The LLM prompt now also returns `assets`, `thesis`, `horizon` and `invalidation`; the
  deterministic path fills them from a documented, rule-of-thumb macro playbook in `squawkbox/data/macro_playbook.toml`.
  Headlines that deny, correct or contradict an earlier card inside the invalidation window mark it `invalidated`
  (dashboard banner, alert, webhook). Served at `GET /api/cards`, pushed over the WebSocket (`card`, `card_update`,
  `cards_init`) and shown as the new default Signals view. Settings: `SQUAWK_CARDS`, `SQUAWK_CARD_MIN_CONFIDENCE`,
  `SQUAWK_CARD_INVALIDATION_WINDOW_MIN`, `SQUAWK_CARD_CONFLICT_WINDOW_MIN`, `NOTIFY_CARDS`. The test suite now uses a
  throwaway database instead of `trading.db`.

- **Surprise engine (DATA_RELEASE).** `surprise.py` parses actual / forecast / previous from headlines (CPI, core CPI,
  PPI, PCE, NFP, unemployment, jobless claims, GDP, retail sales, ISM, EIA crude, rate decisions; `%`, `K`, `M`, `B`, `bp`,
  negatives, ranges, unicode minus, `(0.3%)`) and from BLS headline shapes (consensus from the calendar), computes the
  surprise in the indicator's unit, a relative surprise and a standardised one, applies a per-indicator polarity (hot CPI
  hawkish, high unemployment dovish, crude build bearish for oil) and attaches an explicit impact map (USD/DXY, 2y/10y,
  ES/NQ, gold, BTC, oil). It runs before the LLM and before the headline is broadcast, e.g.
  `CPI y/y 3.4% vs 3.1% exp (prev 3.2%): HOT +0.3pp -> hawkish`. Nothing is emitted for an unknown polarity, a missing
  forecast, a unit mismatch, an implausible figure, ambiguous countries, ADP, or a revised figure. The same figure from a
  second source is shown but not re-alerted. Signals are stored (`data_releases`), served at `GET /api/releases`, pushed as
  `data_release` WebSocket events, rendered under the headline and alerted (`NOTIFY_RELEASES`). They are informational and are
  never sent to the executor.

- **Economic calendar and release-time burst polling.** `econ_calendar.py` fetches the free weekly calendar
  (`nfs.faireconomy.media/ff_calendar_thisweek.json`, verified live: HTTP 200, fields `title/country/date/impact/forecast/previous`,
  no `actual`) with ETag conditional GET, a 15 minute default refresh (floor 5 minutes), backoff, `Retry-After`, serving the last
  good copy and a SQLite cache that survives restarts. `GET /api/calendar` and a dashboard panel list upcoming events.
  For each high-impact event of a tracked currency that maps to known sources (BLS CPI/PPI/jobs, Census retail sales,
  Fed, ECB, BoE, BoJ, EIA crude, plus FinancialJuice and investingLive), those sources are polled every
  `SQUAWK_BURST_INTERVAL_SEC` from `SQUAWK_BURST_LEAD_SEC` before the scheduled time until a matching item is seen or
  `SQUAWK_BURST_TIMEOUT_SEC` after it, then return to normal. (Module is `econ_calendar` because a top-level `calendar.py`
  would shadow the standard library module.)

- **Immediate fast-lane publishing.** Headlines are stored, broadcast over the WebSocket and (for sources at or above
  `SQUAWK_FAST_LANE_MIN_RELIABILITY`, default 0.95, and priority at or above `NOTIFY_MIN_PRIORITY`) sent to the alert
  webhooks the instant they are classified, before the LLM runs. The LLM or rules signal follows as a `headline_update`
  event with the same headline id (and is stored with the headline for reconnecting clients); the legacy `trade_signal`
  event is unchanged apart from a `headline_id`. WebSocket sends are concurrent with a 2 s per-client timeout so one slow
  client cannot delay the others. Signals are now produced while auto-trading is switched off (the kill switch is a risk
  gate inside `SignalManager`, so nothing trades). `NOTIFY_FAST_HEADLINES=0` disables the early alerts.

- **Adaptive fast-lane polling.** Sources carry a `tier` (`normal`/`fast`), a `fast_interval` and a `stagger`. Official
  sources (Fed, ECB, BLS) and FinancialJuice / investingLive are in the fast tier. `stagger=N` runs N pollers offset by
  interval/N that share one set of ETag/Last-Modified validators, so a new item is noticed after about interval/N.
  Delays carry +/-10% jitter, back off exponentially on failures, honour `Retry-After`, and an HTTP 429 raises a
  per-source throttle level (slower than the normal interval, decays after 10 good polls). `SQUAWK_FAST_TIER=0` turns the
  tier off. `/api/sources` shows `tier`, `effective_interval` and `throttle_level`.

- **Latency instrumentation.** Every headline records its published time (when the feed gives a trustworthy one),
  first-seen time (UTC, ms, taken when the response arrives) and pipeline stamps (`ingested`, `classified`, `deduped`,
  `broadcast`, `signalled`). `detect_lag_ms` (first-seen minus published) and `pipeline_ms` (broadcast minus first-seen)
  are computed per headline; per-source median/p90 detect lag and the first-to-report rate across dedup clusters are
  served at `GET /api/latency`, shown in a dashboard panel and badge, and persisted to SQLite (`headline_latency`,
  `story_reports`) by a write-behind flusher so they survive restarts. See [ARCHITECTURE.md](docs/ARCHITECTURE.md#latency-instrumentation).

### Fixed

- **Webhook shutdown race.** `WebhookDispatcher.close()` now detaches its card listener first and refuses new delivery tasks afterwards, so
  an event arriving mid-shutdown can no longer start a task that outlives the close.
- **Briefing "yesterday" and late starts.** On Monday (or a weekend) the track-record section now reports the previous weekday, Friday,
  instead of an empty Sunday. A process that starts after the day's scheduled time with nothing sent for that day delivers the briefing
  immediately (the last-sent date was already persisted, so it never sends twice).
- **Event-loop stalls.** Rebuilding the watchlist (compiling up to 500 entries of regexes), loading it at startup and opening the
  subscriber key store (SQLite connect and schema) now run in worker threads, and an identical repeat of `PUT /api/watchlist` is not
  rebuilt.
- **Bad-key limiter.** One address's failed attempts no longer lock valid keys out (only requests with an invalid or unknown key are
  throttled), and the table evicts the least recently used address instead of being cleared at 5000 entries, which reset every block.
- **Subscribers saw card internals.** `entitled()` now also filters `conflicts` to the key's entitled assets (they quoted other cards'
  headlines) and strips the rules engine's `playbook` ids and every `extra` field except `release` and `filing`.
- **`PUT /api/v1/webhook` wiped the watchlist.** It replaced all filters, silently dropping a watchlist set earlier. It now merges: filters
  the request does not mention are kept, an empty value clears one, and a changed watchlist calls the watchlist-change hook.
- **Fast-path card task leak.** `_card_fast` kept an entry for every headline that never reached the slow path. Entries now remove
  themselves through a done callback, are swept after a TTL, and are dropped where the trading dispatcher skips a headline.
- **Track record clock and sample size.** Prices are now measured from the card's publish time (the card event's `ts_ms`) rather than
  from when the story was first seen; `first_seen_ms` is stored per leg (additive migration) and the report's `timing` block shows the
  publish delay. The trial is the card: `n`, the hit rate, its Wilson interval and the `insufficient data (<30)` flag use `n_cards` (a card
  is a hit when the mean directional return of its legs is positive), so seven legs of one card can no longer clear the flag. Leg-level
  numbers remain under `legs`, marked non-independent.
- **Playbook precision.** A foreign central bank headline no longer gets US legs just because "U.S." or the Fed is mentioned (the Fed or
  US data must be the actor: `us_actors` / `us_reference` in `macro_playbook.toml`); `bank of ...` and `central bank` no longer name the
  `SECTOR:BANKS` leg; a politician demanding rate cuts ("Trump calls for rate cuts, attacks Powell") makes no monetary card and
  `TRUMP_POLICY` no longer triggers the `mp-*` themes; "Trump suspends tariffs on Mexican imports" is tariff relief instead of an
  ambiguous both-poles headline.
- **Retraction detection was too broad.** "Correction" (a market correction), "clarif...", "false" and "fake" retracted any matching
  card. Retraction now needs correction-of-a-report phrasing ("issues a correction", "corrects its report", "Correction: ..."),
  clarification of remarks, "report is false", and so on; "fake news" counts only from an official source.
- **Max concurrent streams could be bypassed.** The stream slot was counted only when the response generator started, so concurrent
  requests all passed the limit check. The slot is now reserved synchronously in the handler and released by the generator or, if it
  never starts, by the response's cleanup task.
- **Live SSE dropped out-of-order events.** Card persistence and fan-out are one critical section (`CardService._publish` holds an
  `asyncio.Lock`), so listeners see events in `seq` order, and a stream that sees a `seq` gap now replays the missing events from the
  database instead of skipping them.
- **Webhook SSRF.** Address checks used a blocklist that let carrier-grade NAT (`100.64.0.0/10`) and some IPv6 forms through; they now
  require `ipaddress.is_global` (and unwrap IPv4-mapped, 6to4, Teredo and NAT64 addresses). Delivery no longer resolves the name twice:
  a custom aiohttp resolver resolves once, validates every address and connects to that address (Host and TLS name unchanged), the URL
  is re-validated at delivery time, and redirects stay off.
- **Subscriber watchlists were global.** One key's terms were merged into the server's headline matcher, so a junk term such as "the"
  raised priority, fed the LLM and trading pipeline and created shared entity cards for everyone. Subscriber terms are now only a
  per-key delivery filter; the operator's own watchlist file stays the only global one. Terms are validated (2-60 characters, a
  ticker or 3+ characters, stopwords rejected, at most 100 per key), the silent 2000-term truncation is gone, and `watchlist_hits` and
  "your watchlist" wording are stripped from cards delivered to subscribers. `GET /api/watchlist` no longer reports `subscriber_terms`.
- **A second data release cancelled the first's card and lost its own.** DATA_RELEASE cards are no longer invalidated by contradiction
  matching (CPI then core CPI, or any new print), only by an explicit revision or correction of the same indicator; an invalidation
  can no longer suppress a release card; the contradiction check ignores headlines whose figures differ, as dedup does.
- **The paid card feed was readable without a key.** `GET /api/cards`, `/api/briefing`, `/api/track-record` and the other dashboard read routes, plus the `/ws` card feed, now require `X-API-Key` when `SQUAWK_API_KEY` is set (or `SQUAWK_REQUIRE_AUTH_READS=1`). `/ws` takes the key as a header or a first `{"type":"auth"}` message; the dashboard sends its stored key. `/api/health` stays open. Default localhost behaviour is unchanged.

- **Binance algo orders.** Stop and take-profit orders are algo orders in ccxt>=4.5; cancel, fetch and list now pass
  `{'trigger': True}`, leftover algo orders are swept after a flatten, and cancel failures log at warning. `ccxt` is
  pinned to `>=4.5.37`.
- **CSRF on mutating endpoints.** Without an API key, `toggle`, `close-all` and `close/{id}` now also require
  `X-Requested-With: squawkbox` and an allowlisted/localhost `Origin`/`Referer`; `/ws` refuses non-allowlisted origins.
  `toggle` accepts `{"enabled": bool}`. The dashboard sends the header.
- **LLM parsing.** Non-finite or out-of-range confidence (NaN, inf, negative, >100) and unknown/empty instruments now
  yield `NO_TRADE`; values in (1, 100] are read as percentages; there is no default-to-BTC or substring matching.
- **Daily rollover.** `on_trade_opened`, `on_trade_closed` and `adopt_position` roll the UTC day first, so a close
  just after midnight is booked on the new day instead of being wiped by the next reset (also fixes the backtest).
- **Rules sentiment.** Bare `prices` no longer counts as an inflation word, so "Oil prices surge" / "Gold prices surge" are
  LONG for that instrument instead of SHORT (consumer/producer/import/retail prices still count as inflation).
- **Dedup polarity.** Headlines are no longer merged when they differ by a negation ("no rate cut" vs "rate cut"), an
  antonym verb ("raises"/"cuts", "agrees"/"rejects", "lifts"/"raises"), or opposite keyword sentiment; the difflib
  fallback now needs at least 0.5 token Jaccard overlap.
- **Startup sync.** `BinanceExecutor` refuses new entries until balance and reconcile have both succeeded (exits stay
  allowed) and retries the sync periodically; the starting-equity baseline is never persisted from an unverified balance.
- **Backtest stale fills.** A fill is skipped (`stale_entry_bar` counter) when the next bar opens more than
  `max_entry_gap_bars` (default 3, `--max-entry-gap-bars`) bar-intervals after headline + latency. The docs now state
  that max drawdown is measured on realised closes only.
- **Binance hedge mode and partial fills.** Position mode is detected at init: in hedge mode orders carry `positionSide`
  instead of the rejected `reduceOnly`. A partially filled entry has its remainder cancelled and the stop/target sized
  to the filled quantity.

## [2.2.0]

### Added

- **Pluggable LLM providers.** `LLM_PROVIDER=ollama` (default) or `openai_compatible` with
  `LLM_BASE_URL`, `LLM_API_KEY`, `LLM_MODEL`, built on aiohttp. Works with OpenAI, OpenRouter, LM Studio,
  vLLM and any other `/chat/completions` endpoint.
- **Rules-based fallback signal.** When the LLM is unreachable the engine emits a deterministic signal from the
  filters' sentiment and impact scores, flagged `signal_source="rules_fallback"` and capped at
  `RULES_FALLBACK_MAX_CONFIDENCE` (0.70, below the 0.75 trading threshold) so it is shown but not traded.
  `LLM_FALLBACK=0` turns it off. The signal origin is stored in a new `signals.signal_source` column (added to
  existing databases automatically).
- **Alert webhooks** (`notifier.py`): Discord, Slack and Telegram bot messages for signals and trades, with
  confidence and priority thresholds, a per-channel rate limit, retries with exponential backoff and a bounded
  fire-and-forget queue that cannot block trading.
- **Backtesting harness** (`python -m backtest`): replays headlines through the live filters, risk gates and
  stop/target maths with next-bar-open fills, fees, slippage and a stop-first rule for ambiguous bars. Reports
  win rate, profit factor, expectancy, drawdown, Sharpe and per-category/per-source breakdowns as console text,
  CSV, JSON and a self-contained HTML report. `python -m backtest.export` turns `trading.db` into a replay file.
  Ships with a clearly labelled synthetic sample dataset.
- **Binance executor.** `BinanceExecutor` now places orders through ccxt on Binance USD-M futures: testnet by
  default, reduce-only exits, exchange-side stop-loss and take-profit orders, precision and minimum-notional
  handling, startup reconciliation of positions and stale trade rows, and no exceptions escaping the trading loop.
- **Packaging.** `Dockerfile` (slim, non-root, `HEALTHCHECK` on `/api/health`), `docker-compose.yml` with an
  optional bundled Ollama, `Makefile`, `pyproject.toml` metadata with a `squawkbox` console script, and
  `python -m squawkbox doctor` for first-run diagnostics.
- `SQUAWK_DB_PATH` to place the database on a mounted volume.
- Trading mode `TESTNET` alongside `PAPER` and `LIVE` in the API and dashboard.
- Documentation: `docs/ARCHITECTURE.md`, `docs/CONFIGURATION.md`, `docs/BACKTESTING.md`.

### Changed

- `SignalManager` accepts an injectable clock and a `persist` flag; `compute_sl_tp` and `ratchet_trailing_stop`
  were extracted from `PaperExecutor` so the backtester reuses them. Live behaviour is unchanged.
- `EXECUTOR=binance` now selects the Binance executor on the testnet (it previously always fell back to paper
  because `PAPER_MODE` was hard-coded). Without API keys it still falls back to paper and logs an error.
- `/api/health` reports the active LLM provider under `llm` (the `ollama` key is kept for compatibility and
  reflects whichever provider is active).
- `MAX_DAILY_LOSS_USD` and `MAX_DAILY_LOSS_PCT` can be set from the environment.

### Fixed

- **The daily loss circuit breaker survived no restart.** Daily P&L and trade count are now persisted per UTC
  day in a `risk_state` table, restored at startup and reset at the UTC day rollover.
- **`MAX_DAILY_LOSS_PCT` was defined but never used.** The effective limit is now the tighter of the USD limit
  and the percentage of the day's starting equity.
- **The dashboard assumed 10,000 starting equity.** `starting_equity` is now part of `/api/trading/status` and
  the `position_update` WebSocket event, and the total P&L tile uses it.

## [2.1.0]

### Added

- Source registry with per-source health, backoff and conditional GET.
- Cross-source fuzzy dedup with multi-source confirmations and combined reliability.
- Smarter filters: more categories, a noise gate and an impact score.
- API hardening: key auth for mutating endpoints, `/api/health`, locked-down CORS, graceful shutdown.
- Offline test suite and GitHub Actions CI (Python 3.11 and 3.12).

## [2.0.0]

### Added

- LLM-driven trading pipeline (Ollama), risk-managed paper executor, trailing stops, SQLite persistence and the
  trading dashboard.
