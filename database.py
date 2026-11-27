# database.py
"""
SQLite persistence layer for the trading system.
Stores signals, trades, and daily performance for analysis and backtesting.
Uses aiosqlite for non-blocking async operations.
"""

import aiosqlite
import json
import logging
from datetime import date
from typing import Optional, List

import trading_config as cfg

logger = logging.getLogger("squawkbox.database")


class TradingDatabase:
    """Async SQLite database for trading data persistence."""

    def __init__(self, db_path: str = None):
        self.db_path = db_path or cfg.DB_PATH
        self._db: Optional[aiosqlite.Connection] = None

    async def connect(self):
        """Initialize DB connection and create tables."""
        self._db = await aiosqlite.connect(self.db_path)
        self._db.row_factory = aiosqlite.Row
        await self._db.execute("PRAGMA journal_mode=WAL")
        await self._db.execute("PRAGMA synchronous=NORMAL")
        await self._create_tables()
        logger.info(f"Trading DB connected: {self.db_path}")

    async def close(self):
        if self._db:
            await self._db.close()

    async def _create_tables(self):
        await self._db.executescript("""
            CREATE TABLE IF NOT EXISTS signals (
                id TEXT PRIMARY KEY,
                timestamp TEXT NOT NULL,
                headline_id TEXT,
                headline_text TEXT,
                source TEXT,
                category TEXT,
                direction TEXT NOT NULL,
                instrument TEXT NOT NULL,
                confidence REAL NOT NULL,
                urgency TEXT,
                magnitude TEXT,
                reasoning TEXT,
                was_traded INTEGER DEFAULT 0,
                signal_source TEXT DEFAULT 'llm',
                created_at TEXT DEFAULT (datetime('now'))
            );

            CREATE TABLE IF NOT EXISTS trades (
                id TEXT PRIMARY KEY,
                signal_id TEXT,
                instrument TEXT NOT NULL,
                symbol TEXT NOT NULL,
                direction TEXT NOT NULL,
                entry_price REAL,
                exit_price REAL,
                quantity REAL,
                position_usd REAL,
                stop_loss REAL,
                take_profit REAL,
                status TEXT DEFAULT 'OPEN',
                pnl REAL DEFAULT 0.0,
                pnl_pct REAL DEFAULT 0.0,
                opened_at TEXT DEFAULT (datetime('now')),
                closed_at TEXT,
                close_reason TEXT,
                headline_text TEXT,
                FOREIGN KEY (signal_id) REFERENCES signals(id)
            );

            CREATE TABLE IF NOT EXISTS daily_stats (
                date TEXT PRIMARY KEY,
                starting_equity REAL,
                ending_equity REAL,
                total_pnl REAL DEFAULT 0.0,
                num_trades INTEGER DEFAULT 0,
                num_wins INTEGER DEFAULT 0,
                num_losses INTEGER DEFAULT 0,
                largest_win REAL DEFAULT 0.0,
                largest_loss REAL DEFAULT 0.0,
                signals_generated INTEGER DEFAULT 0,
                signals_traded INTEGER DEFAULT 0
            );

            CREATE TABLE IF NOT EXISTS risk_state (
                day TEXT PRIMARY KEY,            -- UTC date (YYYY-MM-DD)
                daily_pnl REAL NOT NULL DEFAULT 0.0,
                trade_count INTEGER NOT NULL DEFAULT 0,
                start_equity REAL,
                updated_at TEXT DEFAULT (datetime('now'))
            );

            CREATE TABLE IF NOT EXISTS equity_snapshots (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp TEXT DEFAULT (datetime('now')),
                equity REAL NOT NULL,
                unrealized_pnl REAL DEFAULT 0.0,
                open_positions INTEGER DEFAULT 0
            );

            CREATE TABLE IF NOT EXISTS headline_latency (
                headline_id TEXT PRIMARY KEY,
                source_id TEXT NOT NULL,
                category TEXT,
                priority INTEGER,
                title TEXT,
                first_seen_ms REAL NOT NULL,
                published_ms REAL,
                detect_lag_ms INTEGER,
                stamps TEXT,                  -- JSON {stage: epoch ms}
                pipeline_ms REAL,
                signal_ms REAL
            );

            CREATE TABLE IF NOT EXISTS story_reports (
                story_id TEXT NOT NULL,
                source_id TEXT NOT NULL,
                first_seen_ms REAL NOT NULL,
                published_ms REAL,
                detect_lag_ms INTEGER,
                PRIMARY KEY (story_id, source_id)
            );

            CREATE TABLE IF NOT EXISTS data_releases (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp TEXT NOT NULL,
                headline_id TEXT,
                source TEXT,
                indicator TEXT NOT NULL,
                country TEXT,
                period TEXT,
                actual REAL, forecast REAL, previous REAL,
                surprise REAL, z REAL,
                magnitude TEXT, bias TEXT,
                line TEXT,
                payload TEXT                  -- full JSON of the DATA_RELEASE signal
            );
            CREATE INDEX IF NOT EXISTS idx_releases_ts ON data_releases(timestamp);

            CREATE TABLE IF NOT EXISTS cards (
                id TEXT PRIMARY KEY,
                created_ms REAL NOT NULL,
                headline_id TEXT,
                category TEXT,
                origin TEXT,
                source TEXT,
                confidence REAL,
                status TEXT DEFAULT 'active',
                last_seq INTEGER,
                payload TEXT NOT NULL         -- full JSON of the card (latest state)
            );
            CREATE INDEX IF NOT EXISTS idx_cards_created ON cards(created_ms);
            CREATE INDEX IF NOT EXISTS idx_cards_headline ON cards(headline_id);

            CREATE TABLE IF NOT EXISTS card_events (
                seq INTEGER PRIMARY KEY AUTOINCREMENT,   -- the cursor for /api/v1/cards and SSE Last-Event-ID
                card_id TEXT NOT NULL,
                type TEXT NOT NULL,                      -- card | card_update
                ts_ms REAL NOT NULL,
                payload TEXT NOT NULL                    -- the card as it was when the event happened
            );
            CREATE INDEX IF NOT EXISTS idx_card_events_card ON card_events(card_id);

            CREATE TABLE IF NOT EXISTS track_legs (
                card_id TEXT NOT NULL,
                asset TEXT NOT NULL,
                direction TEXT NOT NULL,
                signal_ms REAL NOT NULL,          -- the instant the reference price is taken at (the card's publish time)
                first_seen_ms REAL,               -- when the story first arrived (card created_ms); signal_ms - first_seen_ms is our delay
                category TEXT, source TEXT, origin TEXT, confidence REAL, conviction TEXT,
                status TEXT NOT NULL,             -- pending | done | failed | unpriced | untracked
                reason TEXT,
                ref_price REAL, ref_bar_end_ms REAL,
                PRIMARY KEY (card_id, asset)
            );
            CREATE INDEX IF NOT EXISTS idx_track_legs_status ON track_legs(status);
            CREATE INDEX IF NOT EXISTS idx_track_legs_signal ON track_legs(signal_ms);

            CREATE TABLE IF NOT EXISTS track_returns (
                card_id TEXT NOT NULL,
                asset TEXT NOT NULL,
                horizon_min INTEGER NOT NULL,
                target_ms REAL NOT NULL,
                status TEXT NOT NULL,             -- pending | ok | stale | unavailable
                price REAL, bar_end_ms REAL,
                ret_pct REAL,                     -- return in the signalled direction, percent
                PRIMARY KEY (card_id, asset, horizon_min)
            );

            CREATE TABLE IF NOT EXISTS kv_cache (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL,
                saved_at REAL NOT NULL        -- epoch seconds
            );

            CREATE INDEX IF NOT EXISTS idx_latency_seen ON headline_latency(first_seen_ms);
            CREATE INDEX IF NOT EXISTS idx_reports_seen ON story_reports(first_seen_ms);
            CREATE INDEX IF NOT EXISTS idx_signals_timestamp ON signals(timestamp);
            CREATE INDEX IF NOT EXISTS idx_trades_status ON trades(status);
            CREATE INDEX IF NOT EXISTS idx_trades_instrument ON trades(instrument);
            CREATE INDEX IF NOT EXISTS idx_equity_ts ON equity_snapshots(timestamp);
        """)
        await self._migrate()
        await self._db.commit()

    async def _migrate(self):
        """Additive migrations for databases created by older versions."""
        cursor = await self._db.execute("PRAGMA table_info(signals)")
        columns = {row[1] for row in await cursor.fetchall()}
        if "signal_source" not in columns:
            await self._db.execute("ALTER TABLE signals ADD COLUMN signal_source TEXT DEFAULT 'llm'")
        cursor = await self._db.execute("PRAGMA table_info(track_legs)")
        if "first_seen_ms" not in {row[1] for row in await cursor.fetchall()}:
            await self._db.execute("ALTER TABLE track_legs ADD COLUMN first_seen_ms REAL")

    # ─── Signal cards ─────────────────────────────────────────

    async def save_card_event(self, card: dict, event_type: str, ts_ms: float) -> int:
        """Upsert the card's latest state and append an event with a snapshot. Returns the event seq."""
        payload = json.dumps(card, separators=(",", ":"))
        cur = await self._db.execute(
            "INSERT INTO card_events (card_id, type, ts_ms, payload) VALUES (?, ?, ?, ?)",
            (card["id"], event_type, ts_ms, payload))
        seq = cur.lastrowid
        card["seq"] = seq
        payload = json.dumps(card, separators=(",", ":"))
        await self._db.execute("""
            INSERT INTO cards (id, created_ms, headline_id, category, origin, source, confidence, status, last_seq, payload)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET status=excluded.status, last_seq=excluded.last_seq,
                confidence=excluded.confidence, payload=excluded.payload
        """, (card["id"], card["created_ms"], card.get("headline_id"), card.get("category"), card.get("origin"),
              card.get("source"), card.get("confidence"), card.get("status", "active"), seq, payload))
        await self._db.commit()
        return seq

    async def get_card(self, card_id: str) -> Optional[dict]:
        cur = await self._db.execute("SELECT payload FROM cards WHERE id = ?", (card_id,))
        row = await cur.fetchone()
        return json.loads(row[0]) if row else None

    async def get_cards(self, limit: int = 100, since_ms: Optional[float] = None,
                        before_ms: Optional[float] = None) -> List[dict]:
        """Latest state of cards, newest first."""
        sql, args = "SELECT payload FROM cards WHERE 1=1", []
        if since_ms is not None:
            sql += " AND created_ms >= ?"
            args.append(since_ms)
        if before_ms is not None:
            sql += " AND created_ms < ?"
            args.append(before_ms)
        sql += " ORDER BY created_ms DESC LIMIT ?"
        args.append(limit)
        cur = await self._db.execute(sql, args)
        return [json.loads(r[0]) for r in await cur.fetchall()]

    async def get_card_events(self, since_seq: int = 0, limit: int = 200) -> List[dict]:
        """Events with seq > since_seq, oldest first: {seq, type, ts_ms, card}."""
        cur = await self._db.execute(
            "SELECT seq, type, ts_ms, payload FROM card_events WHERE seq > ? ORDER BY seq ASC LIMIT ?",
            (since_seq, limit))
        return [{"seq": r[0], "type": r[1], "ts_ms": r[2], "card": json.loads(r[3])} for r in await cur.fetchall()]

    async def max_card_seq(self) -> int:
        cur = await self._db.execute("SELECT COALESCE(MAX(seq), 0) FROM card_events")
        return int((await cur.fetchone())[0])

    # ─── Track record ─────────────────────────────────────────

    async def track_register(self, legs: List[dict], horizons: List[int]) -> None:
        """Insert legs (idempotent). Priced legs also get one pending row per horizon."""
        for leg in legs:
            cur = await self._db.execute("""
                INSERT OR IGNORE INTO track_legs
                (card_id, asset, direction, signal_ms, first_seen_ms, category, source, origin, confidence, conviction, status, reason)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (leg["card_id"], leg["asset"], leg["direction"], leg["signal_ms"], leg.get("first_seen_ms"), leg.get("category"),
                  leg.get("source"), leg.get("origin"), leg.get("confidence"), leg.get("conviction"),
                  leg["status"], leg.get("reason")))
            if leg["status"] == "pending" and cur.rowcount:
                await self._db.executemany(
                    "INSERT OR IGNORE INTO track_returns (card_id, asset, horizon_min, target_ms, status) "
                    "VALUES (?, ?, ?, ?, 'pending')",
                    [(leg["card_id"], leg["asset"], h, leg["signal_ms"] + h * 60_000.0) for h in horizons])
        await self._db.commit()

    async def track_pending(self, limit: int = 500) -> List[dict]:
        """Pending legs with their pending horizon rows, oldest first."""
        cur = await self._db.execute(
            "SELECT * FROM track_legs WHERE status = 'pending' ORDER BY signal_ms ASC LIMIT ?", (limit,))
        legs = [dict(r) for r in await cur.fetchall()]
        for leg in legs:
            cur = await self._db.execute(
                "SELECT horizon_min, target_ms FROM track_returns WHERE card_id = ? AND asset = ? AND status = 'pending' "
                "ORDER BY horizon_min", (leg["card_id"], leg["asset"]))
            leg["pending"] = [(r[0], r[1]) for r in await cur.fetchall()]
        return legs

    async def track_save_reference(self, card_id: str, asset: str, price: float, bar_end_ms: float) -> None:
        await self._db.execute("UPDATE track_legs SET ref_price = ?, ref_bar_end_ms = ? WHERE card_id = ? AND asset = ?",
                               (price, bar_end_ms, card_id, asset))
        await self._db.commit()

    async def track_save_return(self, card_id: str, asset: str, horizon_min: int, status: str,
                                price: Optional[float] = None, bar_end_ms: Optional[float] = None,
                                ret_pct: Optional[float] = None) -> None:
        await self._db.execute(
            "UPDATE track_returns SET status = ?, price = ?, bar_end_ms = ?, ret_pct = ? "
            "WHERE card_id = ? AND asset = ? AND horizon_min = ?",
            (status, price, bar_end_ms, ret_pct, card_id, asset, horizon_min))
        await self._db.commit()

    async def track_finish_leg(self, card_id: str, asset: str, status: str, reason: Optional[str] = None) -> None:
        await self._db.execute("UPDATE track_legs SET status = ?, reason = ? WHERE card_id = ? AND asset = ?",
                               (status, reason, card_id, asset))
        if status == "failed":
            await self._db.execute(
                "UPDATE track_returns SET status = 'unavailable' WHERE card_id = ? AND asset = ? AND status = 'pending'",
                (card_id, asset))
        await self._db.commit()

    async def track_sample_rows(self, since_ms: Optional[float] = None, include_invalidated: bool = True,
                                until_ms: Optional[float] = None) -> List[dict]:
        """One row per resolved (card, asset, horizon) return, joined with the card's grouping fields.
        `since_ms` / `until_ms` bound the cards' signal time: [since, until)."""
        sql = """
            SELECT r.card_id, r.asset, r.horizon_min, r.ret_pct, l.category, l.source, l.origin, l.confidence,
                   l.conviction, l.direction, l.signal_ms, l.first_seen_ms, c.status AS card_status
            FROM track_returns r
            JOIN track_legs l ON l.card_id = r.card_id AND l.asset = r.asset
            LEFT JOIN cards c ON c.id = r.card_id
            WHERE r.status = 'ok'"""
        args: list = []
        if since_ms is not None:
            sql += " AND l.signal_ms >= ?"
            args.append(since_ms)
        if until_ms is not None:
            sql += " AND l.signal_ms < ?"
            args.append(until_ms)
        if not include_invalidated:
            sql += " AND COALESCE(c.status, 'active') != 'invalidated'"
        cur = await self._db.execute(sql, args)
        return [dict(r) for r in await cur.fetchall()]

    async def track_coverage(self, since_ms: Optional[float] = None, until_ms: Optional[float] = None) -> dict:
        conds, args = [], []
        if since_ms is not None:
            conds.append("signal_ms >= ?")
            args.append(since_ms)
        if until_ms is not None:
            conds.append("signal_ms < ?")
            args.append(until_ms)
        where = (" WHERE " + " AND ".join(conds)) if conds else ""
        cur = await self._db.execute(f"SELECT status, COUNT(*) FROM track_legs{where} GROUP BY status", args)
        by_status = {r[0]: r[1] for r in await cur.fetchall()}
        cur = await self._db.execute(f"SELECT COUNT(DISTINCT card_id) FROM track_legs{where}", args)
        cards = (await cur.fetchone())[0]
        extra = (" AND" if where else " WHERE") + " status = 'unpriced'"
        cur = await self._db.execute(f"SELECT asset, COUNT(*) FROM track_legs{where}{extra} GROUP BY asset", args)
        unpriced = {r[0]: r[1] for r in await cur.fetchall()}
        return {"cards": cards, "legs": by_status, "unpriced_assets": unpriced}

    # ─── Signals ──────────────────────────────────────────────

    async def insert_signal(self, signal: dict):
        """Store an LLM-generated signal."""
        await self._db.execute("""
            INSERT OR IGNORE INTO signals
            (id, timestamp, headline_id, headline_text, source, category,
             direction, instrument, confidence, urgency, magnitude, reasoning, was_traded, signal_source)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            signal['id'], signal['timestamp'], signal.get('headline_id'),
            signal.get('headline_text', ''), signal.get('source', ''),
            signal.get('category', ''), signal['direction'], signal['instrument'],
            signal['confidence'], signal.get('urgency', ''),
            signal.get('magnitude', ''), signal.get('reasoning', ''),
            signal.get('was_traded', 0), signal.get('signal_source', 'llm')
        ))
        await self._db.commit()

    async def get_recent_signals(self, limit: int = 50) -> List[dict]:
        cursor = await self._db.execute(
            "SELECT * FROM signals ORDER BY created_at DESC LIMIT ?", (limit,)
        )
        rows = await cursor.fetchall()
        return [dict(r) for r in rows]

    # ─── Trades ───────────────────────────────────────────────

    async def insert_trade(self, trade: dict):
        """Store a new trade."""
        await self._db.execute("""
            INSERT INTO trades
            (id, signal_id, instrument, symbol, direction, entry_price,
             quantity, position_usd, stop_loss, take_profit, status, headline_text)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            trade['id'], trade.get('signal_id'), trade['instrument'],
            trade['symbol'], trade['direction'], trade.get('entry_price'),
            trade.get('quantity'), trade.get('position_usd'),
            trade.get('stop_loss'), trade.get('take_profit'),
            trade.get('status', 'OPEN'), trade.get('headline_text', '')
        ))
        await self._db.commit()

    async def close_trade(self, trade_id: str, exit_price: float,
                          pnl: float, pnl_pct: float, reason: str):
        """Mark a trade as closed."""
        await self._db.execute("""
            UPDATE trades SET
                exit_price = ?, pnl = ?, pnl_pct = ?,
                status = 'CLOSED', closed_at = datetime('now'),
                close_reason = ?
            WHERE id = ?
        """, (exit_price, pnl, pnl_pct, reason, trade_id))
        await self._db.commit()

    async def get_open_trades(self) -> List[dict]:
        cursor = await self._db.execute(
            "SELECT * FROM trades WHERE status = 'OPEN' ORDER BY opened_at DESC"
        )
        rows = await cursor.fetchall()
        return [dict(r) for r in rows]

    async def get_trade_history(self, limit: int = 100) -> List[dict]:
        cursor = await self._db.execute(
            "SELECT * FROM trades ORDER BY opened_at DESC LIMIT ?", (limit,)
        )
        rows = await cursor.fetchall()
        return [dict(r) for r in rows]

    async def get_today_trades(self) -> List[dict]:
        today = date.today().isoformat()
        cursor = await self._db.execute(
            "SELECT * FROM trades WHERE opened_at >= ? ORDER BY opened_at DESC",
            (today,)
        )
        rows = await cursor.fetchall()
        return [dict(r) for r in rows]

    # ─── Daily Stats ──────────────────────────────────────────

    async def get_today_pnl(self) -> float:
        today = date.today().isoformat()
        cursor = await self._db.execute(
            "SELECT COALESCE(SUM(pnl), 0) as total FROM trades WHERE opened_at >= ? AND status = 'CLOSED'",
            (today,)
        )
        row = await cursor.fetchone()
        return row['total'] if row else 0.0

    async def get_today_trade_count(self) -> int:
        today = date.today().isoformat()
        cursor = await self._db.execute(
            "SELECT COUNT(*) as cnt FROM trades WHERE opened_at >= ?",
            (today,)
        )
        row = await cursor.fetchone()
        return row['cnt'] if row else 0

    async def update_daily_stats(self, equity: float):
        """Update or create today's daily stats row."""
        today = date.today().isoformat()
        today_trades = await self.get_today_trades()
        closed_today = [t for t in today_trades if t['status'] == 'CLOSED']

        wins = [t for t in closed_today if t['pnl'] > 0]
        losses = [t for t in closed_today if t['pnl'] < 0]

        await self._db.execute("""
            INSERT INTO daily_stats (date, starting_equity, ending_equity, total_pnl,
                num_trades, num_wins, num_losses, largest_win, largest_loss)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(date) DO UPDATE SET
                ending_equity = excluded.ending_equity,
                total_pnl = excluded.total_pnl,
                num_trades = excluded.num_trades,
                num_wins = excluded.num_wins,
                num_losses = excluded.num_losses,
                largest_win = excluded.largest_win,
                largest_loss = excluded.largest_loss
        """, (
            today, equity, equity,
            sum(t['pnl'] for t in closed_today),
            len(today_trades),
            len(wins), len(losses),
            max((t['pnl'] for t in wins), default=0.0),
            min((t['pnl'] for t in losses), default=0.0),
        ))
        await self._db.commit()

    # ─── Risk state (daily circuit breaker) ───────────────────

    async def get_risk_state(self, day: str) -> Optional[dict]:
        """Return the persisted daily risk counters for a UTC day, or None."""
        cursor = await self._db.execute(
            "SELECT day, daily_pnl, trade_count, start_equity FROM risk_state WHERE day = ?", (day,)
        )
        row = await cursor.fetchone()
        return dict(row) if row else None

    async def save_risk_state(self, day: str, daily_pnl: float, trade_count: int,
                              start_equity: Optional[float] = None):
        """Upsert the absolute daily risk counters for a UTC day."""
        await self._db.execute(
            """
            INSERT INTO risk_state (day, daily_pnl, trade_count, start_equity)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(day) DO UPDATE SET
                daily_pnl = excluded.daily_pnl,
                trade_count = excluded.trade_count,
                start_equity = COALESCE(risk_state.start_equity, excluded.start_equity),
                updated_at = datetime('now')
            """,
            (day, daily_pnl, trade_count, start_equity),
        )
        await self._db.commit()

    # ─── Equity Snapshots ─────────────────────────────────────

    async def snapshot_equity(self, equity: float, unrealized: float, open_count: int):
        await self._db.execute(
            "INSERT INTO equity_snapshots (equity, unrealized_pnl, open_positions) VALUES (?, ?, ?)",
            (equity, unrealized, open_count)
        )
        await self._db.commit()

    async def get_equity_history(self, limit: int = 500) -> List[dict]:
        cursor = await self._db.execute(
            "SELECT * FROM equity_snapshots ORDER BY timestamp DESC LIMIT ?", (limit,)
        )
        rows = await cursor.fetchall()
        return [dict(r) for r in rows]

    # ─── Performance Stats & Analytics ────────────────────────

    async def get_sentiment_distribution(self, limit: int = 100) -> dict:
        cursor = await self._db.execute(
            "SELECT direction, COUNT(*) as cnt FROM (SELECT direction FROM signals ORDER BY created_at DESC LIMIT ?) GROUP BY direction", (limit,)
        )
        rows = await cursor.fetchall()
        dist = {"BULLISH": 0, "BEARISH": 0, "NEUTRAL": 0}
        for row in rows:
            dir_val = (row['direction'] or 'NO_TRADE').upper()
            if dir_val == 'LONG':
                dist["BULLISH"] += row['cnt']
            elif dir_val == 'SHORT':
                dist["BEARISH"] += row['cnt']
            else:
                dist["NEUTRAL"] += row['cnt']
        return dist

    async def get_performance_stats(self) -> dict:
        """Calculate overall trading performance metrics."""
        cursor = await self._db.execute(
            "SELECT * FROM trades WHERE status = 'CLOSED'"
        )
        closed = [dict(r) for r in await cursor.fetchall()]

        if not closed:
            return {
                "total_trades": 0, "win_rate": 0, "total_pnl": 0,
                "avg_win": 0, "avg_loss": 0, "profit_factor": 0,
                "largest_win": 0, "largest_loss": 0, "avg_pnl": 0,
            }

        wins = [t for t in closed if t['pnl'] > 0]
        losses = [t for t in closed if t['pnl'] < 0]
        total_pnl = sum(t['pnl'] for t in closed)
        gross_profit = sum(t['pnl'] for t in wins) if wins else 0
        gross_loss = abs(sum(t['pnl'] for t in losses)) if losses else 0

        return {
            "total_trades": len(closed),
            "win_rate": round(len(wins) / len(closed) * 100, 1) if closed else 0,
            "total_pnl": round(total_pnl, 2),
            "avg_win": round(gross_profit / len(wins), 2) if wins else 0,
            "avg_loss": round(gross_loss / len(losses), 2) if losses else 0,
            "profit_factor": round(gross_profit / gross_loss, 2) if gross_loss > 0 else float('inf'),
            "largest_win": round(max((t['pnl'] for t in wins), default=0), 2),
            "largest_loss": round(min((t['pnl'] for t in losses), default=0), 2),
            "avg_pnl": round(total_pnl / len(closed), 2),
        }


    # ─── DATA_RELEASE signals (surprise.py) ───────────────────

    async def insert_release(self, release: dict, headline_id: Optional[str], source: str, timestamp: str):
        await self._db.execute("""
            INSERT INTO data_releases
            (timestamp, headline_id, source, indicator, country, period, actual, forecast, previous,
             surprise, z, magnitude, bias, line, payload)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (timestamp, headline_id, source, release["indicator"], release["country"], release.get("period"),
              release["actual"], release["forecast"], release.get("previous"), release["surprise"], release["z"],
              release["magnitude"], release["bias"], release["line"], json.dumps(release)))
        await self._db.commit()

    async def get_recent_releases(self, limit: int = 50) -> List[dict]:
        cur = await self._db.execute("SELECT * FROM data_releases ORDER BY id DESC LIMIT ?", (limit,))
        out = []
        for row in await cur.fetchall():
            d = dict(row)
            d["release"] = json.loads(d.pop("payload") or "{}")
            out.append(d)
        return out

    # ─── Small key/value cache (economic calendar) ────────────

    async def kv_get(self, key: str):
        """(saved_at epoch seconds, value) or None."""
        cur = await self._db.execute("SELECT saved_at, value FROM kv_cache WHERE key = ?", (key,))
        row = await cur.fetchone()
        return (row["saved_at"], row["value"]) if row else None

    async def kv_set(self, key: str, value: str, saved_at: float):
        await self._db.execute("INSERT OR REPLACE INTO kv_cache (key, value, saved_at) VALUES (?, ?, ?)",
                               (key, value, saved_at))
        await self._db.commit()

    # ─── Latency instrumentation ──────────────────────────────

    async def upsert_latency(self, records, reports):
        """Persist LatencyRecord / StoryReport rows (see latency.py)."""
        if records:
            await self._db.executemany("""
                INSERT OR REPLACE INTO headline_latency
                (headline_id, source_id, category, priority, title, first_seen_ms, published_ms,
                 detect_lag_ms, stamps, pipeline_ms, signal_ms)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, [(r.headline_id, r.source_id, r.category, r.priority, r.title, r.first_seen_ms,
                   r.published_ms, r.detect_lag_ms, json.dumps(r.stamps), r.pipeline_ms, r.signal_ms)
                  for r in records])
        if reports:
            await self._db.executemany("""
                INSERT OR REPLACE INTO story_reports
                (story_id, source_id, first_seen_ms, published_ms, detect_lag_ms)
                VALUES (?, ?, ?, ?, ?)
            """, [(r.story_id, r.source_id, r.first_seen_ms, r.published_ms, r.detect_lag_ms)
                  for r in reports])
        await self._db.commit()

    async def load_latency(self, since_ms: float):
        """Rows first seen at or after `since_ms`, as (records, reports)."""
        from latency import LatencyRecord, StoryReport
        cur = await self._db.execute("SELECT * FROM headline_latency WHERE first_seen_ms >= ?", (since_ms,))
        records = []
        for row in await cur.fetchall():
            records.append(LatencyRecord(
                headline_id=row["headline_id"], source_id=row["source_id"], category=row["category"] or "",
                priority=row["priority"] or 0, title=row["title"] or "", first_seen_ms=row["first_seen_ms"],
                published_ms=row["published_ms"], detect_lag_ms=row["detect_lag_ms"],
                stamps=json.loads(row["stamps"] or "{}"), pipeline_ms=row["pipeline_ms"],
                signal_ms=row["signal_ms"]))
        cur = await self._db.execute("SELECT * FROM story_reports WHERE first_seen_ms >= ?", (since_ms,))
        reports = [StoryReport(r["story_id"], r["source_id"], r["first_seen_ms"], r["published_ms"],
                               r["detect_lag_ms"]) for r in await cur.fetchall()]
        return records, reports

    async def prune_latency(self, before_ms: float):
        await self._db.execute("DELETE FROM headline_latency WHERE first_seen_ms < ?", (before_ms,))
        await self._db.execute("DELETE FROM story_reports WHERE first_seen_ms < ?", (before_ms,))
        await self._db.commit()


# Singleton
_db_instance: Optional[TradingDatabase] = None


async def get_db() -> TradingDatabase:
    global _db_instance
    if _db_instance is None:
        _db_instance = TradingDatabase()
        await _db_instance.connect()
    return _db_instance
