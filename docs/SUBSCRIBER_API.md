# Subscriber API

Key-authenticated access to the signal cards for people and systems that do not use the dashboard: polling, a live
Server-Sent Events stream and signed webhooks. Cards are described in [ARCHITECTURE.md](ARCHITECTURE.md#signal-cards); how they
performed is at `GET /api/track-record` (a dashboard route: open on localhost, key-protected once `SQUAWK_API_KEY` is set).

Nothing here is investment advice or a promise about accuracy, latency or availability. Cards are rule-of-thumb and model
estimates; read the track record and its sample sizes before relying on them.

## Operating keys

```
squawkbox keys create --name "Acme Fund" --plan pro [--rate-limit 200] [--categories FED_SPEAK,DATA_RELEASE] [--assets DXY,GOLD]
squawkbox keys list [--json]
squawkbox keys revoke KEY_ID
squawkbox keys webhook KEY_ID --url https://hooks.example.com/squawk [--min-confidence 0.7] [--categories A,B] [--assets A,B] [--watchlist AAPL,NVDA] [--rotate-secret]
squawkbox keys webhook KEY_ID --off
squawkbox keys plans
```

* A key looks like `sqb_<8 hex>_<secret>`. **The plaintext is printed once by `create`.** Only `sha256(secret)` is stored, the key
  is never logged, lookup is by the public id and the comparison is constant time (an unknown id is compared against a dummy
  hash). Revoking takes effect on the next request and ends open streams at their next keepalive.
* Plans (`squawkbox keys plans`) set the default rate limit, entitlement, concurrent streams and whether webhooks are
  included. They are examples, not prices; `--rate-limit`, `--categories` and `--assets` override them per key.

| Plan | Requests/min | Streams | Webhooks | Categories | Assets |
|---|---|---|---|---|---|
| `basic` | 30 | 1 | no | `DATA_RELEASE`, `FED_SPEAK`, `MACRO_DATA`, `CENTRAL_BANKS` | ES, NQ, SPY, US2Y, US10Y, DXY, GOLD, OIL |
| `pro` | 120 | 3 | yes | all | all |
| `internal` | 600 | 10 | yes | all | all |

* **Entitlement.** A card whose category is not entitled is never delivered. For an asset entitlement the legs the key may not
  see are removed from the card, and a card with no entitled leg is not delivered. The same rule applies to polling, SSE and
  webhooks, and to `card_update` events.
* The webhook signing secret must be readable to sign requests, so it is stored as is in the `api_keys` table: protect the
  database file accordingly.

## Authentication, errors and rate limits

Send `Authorization: Bearer <key>` (or `X-API-Key: <key>`).

| Status | Meaning |
|---|---|
| 401 | Missing, malformed, unknown, wrong or revoked key (`WWW-Authenticate: Bearer`). The response never echoes the key. |
| 403 | The plan does not include this (webhooks). |
| 422 | Bad parameter (`since`, `min_confidence`, webhook URL ...). |
| 429 | Rate limit, too many requests with an invalid key from your address (20 per minute; a valid key is never blocked by them), or too many concurrent streams. `Retry-After` is set. |

Every authenticated response carries `X-RateLimit-Limit` and `X-RateLimit-Remaining`. The limit is a token bucket of the
per-minute rate per key, refilled continuously; opening a stream costs one request.

## `GET /api/v1/me`

Your key id, plan, rate limit, entitlement and webhook (url and filters; never a secret).

## `GET /api/v1/cards`: polling

Parameters: `since` (cursor), `limit` (1-200, default 100), and the filters `min_confidence`, `categories`, `assets`,
`watchlist` (comma lists).

```
GET /api/v1/cards?since=0&limit=100
{"cursor": 1842, "has_more": false, "events": [
  {"seq": 1841, "type": "card",        "ts_ms": 1800000000123.4, "card": { ...card... }},
  {"seq": 1842, "type": "card_update", "ts_ms": 1800000300456.7, "card": { ...same card, status "invalidated"... }}]}
```

* The **cursor** is the event sequence number. Store the returned `cursor` and send it as `since` next time; events come oldest
  first, exactly once. The cursor advances past events you are not entitled to or that your filters hide, so you never rescan
  them. `has_more: true` means call again immediately.
* `since=latest` returns no events and the current cursor (start from now). Without `since` you get the most recent events (the
  last 500 are scanned).
* `card` is a new card; `card_update` is a change to a card you may already have: new `conflicts`, `challenges`, or
  `status: "invalidated"` with `invalidated_by`. Treat an invalidation as "this call is withdrawn".
* The card fields are listed below.

## `GET /api/v1/stream`: Server-Sent Events

```
curl -N -H "Authorization: Bearer $KEY" https://host/api/v1/stream
retry: 3000

id: 1841
event: card
data: {"seq":1841,"type":"card","ts_ms":...,"card":{...}}

: ping
```

* `id` is the same cursor as polling. Browsers' `EventSource` and most SSE clients send it back as `Last-Event-ID` on reconnect;
  you may also pass `?last_event_id=`. Everything after it is **replayed first** (up to `SQUAWK_SSE_REPLAY_MAX`, default
  1000; a longer backlog sends `event: gap` with the skipped range, then the newest), then events arrive live. A new
  connection without an id starts from now.
* `: ping` comments arrive every `SQUAWK_SSE_KEEPALIVE_SEC` (15 s). A client too slow to keep up gets `event: overflow` and the
  stream closes; reconnect with `Last-Event-ID` and nothing is lost.
* The same filters as polling are accepted as query parameters. `EventSource` cannot set headers, so use a client that can
  (curl, `fetch` streaming, `eventsource` libraries with headers); keys are never accepted in the URL, because URLs end up in logs.
* A plan allows a fixed number of concurrent streams (429 beyond that).

## Webhooks

Configure with `squawkbox keys webhook` or `PUT /api/v1/webhook`:

```
PUT /api/v1/webhook
{"url": "https://hooks.example.com/squawk", "min_confidence": 0.7, "categories": ["FED_SPEAK", "DATA_RELEASE"],
 "assets": ["DXY", "US10Y"], "watchlist": ["AAPL", "Federal Reserve"], "rotate_secret": false}
-> {"url": "...", "filters": {...}, "secret": "whsec_..."}     # the secret appears once, when it is generated
```

* **Filters** (all optional, all must pass): minimum confidence; categories; assets (any leg); watchlist (any term: a ticker
  such as `AAPL` or `$AAPL` matching a `TICKER:AAPL` leg, or a name that appears as whole words in the headline or thesis).
  A filter the request leaves out keeps its current value (including the watchlist set with `PUT /api/v1/watchlist`); send an empty
  value (`"categories": []`) to clear one. They apply on top of the key's entitlement. `GET /api/v1/webhook` shows the filters and the last deliveries.
* **URL rules.** `https` only, no credentials in the URL, and only globally routable addresses: private, loopback, link-local,
  carrier-grade NAT (`100.64.0.0/10`), IPv4-mapped/6to4/NAT64 forms of those, multicast and reserved ranges are refused. The URL is
  checked again at every delivery, and the name is resolved once per connection: every address must be public and the connection goes to
  that validated address (the `Host` header and TLS name stay the URL's), so DNS rebinding cannot redirect it. Redirects are not followed.
  `SQUAWK_WEBHOOK_ALLOW_INSECURE=1` relaxes this for development.
* **Delivery.** `POST` of JSON `{"id": <seq>, "type": "card"|"card_update", "ts_ms": ..., "card": {...}}` with headers

  | Header | Content |
  |---|---|
  | `X-Squawk-Signature` | `v1=` + hex HMAC-SHA256 of `"<timestamp>.<raw body>"` keyed with your secret |
  | `X-Squawk-Timestamp` | Unix seconds, fresh on every attempt |
  | `X-Squawk-Event` / `X-Squawk-Event-Id` | `card` or `card_update` / the sequence number |
  | `X-Squawk-Delivery` | Unique per event, **identical across retries**: deduplicate on it |

  Verify on your side:

  ```python
  import hmac, hashlib, time
  def verify(secret, timestamp, raw_body, header, tolerance=300):
      if abs(time.time() - int(timestamp)) > tolerance:
          return False                                   # stale: possible replay
      expected = "v1=" + hmac.new(secret.encode(), f"{timestamp}.".encode() + raw_body, hashlib.sha256).hexdigest()
      return hmac.compare_digest(expected, header)
  ```
* **Retries.** Network errors, 5xx, 408 and 429 are retried with exponential backoff (1 s, 2 s, 4 s ... capped at 60 s, or the
  `Retry-After` you send if longer), up to `SQUAWK_WEBHOOK_MAX_ATTEMPTS` (5). Any other 4xx ends the delivery. Respond 2xx
  quickly and process asynchronously (timeout `SQUAWK_WEBHOOK_TIMEOUT_SEC`, 10 s).
* **Ordering.** One worker per subscriber delivers in order, so a slow endpoint only delays itself; if it is down long enough
  for 200 events to queue, the oldest are dropped. Use polling with your cursor to fill any gap.
* **Plans.** Plans without webhooks (`basic`) cannot configure one (403) and are never delivered to.

## `GET` / `PUT /api/v1/watchlist`

```
PUT /api/v1/watchlist     {"terms": ["AAPL", "$NVDA", "Federal Reserve", "AI chips"]}      -> {"terms": [...]}
```

Your terms are a private **filter** on what is delivered to you: they apply to your webhook, and to polling and streams when you pass
`watchlist=`. They are never shared: they do not change priority, what the model analyses, which cards exist, or what other subscribers see
(the operator's own watchlist is a separate file). A term matches a ticker leg (`AAPL` or `$AAPL`) or appears as whole words in a card's
headline or thesis, case-insensitively. Terms must be 2-60 characters (under 3 characters only an upper-case ticker such as `GS`), may not
be a stopword (`the`, `and`, `of`, ...), and a key holds at most 100; a bad term makes the request fail with 422.

## The card

| Field | Meaning |
|---|---|
| `id`, `seq`, `created_ms`, `created_at` | Identity; `seq` is the latest event for the card; `created_ms` is when we first saw the story |
| `headline`, `url`, `category` | The headline; category is a filter category or `DATA_RELEASE` |
| `origin`, `signal_source` | `data_release` (surprise engine), `llm`, `rules` (playbook), `filing`, `watchlist` |
| `assets[]` | `{asset, label, kind, direction UP/DOWN/WATCH, conviction core/regime-dependent/model, priced}`; `UP` for a yield means the yield rises |
| `thesis`, `horizon` | One-line why; `immediate`, `intraday` or `swing` |
| `confidence` | 0-1 heuristic or model estimate. **Not a measured hit rate.** |
| `source`, `source_label`, `source_reliability`, `confirmations`, `confirmation_sources` | Who reported it and how many independent sources did |
| `invalidation` | `{text, window_min, expires_ms}`: what would make the call wrong, and until when a retraction invalidates it |
| `conflicts[]`, `challenges[]` | Recent opposing cards on the same asset (only assets your key is entitled to); weaker-source contradictions |
| `status`, `invalidated_at`, `invalidated_by` | `active` or `invalidated`, with the headline that retracted or contradicted it |
| `extra` | Release cards: the parsed release. Filing cards: the 8-K items, severity and lean. The rules engine's `playbook` ids (the field is always `null`), the operator's `watchlist_hits` and any other internals are removed, as is "your watchlist" wording. |

## Exposing the server publicly

The dashboard routes (`/api/cards`, `/api/briefing`, `/api/track-record`, `/ws`, ...) are the operator's own view. Before the server is reachable
from anywhere other than this machine, either set `SQUAWK_API_KEY` (every dashboard read route and `/ws` then require it) or, better, publish
only `/api/v1` through the reverse proxy and keep everything else private. An nginx allowlist:

```nginx
location /api/v1/ {
    proxy_pass http://127.0.0.1:8000;
    proxy_buffering off;            # keeps the SSE stream live
    proxy_read_timeout 1h;
}
location / { return 404; }          # dashboard, /ws and the other /api routes stay private
```
