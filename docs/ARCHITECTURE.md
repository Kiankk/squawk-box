# Architecture

Squawk Box turns a firehose of financial headlines into a small number of risk-checked trade
decisions, and shows all of it live in a browser dashboard. This page describes how the pieces fit
together and which guarantees each stage makes.

## Data flow

```mermaid
flowchart LR
    subgraph Sources
        RSS["RSS / Atom registry<br/>(sources.py, ~30 feeds)"]
        SEC["SEC EDGAR"]
        TG["Telegram channels<br/>(optional, Telethon)"]
    end

    RSS --> ING
    SEC --> ING
    TG --> ING

    subgraph Ingestion["ingestion.py"]
        ING["poll + backoff + health"] --> DEDUP["cross-source fuzzy dedup<br/>(dedup.py) -> confirmations"]
        DEDUP --> FILT["filters.py<br/>category, sentiment, impact"]
    end

    FILT --> HQ[(headline_queue)]
    FILT --> TQ[(trading_queue)]

    HQ --> DISP["dispatcher"] --> WS["WebSocket /ws<br/>dashboard"]
    DISP --> TTS["tts_engine<br/>audio squawk"]

    TQ --> TD["trading_dispatcher<br/>priority gate"]
    TD --> LLM["llm_engine.py"]

    subgraph Providers["llm_providers.py"]
        OLL["Ollama (default)"]
        OAI["OpenAI-compatible<br/>/chat/completions"]
    end
    LLM --> OLL
    LLM --> OAI
    LLM -. "LLM unreachable" .-> RULES["rules_signal.py<br/>signal_source=rules_fallback<br/>confidence capped"]

    LLM --> SM
    RULES --> SM

    subgraph Risk["signal_manager.py (risk gates)"]
        SM["kill switch, confidence, daily loss,<br/>daily trades, open positions,<br/>cooldowns, throttle, conflicts"]
    end
    SM --> SQ[(signal_queue)]
    SM <--> RS[("risk_state<br/>(SQLite, per UTC day)")]

    SQ --> EL["execution_loop"]
    EL --> EX{{"executor.py"}}
    EX --> PAPER["PaperExecutor<br/>(simulated)"]
    EX --> BIN["BinanceExecutor<br/>(ccxt, testnet by default)"]
    PAPER --> DB[("trading.db<br/>signals, trades,<br/>equity, risk_state")]
    BIN --> DB
    MON["price_monitor_loop<br/>SL / TP / trailing / duration"] --> EX

    EX -- "trade events" --> WS
    EX -- "trade events" --> NOTI
    SM -- "signals" --> NOTI["notifier.py<br/>bounded queue, rate limit, retries"]
    NOTI --> HOOKS["Discord / Slack /<br/>Telegram bot"]

    DB -. "python -m backtest.export" .-> BT
    subgraph Backtest["backtest/ (offline)"]
        BT["replay engine<br/>reuses filters, rules_signal,<br/>SignalManager, SL/TP helpers"]
    end
```

## Modules

| Module | Responsibility |
|---|---|
| `sources.py` | Registry of feeds: id, URL, poll interval, reliability (0-1), category hint. Individual sources can be disabled with `SQUAWK_DISABLED_SOURCES`. |
| `ingestion.py` | Polls each source on its own loop with conditional GET, exponential backoff and per-source health (`/api/sources`). Emits `Headline` objects. |
| `surprise.py` | Surprise engine: parses releases from headlines/calendar events, computes surprise and polarity, builds the DATA_RELEASE signal and impact map. Rules only, no LLM. |
| `econ_calendar.py` | Weekly economic calendar: rate-limited fetch, cache, event-to-source mapping and the burst-polling schedule. |
| `polling.py` | Adaptive poll scheduling: fast tier, staggered pollers, jitter, backoff, `Retry-After`, 429 throttle level. Pure functions with an injectable RNG. |
| `dedup.py` | Cross-source fuzzy matching. A headline reported by several outlets is emitted once and gains `confirmations`, `confirmation_sources` and a noisy-OR `combined_reliability`. |
| `filters.py` | Keyword/regex categories (Fed, macro, geo, crypto, ...), a noise gate for listicles and opinion, a negation-aware sentiment score and a 0-100 impact score. |
| `llm_providers.py` | `OllamaProvider` and `OpenAICompatibleProvider`: health probe + "prompt in, text out". Selected by `LLM_PROVIDER`. |
| `llm_engine.py` | Builds the prompt (headline, category, sentiment, confirmations, source reliability, priority), calls the provider under a concurrency semaphore, parses the JSON (tolerating `<think>` blocks), caches by headline, and falls back to rules when the provider is unreachable. |
| `signal_card.py` | Fundamental signal cards: asset registry, macro playbook loader, `rules_card` / `llm_card` / `release_card` builders, `CardEngine` (conflicts, retraction and contradiction detection). |
| `card_service.py` | Decides when cards are produced, persists `cards` / `card_events`, fans events out to the WebSocket, alerts and other listeners. |
| `track_record.py` | Prices every card leg at +1/+5/+15/+60 min from free 1-minute bars (no lookahead, unpriced assets excluded) and aggregates hit rate, mean and median return with sample sizes. |
| `subscribers.py`, `subscriber_api.py`, `webhooks.py` | Paid API: hashed keys, plans and entitlements, rate limits, `/api/v1` polling and SSE, signed webhooks. |
| `filings.py`, `watchlist.py` | SEC 8-K item classification and CIK -> ticker map; the operator watchlist that boosts priority and makes entity cards. |
| `briefing.py` | Daily pre-market digest (top cards, calendar, yesterday's track record) as Markdown / HTML / JSON, CLI, `GET /api/briefing` and an optional scheduled delivery through the alert channels. |
| `rules_signal.py` | Deterministic signal from the filter output. Pure function: same input, same output. Used as the live fallback and as the default backtest signal. |
| `signal_manager.py` | The risk brain. Twelve sequential gates, position sizing by confidence tier, SL/TP derivation, daily counters persisted per UTC day. Accepts an injectable clock so the backtester runs the identical code on simulated time. |
| `executor.py` | `PaperExecutor` (simulated) and `BinanceExecutor` (ccxt). Shared pure helpers `compute_sl_tp` and `ratchet_trailing_stop`. |
| `notifier.py` | Fire-and-forget alerts: bounded queue, per-channel token bucket, retries with backoff. |
| `latency.py` | Latency instrumentation: pipeline stamps, `detect_lag_ms`, per-source median/p90 and first-to-report rate, write-behind persistence. |
| `database.py` | Async SQLite (WAL): `signals`, `trades`, `daily_stats`, `equity_snapshots`, `risk_state`, `headline_latency`, `story_reports`, `data_releases`, `cards`, `card_events`, `track_legs`, `track_returns`, `api_keys`, `webhook_deliveries`. |
| `server.py` | FastAPI app: dashboard, REST, WebSocket, lifespan startup/shutdown of every background task. |
| `price_feed.py` | Live prices (Binance public API for crypto, Yahoo for the rest) for the paper executor. |
| `backtest/` | Offline replay engine, metrics, report writers, exporter. See [BACKTESTING.md](BACKTESTING.md). |
| `squawkbox/` | CLI: `run`, `doctor`, `backtest`, `export`, `keys`, `briefing`, `healthcheck`, `version`; the playbook and 8-K item data files. |

## Economic calendar and release bursts

`econ_calendar.CalendarService` downloads the free weekly calendar JSON at most once per `SQUAWK_CALENDAR_REFRESH_SEC`
(floor 5 minutes; ETag conditional GET; exponential backoff; `Retry-After`; the last good copy is kept in memory and in
SQLite). The feed has `title`, `country` (a currency code), `date`, `impact`, `forecast` and `previous`; it has **no
`actual`**, so it announces a release but never reports the number. Only the current week is published (the next-week file
returns 404), so Sunday-evening events appear after the weekly rollover.

For every high-impact event of a tracked currency whose title matches a rule (CPI, PPI, jobs, retail sales, GDP, PCE,
ISM, jobless claims, EIA crude, FOMC/Fed speakers, ECB, BoE, BoJ) the service opens a **burst window** in
`polling.BurstPlan`:

```
 T-60 s ------------------ T (scheduled) ------------------ T+120 s
   |  burst polling at SQUAWK_BURST_INTERVAL_SEC (2 s)  ...  |
   +--> ends early as soon as a new item whose title matches the release terms appears on a target source
```

Targets are the matching official feeds (e.g. `bls_cpi`, `bls_empsit`, `census_indicators`, `fed_monetary`, `ecb_press`,
`boe_news`, `boj_whatsnew`, `eia_press`) plus the fast squawk feeds `finjuice` and `investinglive`. Dedicated feeds
(BLS CPI/employment, Fed monetary, speeches) end the burst on any new item; shared feeds need a title match, because
otherwise an unrelated press release would end it. Events with no matching rule get no burst (without terms there is no way
to know when to stop). Releases with no official feed in the registry (jobless claims, GDP, PCE, ISM) are burst on the
two squawk feeds only. When a window opens the watcher wakes the source's first poller so a source sleeping on a 120 s
interval does not miss the start. Bursts can still be slowed: 429 throttling and `Retry-After` apply during a window, and a 2 s interval against a host may be refused, so check each host's terms.

## Surprise engine (DATA_RELEASE)

`surprise.parse_headline` runs inside `publish_headline`, before the broadcast and in microseconds, so a numeric release is
signalled without waiting for the LLM. Pipeline: find "ACTUAL vs FORECAST" statements (or the BLS headline shapes, or an
`ACTUAL x (FORECAST y, PREVIOUS z)` label form) -> resolve the indicator, country and period from the text around each
statement -> parse each figure in the indicator's unit -> take the forecast from the headline, else from the calendar
(`CalendarService.find_event`: same indicator, currency and period, scheduled within 8 h before / 1 h after) -> compute.

```
surprise = actual - forecast            pp for %, K, M, pts, bps for rate decisions
relative = surprise / |forecast|
z        = surprise / typical_miss      buckets: |z| < 0.5 in line, < 1.5 SMALL, < 3 MEDIUM, else LARGE
bias     = sign(surprise) x polarity    higher CPI, PPI, PCE, NFP, GDP, retail, ISM, claims-down, rate-up = hawkish
```

Polarity: CPI/core CPI/PPI/PCE/NFP/GDP/retail/ISM above forecast are hawkish; unemployment rate and jobless claims above
forecast are dovish; a crude build vs forecast is bearish for oil; a rate decision above forecast is hawkish. Impact map
(HAWKISH shown, DOVISH flips every leg): inflation, unemployment and rate surprises -> USD/DXY up, US 2y and 10y yields
up, ES and NQ down, gold down, BTC down; growth data (NFP, GDP, retail, ISM, claims) -> USD, yields, gold only, because
equities and BTC can rally or fall on strong growth depending on the regime; non-USD releases -> that currency vs USD and
its 2y/10y yields; EIA crude -> oil only. Rate-expectation legs (USD, yields) are marked `core`; the rest are
`regime-dependent`. Both the map and `typical_miss` (e.g. CPI 0.1pp, NFP 75K, claims 12K, crude 2.0M, rate decisions
10 bps) are maintainers' rules of thumb, not estimated from data; tune them in `surprise.py`.

The engine refuses rather than guesses: unknown polarity (e.g. trade balance), no forecast, a forecast that is only a
"prior", mismatched units (`K` on a percentage), implausible values, two countries in one headline, ADP, an unsigned
`25bp` that does not say cut or hike, a figure that is itself a revision (or marked initially/originally reported), a figure introduced by a forecaster or preview
(expects, forecasts, next week, recap), and sub-series that share an indicator's name (prices paid, gasoline stocks, personal spending). A second
figure after `vs` with no consensus marker is never replaced by the calendar forecast, and calendar events released together under
different titles (GDP vs GDP price index, refinancing vs deposit rate) are treated as ambiguous. Forecast ranges use their midpoint
(shown as `[consensus range a-b]`); a range as the actual is accepted only for policy-rate target ranges. A headline carrying two
metrics yields two releases. The same figure arriving from another source within 30 minutes is attached but flagged
`duplicate` and neither re-alerted nor re-stored. Parsing handles the shapes used by squawk feeds and the BLS headlines;
free-form prose is not parsed, and FinancialJuice's exact wording could not be sampled (the feed refused our request).

## Signal cards

The product surface for discretionary, fundamentals-driven traders. A card is produced for every actionable
DATA_RELEASE and for every headline that reaches the signal stage and moves identifiable assets. It states the headline,
category, **affected assets with a direction each** (equity indices ES/NQ/SPY, US 2y/10y yields, USD/DXY, gold, oil, BTC,
ETH, currencies against USD, named sectors and tickers), a one-line **thesis**, a **time horizon** (`immediate`,
`intraday`, `swing`), a **confidence**, the **source reliability and confirmation count**, an **invalidation** (what would
prove it wrong and until when) and **conflicts** (recent opposing cards on the same asset).

```
DATA_RELEASE (surprise.py)  --> release_card   legs = the release's impact map            origin data_release
headline + LLM answered     --> llm_card       assets / thesis / horizon / invalidation   origin llm
LLM down, or no assets named--> rules_card     macro playbook (data file), templated      origin rules
        |
        v
CardEngine.add: conflicts both ways  ->  card_service: SQLite (cards, card_events) -> WebSocket, alerts, track recorder
CardEngine.process_headline (every published headline): retraction / contradiction -> card_update, status "invalidated"
```

**Playbook.** `squawkbox/data/macro_playbook.toml` holds themes (monetary policy, inflation, growth data, oil supply,
geopolitics, trade policy, banking stress, crypto policy, chips), their legs for the positive pole (the negative pole flips
every leg), regex triggers with an explicit pole, and sector names with their ETF proxy. It is a **maintainers' rule of
thumb and regime dependent**; legs are marked `core` (the mechanism itself, e.g. hawkish -> USD and yields up) or
`regime-dependent` (the usual but unreliable knock-on, e.g. equities and gold). The rules path never guesses: a headline
that matches both poles of one theme, a retraction, or no trigger gets no card; a trigger whose text is already claimed by
an earlier one is ignored, so "rules out a rate cut" is hawkish and not also dovish. A headline that names a sector or a
`$TICKER` gets an extra leg whose direction follows the headline's own tone, or `WATCH` (shown, never tracked) when it has none.
`rules_card` is a pure function: same headline, same card. Rules confidence is `base + 0.05 per extra confirmation (max 2) +
0.10 x (reliability - 0.5)`, clamped to 0.30-0.80; release confidence is 0.55 / 0.70 / 0.82 for SMALL / MEDIUM / LARGE.
All of these are heuristics; confidence is not a measured hit rate.

**Precision guards** (found by running the rules path against live feeds): a trigger preceded within a few words by a negator
("not", "won't", "without") is skipped, so "agreeing not to use nuclear weapons" is not an escalation; the themes whose legs
are US assets (`us_only`: monetary policy, inflation, growth data) refuse a headline about a non-US economy unless the Fed or US data is
the actor (`us_actors`): "yen jumps against the U.S. dollar" or "ECB will not follow the Fed" do not count; a politician demanding a rate move
("Trump calls for rate cuts") is suppressed (`[[suppress]]`), `TRUMP_POLICY` alone never selects a monetary theme, central banks are not the
`SECTOR:BANKS`, and a relief verb before "tariffs on" ("suspends tariffs on Mexican imports") makes a relief card rather than an ambiguous one; a rules card needs a source with reliability >= `SQUAWK_CARD_RULES_MIN_RELIABILITY`
or two confirmations; and a card that says the same thing (same direction on the same assets, same names in the headline) as an
active card within the conflict window is counted as a confirmation of that card (`confirmations`, `confirmation_sources`,
`extra.merged`) instead of a second card.

**LLM path.** The system prompt asks for `assets` (ids from a fixed list; a ticker must appear in the headline), `thesis`,
`horizon` and `invalidation` next to the existing scalp fields. The parser validates every asset, drops unknown ones and
defaults the horizon. An LLM card needs `SQUAWK_CARD_MIN_CONFIDENCE`; a model that judged the headline routine
(`NO_TRADE`, no assets) produces no card and the playbook does not second-guess it.

**Conflicts.** When a card is added, every active card created within `SQUAWK_CARD_CONFLICT_WINDOW_MIN` with the opposite
direction on one of the same assets is listed in `conflicts` on both cards (the older one receives a `card_update`).

**Corrections and denials.** Every published headline is checked against active cards still inside their invalidation
window (`SQUAWK_CARD_INVALIDATION_WINDOW_MIN`). Same story means at least 60% token containment of the smaller headline and
at least two shared non-generic tokens (retraction words ignored; "Fed", "rates", "market" and similar never link two
headlines alone). A retraction marker (denies, issues a correction or corrects its report, walks back, not true, ...; a market "correction" is not one, and "fake news" counts only from an official source) from a source with reliability >= 0.7 or at least the card's
invalidates it; a headline with opposite polarity (the dedup negation / antonym guards) and no marker invalidates it only
from a source at least as reliable as the card's. A weaker source is recorded under `challenges`. An invalidated card keeps
its place with a red banner and an alert on the dashboard and the webhooks; a headline that invalidated a card never becomes a
card itself. The matching is lexical: a paraphrased denial with no shared names will be missed.

## Track record

`track_record.py` answers "how did the cards actually do?" with free public data and without flattering the result.

```
card published at T (the card event's ts_ms; first_seen_ms = created_ms = when we first saw the story, stored and reported too)
  reference price = close of the last 1-minute bar COMPLETED at T          (bar ends <= T, nothing later is read)
  forward price   = same rule at T+1m, T+5m, T+15m, T+60m                   (resolved after the target + 20 s)
  return          = move in the signalled direction, in percent            (hit = return > 0)
```

* **Sources.** Binance public klines for BTC and ETH; Yahoo 1-minute chart bars for ES, NQ, SPY, DXY, gold, WTI, the US 10y
  yield (`^TNX`, relative change of the yield level), currencies against USD, sector ETF proxies and US tickers. The US 2y yield
  and all non-US yields have no free feed: they are `unpriced`, shown on the card and excluded from every statistic. `WATCH` legs
  have no direction and are excluded too. Nothing is estimated.
* **No lookahead.** `price_at(bars, t)` only considers bars that had ended by `t`, so a bar still forming at the signal time never
  leaks in; the tests change every later bar and show the reference does not move. Resolution works from timestamps, so a restart
  or an outage only delays it (rows are persisted in `track_legs` / `track_returns`; a fetch that keeps failing for 2 hours past the
  last horizon is given up).
* **Staleness.** If the last completed bar is older than `SQUAWK_TRACK_STALE_SEC` at the reference or at a horizon (market closed, gap)
  the sample is dropped as `stale` / `no reference price`, not carried forward.
* **Aggregation.** `GET /api/track-record` always returns all four horizons for the overall figure and for each category, source,
  confidence bucket, asset and origin, each with `n` (= `n_cards`: the trial is the card, not the leg), hits / misses / flat, hit rate with a Wilson 95% interval, mean and
  median return, and `flag: "insufficient data (<30)"` below 30 cards. A card is a hit when the mean directional return of its legs is
  positive. Leg-level figures are under `legs` (`n_legs`-sized, `independent: false`, no interval) and never clear the flag. `timing`
  reports the median publish delay (publish time minus `first_seen_ms`). No horizon or group is selected by outcome. `include_invalidated=false` removes cards later invalidated; by default they stay in.
* **Limits.** 1-minute bars make the +1m horizon coarse (the reference can be up to a minute older than the story); a bar close is not
  an executable price; yields use a relative change, so means are not comparable across kinds of asset; the first live samples take
  weeks to reach n = 30 in any group.

## Subscriber API

For selling the cards: `subscribers.py` (keys, plans, entitlements, rate limits, filters, signing), `subscriber_api.py`
(`/api/v1`: `me`, `cards` polling, `stream` SSE, `webhook`), `webhooks.py` (outbound delivery) and `squawkbox keys ...`
(`squawkbox/keys_cli.py`). Usage is in [SUBSCRIBER_API.md](SUBSCRIBER_API.md); the design points are:

```
card_service event {seq, type, card}
    |-- SQLite card_events (seq = autoincrement: the cursor)  <-- GET /api/v1/cards?since=<seq>      (replays history)
    |-- CardHub (bounded queue per stream)                    --> GET /api/v1/stream, replay from Last-Event-ID then live
    '-- WebhookDispatcher (one ordered worker per key)        --> signed POST with retries
 every path: Subscriber.entitled(card)  ->  per-subscriber filters (confidence, categories, assets, watchlist)
```

* **One cursor.** Polling, SSE ids and webhook event ids are all `card_events.seq`; a card update is an event of its own, so a
  client that reconnects after an outage gets the invalidations it missed, not just the new cards. The SSE handler subscribes to the
  live hub *before* it replays from SQLite and skips anything at or below the last id it sent, so nothing falls in the gap and
  nothing is sent twice.
* **Keys.** `sqb_<id>_<secret>`; `sha256(secret)` is stored, the plaintext is shown once and never logged, lookup is by id and the
  compare is `hmac.compare_digest` against the stored hash or, for an unknown id, a dummy hash. Failed attempts are limited per address.
  Per-key rate limiting is a token bucket (`X-RateLimit-*`, `Retry-After`).
* **Entitlement before filters.** A plan (or a per-key override) limits categories and assets; legs outside it are removed, and a card with
  none left is never delivered by any channel.
* **Webhooks.** HMAC-SHA256 over `timestamp.body` (fresh timestamp per attempt, stable delivery id), retry on network errors / 5xx / 408
  / 429 with exponential backoff and `Retry-After`, no redirects, https and public addresses only (checked on configuration and again by
  resolving the host at delivery time).
* **SQLite and the event loop.** `KeyStore` is blocking `sqlite3` on the same file the async code uses through aiosqlite. A blocking
  write on the loop thread deadlocks against an aiosqlite transaction that is waiting for a loop turn to commit (it showed up as
  `database is locked` 10 s later when tested live), so every call from async code goes through `asyncio.to_thread`; a regression test
  holds an open write transaction while a request authenticates.
* The dashboard endpoints and their `SQUAWK_API_KEY` / CSRF rules are unchanged; `/api/v1` has its own authentication and uses an
  `Authorization` header that a browser never attaches by itself.

## Watchlists and SEC 8-K intelligence

**Watchlist** (`watchlist.py`). Tickers, companies (name, ticker, aliases) and themes (keywords), from a JSON file
(`SQUAWK_WATCHLIST_FILE`, rewritten by `PUT /api/watchlist`). It is the operator's own: the terms
subscribers set on their keys (`PUT /api/v1/watchlist`) are only a per-subscriber delivery filter and never reach this matcher. A matching headline is flagged (`watchlist_hits`), its priority
is raised to 3 so it reaches the signal stage even when no filter category matched it (noise such as "5 stocks to buy: ..." never
matches), and it gets a card for the matched tickers in the fast path, before any LLM: direction from the headline's own tone, or
`WATCH` when it has none. A theme-only match raises priority but names no asset, so it makes no card. Ticker matching is conservative:
`$AAPL`, `(AAPL)`, `NASDAQ: AAPL`, or a bare upper-case `AAPL` of three or more letters; `F` or `T` need a `$`, parentheses or an
exchange prefix. The LLM path does not replace a card that already exists for the headline.

**8-K classification** (`filings.py`, `squawkbox/data/form8k_items.toml`). The EDGAR "current events" Atom feed
(`sec_edgar_8k`) gives, per filing, `8-K - COMPANY (CIK) (Filer)` and a summary that lists `Item 3.01: ...` lines (the parser keeps
the summary; verified against the live feed). Each item code has a label, a severity (0 administrative to 3 serious), a lean and a
heuristic confidence. Severity and lean come from the most serious item (an adverse one wins a tie). Only items that are adverse on
their face (1.03 bankruptcy, 2.04 accelerated obligation, 2.06 impairment, 3.01 delisting notice, 4.02 restatement) get `DOWN`;
2.02 results, 5.02 officer changes, 1.01 agreements and the rest are `WATCH` ("affected, direction unknown"), because the feed carries
the item codes and never the text, so an Item 2.02 can be a beat or a miss. The data file says this per item and is a rule of thumb.

**Ticker resolution.** `TickerMap` reads the SEC's `https://www.sec.gov/files/company_tickers.json` (verified reachable without a key,
about 8,000 companies), caches it next to the database and downloads it again after `SQUAWK_TICKER_CACHE_HOURS`; a failed refresh keeps
the cache. The request carries the `SquawkBox/2.0 (<SQUAWK_CONTACT>)` User-Agent the SEC's fair-access policy requires, so set your own
contact. Where a CIK has several tickers the first (primary class) wins. An unresolved CIK gives a headline with no ticker and no card.

**Cards.** An 8-K card needs a ticker, is never made for an amendment (8-K/A), and for a ticker that is not watchlisted needs item severity
>= `SQUAWK_FILINGS_MIN_SEVERITY` (default 3: the feed is mostly routine paperwork from thousands of companies). The headline becomes
`SEC 8-K COMPANY (TICKER): Item 3.01 ...`, `category=SEC_FILING`, priority raised by severity. Ticker legs are priced through Yahoo for the
track record; `WATCH` legs are not tracked.

## Daily briefing

`briefing.py` builds a pre-market digest and renders it as Markdown, HTML or JSON from the same data:

* **Top cards** of the look-back window (`SQUAWK_BRIEFING_LOOKBACK_HOURS`, default 16 h), ranked by `confidence + 0.1 for a
  DATA_RELEASE + 0.03 per extra confirming source (max 3)`, with assets, thesis, what would make the card wrong, source and conflicts.
  Cards withdrawn since (retracted or contradicted) are listed separately.
* **Upcoming high-impact calendar events** for the next 24 h, from `econ_calendar` (the cached weekly calendar; the CLI loads it from
  SQLite and `--fetch-calendar` refreshes it). A missing or stale (> 12 h) calendar is reported as such, not hidden.
* **Yesterday's track record**: the previous weekday in `SQUAWK_BRIEFING_TZ` (Monday reports Friday; [00:00, 24:00) local), every horizon with sample size,
  hit rate and interval, and the "insufficient data (<30)" flag, which one day of cards will almost always carry.

`python -m squawkbox briefing [--format md|html|json] [--out FILE] [--send]` prints or writes it (`--send` queues the Markdown through
the Discord, Slack and Telegram channels, split at paragraph breaks to fit their message limits); `GET /api/briefing` serves it.
With `SQUAWK_BRIEFING=1` the server delivers it at `SQUAWK_BRIEFING_TIME` in `SQUAWK_BRIEFING_TZ` on `SQUAWK_BRIEFING_DAYS`.
`BriefingScheduler` sleeps in 30 s steps toward the next local run time (`zoneinfo`, so 07:30 stays 07:30 across daylight saving) and records
the last delivered day in the `kv_cache` table, so a restart neither repeats nor skips a day (a process that starts after today's scheduled time, on a briefing day with nothing sent yet, sends it at once); a delivery that raises is not marked sent.
All dynamic text in the HTML is escaped.

## Fast path and slow path

```
fetch -> parse -> classify -> dedup -> headline_queue -> publish_headline  (WebSocket, alert webhook, TTS task)
                                    \-> trading_queue  -> analyze_for_signal task -> LLM -> headline_update (same id)
```

`publish_headline` never awaits the LLM: the trading dispatcher only spawns one background task per headline, and
the two queues are independent. A headline from a source at or above `SQUAWK_FAST_LANE_MIN_RELIABILITY` is flagged
`fast_lane`, alerted to the webhooks right away, and later followed by a `headline_update` event carrying the signal
under the same headline id. `pipeline_ms` measures this path only. Signals are generated whether or not auto-trading is
enabled; the kill switch is a risk gate in `SignalManager` and still blocks execution.

## Polling lanes

Each source has a `tier`. `normal` sources poll every `poll_interval`. `fast` sources (official feeds, FinancialJuice,
investingLive) poll every `fast_interval`, floored at `SQUAWK_FAST_MIN_INTERVAL_SEC`. With `stagger=N` the source runs N
pollers offset by `interval/N`; they share the same ETag/Last-Modified validators, so most polls are cheap 304s and the
expected wait for a new item drops from `interval/2` to about `interval/(2N)` (the request rate to the host is
`N/interval`). Per poll the delay is `max(interval * 2^throttle, poll_interval if throttled)`, doubled per consecutive failure
(capped at 900 s), jittered by +/-10%, and never shorter than the server's `Retry-After`. An HTTP 429 raises the source's
`throttle_level` (up to 4); ten successful polls lower it again.

These intervals are conservative starting points and have **not** been checked against each publisher's terms.
Measurements made while building this: FinancialJuice answered a plain request with HTTP 429 and a Cloudflare "access
denied" page (`Retry-After: 24`), and investingLive sends `Cache-Control: public, s-maxage=300`, so its CDN can serve a
copy up to five minutes old no matter how fast we poll. Use `GET /api/latency` to see what each source actually delivers
and `SQUAWK_FAST_TIER=0` or `SQUAWK_DISABLED_SOURCES` to back off.

## Latency instrumentation

Being first matters, so the system measures how fast it actually is, per headline and per source.

| Field | Definition |
|---|---|
| `first_seen_ms` | Epoch ms when the HTTP response carrying the item arrived (not when parsing finished). |
| `detect_lag_ms` | `first_seen - published`. Only set when the feed's published time is trustworthy: present, not exactly midnight UTC (date-only), not in the future beyond 2 minutes, and not older than `SQUAWK_LATENCY_MAX_LAG_SEC`. It includes the source's own publishing delay, CDN caching and our poll interval, so it is not purely "our" latency. Published times have 1 s resolution. |
| `stamps` | `ingested` (item accepted) -> `classified` (keyword filter done) -> `deduped` -> `broadcast` (handed to the WebSocket fan-out) -> `signalled` (first signal: DATA_RELEASE, LLM or rules fallback). |
| `pipeline_ms` | `broadcast - first_seen`. The LLM is never part of it. |

`GET /api/latency` reports, per source: median and p90 `detect_lag_ms`, the number of stories it reported, and the
**first-to-report rate**: among stories reported by at least two sources (a story is one dedup cluster), how often this
source reported first, ranked by published time where trustworthy and otherwise by first-seen time
(`first_seen_first_rate` ranks by first-seen only, which is what matters for how fast *we* learn). Single-source
stories are not counted, sources with fewer than 10 samples are flagged `low_sample`, and first-poll backlog items are
excluded. Items that no keyword filter category accepts never enter dedup, so they are not in these statistics.

The hot path only touches in-memory structures. A background flusher writes dirty rows to `headline_latency` and
`story_reports` every 2 s and once more on shutdown; the last 24 h are reloaded at startup. Timestamps are wall-clock
(`time.time()`), so a clock step can distort individual samples; medians and p90s are robust to that.

## Risk gates (in order)

`SignalManager.process_signal` runs every LLM or rules signal through these gates. The first failure
rejects the signal and increments a counter exposed in `/api/trading/status`.

1. Master kill switch (`/api/trading/toggle`)
2. Direction must be `LONG` or `SHORT`
3. Confidence at least `MIN_CONFIDENCE`
4. Daily loss limit: realised P&L today must be above `-min(MAX_DAILY_LOSS_USD, MAX_DAILY_LOSS_PCT of the day's starting equity)`
5. Daily trade count below `MAX_DAILY_TRADES`
6. Open positions below `MAX_OPEN_POSITIONS`
7. Not already in this instrument
8. Per-instrument trade cooldown
9. Per-instrument signal throttle (300 s) so twenty headlines about one story become one trade
10. Global cooldown after a losing trade
11. No opposite-direction signal on the same instrument within `CONFLICTING_SIGNAL_WINDOW_SEC`
12. Instrument must exist in `INSTRUMENT_CONFIG`

Approved signals are sized by confidence tier (`POSITION_SIZE_TIERS`), given a stop and target from the
instrument's `stop_loss_pct` and `DEFAULT_TAKE_PROFIT_RATIO` (scaled by the signal's magnitude), and
pushed to the execution queue.

### Restart safety

The daily P&L and trade count live in the `risk_state` table, keyed by UTC date. They are written
after every open and close and restored at startup, so restarting the process does not reset the
circuit breaker. The day rolls over at 00:00 UTC. Open positions themselves are not restored by the
paper executor; the Binance executor reconciles with the exchange at startup (below).

## LLM degradation

```
provider healthy  ->  LLM signal                      signal_source = "llm"
provider down     ->  rules_signal(...)               signal_source = "rules_fallback"
                      confidence <= RULES_FALLBACK_MAX_CONFIDENCE (0.70 < MIN_CONFIDENCE 0.75)
                      -> shown in the UI and alerts, not traded
```

While the provider is down, health is re-probed at most every `LLM_REPROBE_SEC` (15 s), so a dead
endpoint is not hammered once per headline. Fallback signals are never cached, so the LLM takes over
as soon as it is back. Raise `RULES_FALLBACK_MAX_CONFIDENCE` to or above `MIN_CONFIDENCE` only if you
want the deterministic rules to trade unattended; `squawkbox doctor` warns when you do.

## Execution

| Executor | Selected by | Behaviour |
|---|---|---|
| `PaperExecutor` | `EXECUTOR=paper` (default), or `EXECUTOR=binance` without API keys | Fills at the live price, tracks P&L, trailing stop, max duration. No exchange involved. |
| `BinanceExecutor` (testnet) | `EXECUTOR=binance` + keys | ccxt sandbox mode on Binance USD-M futures. |
| `BinanceExecutor` (live) | `EXECUTOR=binance` **and** `BINANCE_LIVE_CONFIRM=I_UNDERSTAND_THE_RISK` | Same code, real funds. |

`BinanceExecutor` guarantees:

* every exit is a **reduce-only** order, so it can never open or flip a position;
* every entry is followed by an exchange-side `STOP_MARKET` (reduce-only, mark-price trigger) and a
  `TAKE_PROFIT_MARKET`; if the stop cannot be placed the position is flattened immediately;
* order size honours the market's amount precision, minimum amount and minimum notional, and an order
  that violates them is rejected locally;
* the software monitor is a backstop for stops, targets and maximum duration, and a trailing stop
  moves the exchange stop (new order first, then cancel the old one);
* at startup it loads markets, reads the balance, **adopts** existing exchange positions (placing a
  stop if none exists) and closes stale `OPEN` rows in the trades table;
* no exception escapes `execute_signal`, `close_position`, `close_all` or `update_prices`.

Only BTC and ETH are mapped to Binance futures symbols; other instruments are skipped with a warning.

## Alerts

`notifier.py` is a side channel. `notify_signal` / `notify_trade` are synchronous, O(1) and swallow
every error: they append to a bounded deque (the oldest alert is dropped when full). A background worker
formats messages per channel, applies a per-channel token bucket, and posts with retries and
exponential backoff (honouring `Retry-After` on HTTP 429). Webhook URLs and the bot token never appear
in logs.

## Backtesting without a second implementation

The backtester imports the production `filters`, `rules_signal`, `SignalManager` and the
`compute_sl_tp` / `ratchet_trailing_stop` helpers. The only things it replaces are the clock (simulated
time), persistence (off) and the fill model (bar-by-bar with fees and slippage). A change to a risk
gate therefore changes live behaviour and backtest behaviour together.

## Process model

One asyncio event loop hosts everything. `server.py`'s lifespan handler starts the dispatcher,
confirmation dispatcher, RSS ingester, price feed, trading dispatcher, execution loop, price monitor,
notifier and optionally the Telegram ingester, and cancels them on shutdown before closing the LLM
session, price feed, executor and database.
