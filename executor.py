# executor.py
"""
Trade Executor — handles actual order placement and position management.

Two implementations:
  1. PaperExecutor — simulated trading with full P&L tracking (no real money)
  2. BinanceExecutor — live/testnet trading via Binance Futures API

Both share the same interface so the rest of the system doesn't care
which one is active.
"""

import asyncio
import time
import uuid
import logging
from abc import ABC, abstractmethod
from datetime import datetime
from typing import Optional, Dict, List
from dataclasses import dataclass, asdict, field

from signal_manager import TradeSignal, get_signal_manager
from database import get_db
import trading_config as cfg

logger = logging.getLogger("squawkbox.executor")


# ═══════════════════════════════════════════════════════════════
#  Position Data Model
# ═══════════════════════════════════════════════════════════════

@dataclass
class Position:
    """An open trading position."""
    id: str
    signal_id: str
    instrument: str
    symbol: str
    direction: str              # LONG or SHORT
    entry_price: float
    quantity: float             # Number of units
    position_usd: float        # Dollar value at entry
    stop_loss: float            # Absolute price
    take_profit: float          # Absolute price
    opened_at: str = field(default_factory=lambda: datetime.now().isoformat())
    current_price: float = 0.0
    unrealized_pnl: float = 0.0
    headline_text: str = ""
    high_watermark: float = 0.0
    trailing_active: bool = False

    def to_dict(self) -> dict:
        return asdict(self)

    def update_pnl(self, current_price: float):
        """Recalculate unrealized P&L and update high watermark."""
        self.current_price = current_price
        if self.high_watermark == 0.0:
            self.high_watermark = current_price

        if self.direction == 'LONG':
            self.unrealized_pnl = (current_price - self.entry_price) * self.quantity
            if current_price > self.high_watermark:
                self.high_watermark = current_price
        else:
            self.unrealized_pnl = (self.entry_price - current_price) * self.quantity
            if current_price < self.high_watermark:
                self.high_watermark = current_price

    def should_stop_loss(self, current_price: float) -> bool:
        if self.direction == 'LONG':
            return current_price <= self.stop_loss
        return current_price >= self.stop_loss

    def should_take_profit(self, current_price: float) -> bool:
        if self.direction == 'LONG':
            return current_price >= self.take_profit
        return current_price <= self.take_profit


# ═══════════════════════════════════════════════════════════════
#  Shared pure helpers (used by PaperExecutor AND the backtest engine)
# ═══════════════════════════════════════════════════════════════

def compute_sl_tp(direction: str, price: float, stop_loss_pct: float, take_profit_pct: float):
    """Absolute stop-loss / take-profit prices for an entry at `price`."""
    if direction == 'LONG':
        stop_loss = price * (1 - stop_loss_pct / 100)
        take_profit = price * (1 + take_profit_pct / 100)
    else:
        stop_loss = price * (1 + stop_loss_pct / 100)
        take_profit = price * (1 - take_profit_pct / 100)
    return round(stop_loss, 4), round(take_profit, 4)


def ratchet_trailing_stop(position: "Position") -> bool:
    """
    Move the stop up (LONG) / down (SHORT) behind the high watermark once the trade is
    TRAILING_STOP_ACTIVATION_PCT in profit. The stop never loosens. Returns True if it moved.
    """
    if not getattr(cfg, 'ENABLE_TRAILING_STOP', False):
        return False
    activation_pct = cfg.TRAILING_STOP_ACTIVATION_PCT / 100.0
    trail_dist = cfg.TRAILING_STOP_DISTANCE_PCT / 100.0
    if position.direction == 'LONG':
        if (position.high_watermark - position.entry_price) / position.entry_price >= activation_pct:
            new_sl = position.high_watermark * (1 - trail_dist)
            if new_sl > position.stop_loss:
                position.stop_loss = round(new_sl, 4)
                position.trailing_active = True
                return True
    else:
        if (position.entry_price - position.high_watermark) / position.entry_price >= activation_pct:
            new_sl = position.high_watermark * (1 + trail_dist)
            if new_sl < position.stop_loss:
                position.stop_loss = round(new_sl, 4)
                position.trailing_active = True
                return True
    return False


# ═══════════════════════════════════════════════════════════════
#  Abstract Base Executor
# ═══════════════════════════════════════════════════════════════

class BaseExecutor(ABC):
    """Interface that all executors must implement."""

    def __init__(self):
        self.positions: Dict[str, Position] = {}
        self.starting_equity: float = cfg.PAPER_STARTING_EQUITY
        self.equity: float = self.starting_equity
        self.realized_pnl: float = 0.0
        self._trade_callbacks = []

    @property
    def balance_verified(self) -> bool:
        """False while `equity` is a placeholder rather than a balance read from the venue."""
        return True

    async def maintain(self):
        """Periodic housekeeping hook called by the price monitor (e.g. retry a failed exchange sync)."""
        return None

    @property
    def mode(self) -> str:
        """PAPER (simulated), TESTNET (exchange sandbox) or LIVE (real money)."""
        return "PAPER"

    def on_trade_event(self, callback):
        """Register a callback for trade events (for WebSocket broadcasting)."""
        self._trade_callbacks.append(callback)

    async def _notify(self, event_type: str, data: dict):
        """Notify all registered callbacks, then queue an alert (non-blocking, never raises)."""
        try:
            from notifier import get_notifier
            get_notifier().notify_trade(event_type, data)
        except Exception as e:
            logger.debug(f"alert enqueue failed: {e}")
        for cb in self._trade_callbacks:
            try:
                await cb(event_type, data)
            except Exception as e:
                logger.error(f"Trade callback error: {e}")

    @abstractmethod
    async def execute_signal(self, signal: TradeSignal) -> Optional[Position]:
        """Execute a trade signal. Returns a Position if successful."""
        pass

    @abstractmethod
    async def close_position(self, position_id: str, reason: str = "MANUAL") -> Optional[float]:
        """Close a position. Returns realized P&L."""
        pass

    @abstractmethod
    async def close_all(self, reason: str = "EMERGENCY") -> float:
        """Close all positions. Returns total realized P&L."""
        pass

    @abstractmethod
    async def update_prices(self):
        """Update current prices and check SL/TP for all positions."""
        pass

    def get_open_positions(self) -> List[dict]:
        return [p.to_dict() for p in self.positions.values()]

    def get_status(self) -> dict:
        total_unrealized = sum(p.unrealized_pnl for p in self.positions.values())
        return {
            "mode": self.mode,
            "equity": round(self.equity, 2),
            "starting_equity": round(self.starting_equity, 2),
            "realized_pnl": round(self.realized_pnl, 2),
            "unrealized_pnl": round(total_unrealized, 2),
            "total_pnl": round(self.realized_pnl + total_unrealized, 2),
            "open_positions": len(self.positions),
            "positions": self.get_open_positions(),
        }


# ═══════════════════════════════════════════════════════════════
#  Paper Executor — Simulated Trading
# ═══════════════════════════════════════════════════════════════

class PaperExecutor(BaseExecutor):
    """
    Simulated executor that tracks trades without real money.
    Uses live price data from Binance + Yahoo Finance for realistic P&L.
    """

    def __init__(self):
        super().__init__()
        self._price_feed = None
        logger.info(
            f"📝 Paper Executor initialized — starting equity: ${self.equity:,.2f}"
        )

    async def _ensure_feed(self):
        """Lazily initialize the price feed."""
        if self._price_feed is None:
            from price_feed import get_price_feed
            self._price_feed = await get_price_feed()

    async def _get_price(self, instrument: str) -> float:
        """Get current live price for any instrument."""
        await self._ensure_feed()
        price = await self._price_feed.get_price(instrument)
        if price <= 0:
            logger.warning(f"Zero price for {instrument} — skipping")
        return price

    async def execute_signal(self, signal: TradeSignal) -> Optional[Position]:
        """Simulate opening a position at current market price."""
        try:
            current_price = await self._get_price(signal.instrument)

            # Calculate quantity from USD position size
            quantity = signal.position_size_usd / current_price

            # Calculate SL/TP prices
            stop_loss, take_profit = compute_sl_tp(
                signal.direction, current_price, signal.stop_loss_pct, signal.take_profit_pct
            )

            position = Position(
                id=f"pos_{uuid.uuid4().hex[:10]}",
                signal_id=signal.signal_id,
                instrument=signal.instrument,
                symbol=signal.symbol,
                direction=signal.direction,
                entry_price=current_price,
                quantity=quantity,
                position_usd=signal.position_size_usd,
                stop_loss=stop_loss,
                take_profit=take_profit,
                current_price=current_price,
                headline_text=signal.headline_text,
            )

            self.positions[position.id] = position

            # Notify signal manager
            get_signal_manager().on_trade_opened(signal.instrument)
            await get_signal_manager().flush(self.equity)

            # Store in database
            db = await get_db()
            await db.insert_trade({
                "id": position.id,
                "signal_id": signal.signal_id,
                "instrument": signal.instrument,
                "symbol": signal.symbol,
                "direction": signal.direction,
                "entry_price": current_price,
                "quantity": quantity,
                "position_usd": signal.position_size_usd,
                "stop_loss": position.stop_loss,
                "take_profit": position.take_profit,
                "status": "OPEN",
                "headline_text": signal.headline_text,
            })

            logger.info(
                f"📈 PAPER TRADE OPENED: {signal.direction} {signal.instrument} "
                f"@ ${current_price:,.2f} | qty={quantity:.6f} | "
                f"SL=${position.stop_loss:,.2f} TP=${position.take_profit:,.2f} | "
                f"${signal.position_size_usd:,.2f}"
            )

            await self._notify("trade_executed", {
                "action": "OPEN",
                "position": position.to_dict(),
                "signal": signal.to_dict(),
                "paper": True,
            })

            return position

        except Exception as e:
            logger.error(f"Paper execution failed: {e}")
            return None

    async def close_position(self, position_id: str, reason: str = "MANUAL") -> Optional[float]:
        """Close a paper position and calculate realized P&L."""
        position = self.positions.get(position_id)
        if not position:
            logger.warning(f"Position {position_id} not found")
            return None

        current_price = await self._get_price(position.instrument)
        position.update_pnl(current_price)
        pnl = position.unrealized_pnl

        # Update equity
        self.equity += pnl
        self.realized_pnl += pnl

        # Remove from active positions
        del self.positions[position_id]

        # Notify signal manager
        get_signal_manager().on_trade_closed(position.instrument, pnl)
        await get_signal_manager().flush(self.equity)

        # Update database
        db = await get_db()
        pnl_pct = (pnl / position.position_usd * 100) if position.position_usd else 0
        await db.close_trade(position_id, current_price, pnl, pnl_pct, reason)

        emoji = "💰" if pnl >= 0 else "💸"
        logger.info(
            f"{emoji} PAPER TRADE CLOSED [{reason}]: {position.direction} {position.instrument} "
            f"entry=${position.entry_price:,.2f} exit=${current_price:,.2f} | "
            f"P&L: ${pnl:,.2f} ({pnl_pct:+.2f}%) | Equity: ${self.equity:,.2f}"
        )

        await self._notify("trade_closed", {
            "action": "CLOSE",
            "position_id": position_id,
            "instrument": position.instrument,
            "direction": position.direction,
            "entry_price": position.entry_price,
            "exit_price": current_price,
            "pnl": round(pnl, 2),
            "pnl_pct": round(pnl_pct, 2),
            "reason": reason,
            "equity": round(self.equity, 2),
        })

        return pnl

    async def close_all(self, reason: str = "EMERGENCY") -> float:
        """Close all open positions."""
        total_pnl = 0.0
        position_ids = list(self.positions.keys())

        for pid in position_ids:
            pnl = await self.close_position(pid, reason)
            if pnl is not None:
                total_pnl += pnl

        get_signal_manager().reset_positions()
        logger.info(f"🛑 ALL POSITIONS CLOSED [{reason}] — Total P&L: ${total_pnl:,.2f}")
        return total_pnl

    async def update_prices(self):
        """Update all position prices and check SL/TP + max duration triggers."""
        positions_to_close = []

        for pid, position in self.positions.items():
            try:
                current_price = await self._get_price(position.instrument)
                position.update_pnl(current_price)

                # Update Trailing Stop
                ratchet_trailing_stop(position)

                # Check stop loss
                if position.should_stop_loss(current_price):
                    positions_to_close.append((pid, "STOP_LOSS"))
                    continue

                # Check take profit
                if position.should_take_profit(current_price):
                    positions_to_close.append((pid, "TAKE_PROFIT"))
                    continue

                # Check max trade duration (auto-close after 1 hour)
                from datetime import datetime
                opened = datetime.fromisoformat(position.opened_at)
                age_seconds = (datetime.now() - opened).total_seconds()
                if age_seconds >= cfg.MAX_TRADE_DURATION_SEC:
                    positions_to_close.append((pid, "MAX_DURATION"))
                    logger.info(
                        f"⏰ Auto-closing {position.instrument} — held {age_seconds/60:.0f} min "
                        f"(max {cfg.MAX_TRADE_DURATION_SEC/60:.0f} min)"
                    )
                    continue

            except Exception as e:
                logger.debug(f"Price update failed for {position.instrument}: {e}")

        # Close triggered positions
        for pid, reason in positions_to_close:
            await self.close_position(pid, reason)

        # Broadcast position updates
        if self.positions:
            await self._notify("position_update", {
                "positions": self.get_open_positions(),
                "equity": round(self.equity, 2),
                "starting_equity": round(self.starting_equity, 2),
                "unrealized_pnl": round(
                    sum(p.unrealized_pnl for p in self.positions.values()), 2
                ),
            })

    async def cleanup(self):
        """Clean up resources (the paper executor owns no sessions of its own)."""
        return None


# ═══════════════════════════════════════════════════════════════
#  Price Monitor Loop
# ═══════════════════════════════════════════════════════════════

async def price_monitor_loop(executor: BaseExecutor):
    """
    Background task that continuously updates prices
    and checks SL/TP for all open positions.
    """
    logger.info("Price monitor started — checking positions every 5s")
    while True:
        try:
            await executor.maintain()
            if executor.positions:
                await executor.update_prices()

                # Periodic equity snapshot
                db = await get_db()
                unrealized = sum(p.unrealized_pnl for p in executor.positions.values())
                await db.snapshot_equity(executor.equity, unrealized, len(executor.positions))
        except Exception as e:
            logger.error(f"Price monitor error: {e}")

        await asyncio.sleep(5)


# ═══════════════════════════════════════════════════════════════
#  Execution Loop — Reads from signal queue
# ═══════════════════════════════════════════════════════════════

async def execution_loop(executor: BaseExecutor):
    """
    Reads approved TradeSignals from the signal manager queue
    and executes them via the executor.
    """
    signal_mgr = get_signal_manager()
    logger.info("Execution loop started — waiting for trade signals...")

    while True:
        try:
            signal: TradeSignal = await signal_mgr.signal_queue.get()

            logger.info(
                f"⚡ Executing: {signal.direction} {signal.instrument} "
                f"${signal.position_size_usd:,.2f} | {signal.reasoning[:60]}"
            )

            position = await executor.execute_signal(signal)

            if position:
                # Update signal in DB as traded
                db = await get_db()
                await db._db.execute(
                    "UPDATE signals SET was_traded = 1 WHERE headline_id = ?",
                    (signal.signal_id,)
                )
                await db._db.commit()

        except Exception as e:
            logger.error(f"Execution loop error: {e}")
            await asyncio.sleep(1)


# ═══════════════════════════════════════════════════════════════
#  Binance Futures Executor (testnet by default, live only when confirmed)
# ═══════════════════════════════════════════════════════════════

# Instruments tradable on Binance USD-M futures through this executor (unified ccxt symbols).
# Everything else (NQ, ES, GOLD, OIL, SPY, DXY) is skipped with a warning. A config entry may
# add "ccxt_symbol" to opt another instrument in.
BINANCE_FUTURES_SYMBOLS = {
    "BTC": "BTC/USDT:USDT",
    "ETH": "ETH/USDT:USDT",
}

_SL_TYPE = "STOP_MARKET"
_TP_TYPE = "TAKE_PROFIT_MARKET"


# Stop / take-profit orders are algo orders on Binance (ccxt>=4.5): every cancel/fetch/list must say so.
_ALGO_PARAMS = {'trigger': True}


def _num(value, default: float = 0.0) -> float:
    try:
        return float(value) if value is not None else default
    except (TypeError, ValueError):
        return default


class BinanceExecutor(BaseExecutor):
    """
    Executor for Binance USD-M futures via ccxt.

    Safety properties:
      * Testnet/sandbox is ON unless EXECUTOR=binance AND BINANCE_LIVE_CONFIRM=I_UNDERSTAND_THE_RISK.
      * Every exit (manual close, close-all, software stop/target, duration) is a reduce-only order, so an
        exit can never open or flip a position.
      * Every entry is followed by an exchange-side STOP_MARKET (reduce-only). If that stop cannot be
        placed the position is flattened immediately rather than left unprotected.
      * A TAKE_PROFIT_MARKET is placed as well; the software monitor is the backstop for both.
      * Order size honours the market's precision, minimum amount and minimum notional.
      * At startup the executor reconciles with the exchange: balance, open positions (adopted and given a
        protective stop if they have none) and stale OPEN rows in the trades table.
      * No exception escapes execute_signal / close_position / close_all / update_prices.
    """

    def __init__(self, exchange=None):
        super().__init__()
        self.live = cfg.binance_is_live()
        self.exchange = exchange if exchange is not None else self._build_exchange()
        if not self.live:
            self.exchange.set_sandbox_mode(True)
        self._ready = False
        self._balance_ok = False
        self._hedged = False            # account is in hedge (dual-side) position mode
        self._last_init_attempt = float("-inf")
        self._init_retry_sec = 15.0
        self._markets_loaded = False
        self._orders: Dict[str, Dict[str, Optional[str]]] = {}   # position id -> {"sl": id, "tp": id}
        self._entry_fees: Dict[str, float] = {}
        if self.live:
            logger.warning("🔴 BINANCE LIVE TRADING ENABLED - real orders will be placed with real funds")
        else:
            logger.info("🧪 Binance executor on the futures TESTNET (set EXECUTOR=binance and "
                        "BINANCE_LIVE_CONFIRM=I_UNDERSTAND_THE_RISK for live)")

    @staticmethod
    def _build_exchange():
        import ccxt.async_support as ccxt
        return ccxt.binanceusdm({
            'apiKey': cfg.BINANCE_API_KEY,
            'secret': cfg.BINANCE_API_SECRET,
            'enableRateLimit': True,
            'options': {'defaultType': 'future'},
        })

    @property
    def mode(self) -> str:
        return "LIVE" if self.live else "TESTNET"

    # ─── helpers ──────────────────────────────────────────────

    def _symbol_for(self, instrument: str) -> Optional[str]:
        sym = (cfg.INSTRUMENT_CONFIG.get(instrument) or {}).get("ccxt_symbol") or BINANCE_FUTURES_SYMBOLS.get(instrument)
        return sym

    def _instrument_for_symbol(self, symbol: str) -> Optional[str]:
        for inst in list(BINANCE_FUTURES_SYMBOLS) + list(cfg.INSTRUMENT_CONFIG):
            if self._symbol_for(inst) == symbol:
                return inst
        return None

    async def _ensure_markets(self):
        if not self._markets_loaded:
            await self.exchange.load_markets()
            self._markets_loaded = True

    @staticmethod
    def _side(direction: str, closing: bool = False) -> str:
        buy = (direction == 'LONG') != closing
        return 'buy' if buy else 'sell'

    @staticmethod
    def _fee_usdt(order: Optional[dict]) -> float:
        total = 0.0
        for f in (order or {}).get('fees') or ([(order or {}).get('fee')] if (order or {}).get('fee') else []):
            if f and f.get('currency') in (None, 'USDT', 'USDC', 'BUSD'):
                total += _num(f.get('cost'))
        return total

    async def _last_price(self, symbol: str) -> float:
        ticker = await self.exchange.fetch_ticker(symbol)
        return _num(ticker.get('last')) or _num(ticker.get('close')) or _num(ticker.get('bid')) or _num(ticker.get('ask'))

    def _to_precision_amount(self, symbol: str, amount: float) -> float:
        return float(self.exchange.amount_to_precision(symbol, amount))

    def _to_precision_price(self, symbol: str, price: float) -> float:
        return float(self.exchange.price_to_precision(symbol, price))

    def _check_limits(self, symbol: str, amount: float, price: float) -> Optional[str]:
        """Return a reason string if the order violates the market's minimums, else None."""
        limits = (self.exchange.market(symbol) or {}).get('limits') or {}
        min_amount = _num((limits.get('amount') or {}).get('min'))
        min_cost = _num((limits.get('cost') or {}).get('min'))
        if amount <= 0 or (min_amount and amount < min_amount):
            return f"amount {amount} below the minimum {min_amount}"
        if min_cost and amount * price < min_cost:
            return f"notional ${amount * price:,.2f} below the minimum ${min_cost:,.2f}"
        return None

    def _mode_params(self, direction: str, closing: bool) -> dict:
        """One-way mode: exits are reduceOnly. Hedge mode rejects reduceOnly; the order must name its
        positionSide instead (which already scopes an exit to that side)."""
        if self._hedged:
            return {'positionSide': direction}
        return {'reduceOnly': True} if closing else {}

    async def _place_protective(self, symbol: str, direction: str, amount: float, order_type: str, stop_price: float):
        """Reduce-only stop/take-profit market order. Returns the order id."""
        order = await self.exchange.create_order(
            symbol, order_type, self._side(direction, closing=True), amount, None,
            {'stopPrice': self._to_precision_price(symbol, stop_price), 'workingType': 'MARK_PRICE',
             **self._mode_params(direction, closing=True)},
        )
        return order.get('id')

    async def _cancel_quiet(self, symbol: str, order_id: Optional[str], algo: bool = True):
        """Cancel without raising. Stop/take-profit orders are algo orders (ccxt>=4.5) and need trigger=True."""
        if not order_id:
            return
        try:
            await self.exchange.cancel_order(order_id, symbol, _ALGO_PARAMS if algo else {})
        except Exception as e:                                   # already filled / cancelled / network
            logger.warning(f"cancel {order_id} on {symbol} failed: {type(e).__name__}: {e}")

    async def _cancel_all_algo(self, symbol: str):
        """Sweep any leftover stop/take-profit (algo) orders on a symbol after the position is flat."""
        try:
            await self.exchange.cancel_all_orders(symbol, _ALGO_PARAMS)
        except Exception as e:
            logger.warning(f"cancel_all_orders(trigger) on {symbol} failed: {type(e).__name__}: {e}")

    async def _flatten(self, symbol: str, direction: str, amount: float) -> Optional[dict]:
        """Reduce-only market close of `amount`. Raises on exchange errors."""
        return await self.exchange.create_order(
            symbol, 'market', self._side(direction, closing=True), amount, None,
            self._mode_params(direction, closing=True))

    # ─── startup reconciliation ───────────────────────────────

    @property
    def balance_verified(self) -> bool:
        return self._balance_ok

    async def maintain(self):
        """While the startup sync has not succeeded, retry it periodically (entries stay refused until then)."""
        if self._ready:
            return
        now = time.monotonic()
        if now - self._last_init_attempt >= self._init_retry_sec:
            await self.initialize()

    async def initialize(self):
        """Load markets, pull balance, adopt exchange positions, close stale DB rows. Never raises.
        The executor is only `ready` (and only then accepts new entries) once balance AND reconcile succeeded."""
        if self._ready:
            return
        self._last_init_attempt = time.monotonic()
        try:
            await self._ensure_markets()
            self._hedged = await self._detect_hedge_mode()
            if not await self._refresh_equity(initial=not self._balance_ok):
                raise RuntimeError("balance could not be fetched")
            self._balance_ok = True
            await self.reconcile()
            self._ready = True
            await get_signal_manager().ensure_baseline(self.equity)
            logger.info(f"✓ Binance executor ready ({self.mode}) - equity ${self.equity:,.2f}, "
                        f"{len(self.positions)} open position(s)")
        except Exception as e:
            logger.error(f"Binance initialisation failed ({type(e).__name__}: {e}); will retry on next use")

    async def _detect_hedge_mode(self) -> bool:
        """True when the account uses hedge (dual-side) positions. Raises on exchange errors, so a failed
        detection keeps the executor not-ready rather than guessing and sending rejected orders."""
        fetch = getattr(self.exchange, 'fetch_position_mode', None)
        if fetch is None:
            return False
        mode = await fetch()
        hedged = bool((mode or {}).get('hedged'))
        if hedged:
            logger.warning("Binance account is in HEDGE position mode: orders carry positionSide instead of reduceOnly")
        return hedged

    async def _refresh_equity(self, initial: bool = False) -> bool:
        """Read the USDT balance. Returns True only when a real balance was obtained."""
        try:
            bal = await self.exchange.fetch_balance()
            total = _num(((bal or {}).get('total') or {}).get('USDT'), default=-1.0)
            if total >= 0:
                if initial:
                    self.starting_equity = total
                self.equity = total
                return True
            logger.warning("Binance balance response had no USDT total")
        except Exception as e:
            logger.warning(f"Could not fetch Binance balance: {type(e).__name__}: {e}")
        return False

    async def reconcile(self):
        """Make in-memory state match the exchange (positions, protective stops) and the trades table."""
        symbols = sorted({s for s in (self._symbol_for(i) for i in cfg.INSTRUMENT_CONFIG) if s})
        exch_positions = await self.exchange.fetch_positions(symbols)
        db = await get_db()
        try:
            db_open = [t for t in await db.get_open_trades() if str(t.get('id', '')).startswith('bn_')]
        except Exception as e:
            logger.warning(f"Reconcile: could not read open trades from the database: {e}")
            db_open = []
        seen_ids = set()
        mgr = get_signal_manager()

        for p in exch_positions or []:
            contracts = abs(_num(p.get('contracts')))
            symbol = p.get('symbol')
            inst = self._instrument_for_symbol(symbol)
            if contracts <= 0 or inst is None:
                continue
            side = (p.get('side') or '').lower()
            direction = 'LONG' if side in ('long', 'buy') else 'SHORT'
            entry = _num(p.get('entryPrice'))
            row = next((t for t in db_open if t.get('instrument') == inst and t.get('direction') == direction), None)
            if row:
                seen_ids.add(row['id'])
            known = next((q for q in self.positions.values() if q.instrument == inst and q.direction == direction), None)
            if known:                                          # a retried reconcile: already adopted
                seen_ids.add(known.id)
                continue
            pid = row['id'] if row else f"bn_adopt_{inst}_{uuid.uuid4().hex[:6]}"
            inst_cfg = cfg.INSTRUMENT_CONFIG.get(inst, {})
            sl_pct = inst_cfg.get('stop_loss_pct', cfg.DEFAULT_STOP_LOSS_PCT)
            default_sl, default_tp = compute_sl_tp(direction, entry, sl_pct, sl_pct * cfg.DEFAULT_TAKE_PROFIT_RATIO)
            stop = _num(row.get('stop_loss')) if row else 0.0
            take = _num(row.get('take_profit')) if row else 0.0
            pos = Position(
                id=pid, signal_id=(row or {}).get('signal_id') or 'reconciled', instrument=inst, symbol=symbol,
                direction=direction, entry_price=entry, quantity=contracts, position_usd=entry * contracts,
                stop_loss=stop or default_sl, take_profit=take or default_tp, current_price=entry,
                headline_text=(row or {}).get('headline_text') or 'Adopted from exchange at startup',
                high_watermark=entry,
            )
            self.positions[pid] = pos
            self._orders[pid] = await self._find_or_create_protection(pos)
            mgr.adopt_position(inst)
            logger.warning(f"Reconcile: adopted {direction} {inst} qty={contracts} @ {entry} "
                           f"({'from DB row' if row else 'not in DB'})")
            if not row:
                try:
                    await db.insert_trade({
                        "id": pid, "signal_id": pos.signal_id, "instrument": inst, "symbol": symbol,
                        "direction": direction, "entry_price": entry, "quantity": contracts,
                        "position_usd": pos.position_usd, "stop_loss": pos.stop_loss,
                        "take_profit": pos.take_profit, "status": "OPEN", "headline_text": pos.headline_text,
                    })
                except Exception as e:
                    logger.warning(f"Reconcile: could not record adopted position: {e}")

        for row in db_open:                                        # recorded OPEN but flat on the exchange
            if row['id'] in seen_ids:
                continue
            try:
                await db.close_trade(row['id'], _num(row.get('entry_price')), 0.0, 0.0, "RECONCILED_NO_POSITION")
                logger.warning(f"Reconcile: DB trade {row['id']} has no exchange position; closed in DB "
                               f"with unknown exit (P&L not recorded)")
            except Exception as e:
                logger.warning(f"Reconcile: could not close stale trade {row['id']}: {e}")

    async def _find_or_create_protection(self, pos: Position) -> Dict[str, Optional[str]]:
        """Locate reduce-only stop / take-profit orders for a position; place a stop if none exists."""
        ids: Dict[str, Optional[str]] = {"sl": None, "tp": None}
        try:
            for o in await self.exchange.fetch_open_orders(pos.symbol, None, None, _ALGO_PARAMS):
                otype = str(o.get('type') or '').upper().replace(' ', '_')
                info = o.get('info') or {}
                reduce = o.get('reduceOnly') or info.get('reduceOnly') in (True, 'true')
                if self._hedged:                                    # no reduceOnly in hedge mode: match the side
                    reduce = str(info.get('positionSide') or '').upper() == pos.direction
                if not reduce:
                    continue
                if otype.startswith('STOP') and ids["sl"] is None:
                    ids["sl"] = o.get('id')
                    pos.stop_loss = _num(o.get('stopPrice') or o.get('triggerPrice'), pos.stop_loss)
                elif otype.startswith('TAKE_PROFIT') and ids["tp"] is None:
                    ids["tp"] = o.get('id')
                    pos.take_profit = _num(o.get('stopPrice') or o.get('triggerPrice'), pos.take_profit)
        except Exception as e:
            logger.warning(f"Could not list open orders for {pos.symbol}: {e}")
        if ids["sl"] is None:
            try:
                ids["sl"] = await self._place_protective(pos.symbol, pos.direction, pos.quantity, _SL_TYPE, pos.stop_loss)
                logger.warning(f"Placed protective stop for adopted {pos.instrument} at {pos.stop_loss}")
            except Exception as e:
                logger.error(f"UNPROTECTED POSITION: could not place a stop for {pos.instrument}: {e}")
        return ids

    # ─── executor interface ───────────────────────────────────

    async def execute_signal(self, signal: TradeSignal) -> Optional[Position]:
        try:
            if not self._ready:
                await self.initialize()
            if not self._ready:
                logger.error(f"Binance: startup sync (balance/positions) has not succeeded - refusing new "
                             f"entry for {signal.instrument}; exits remain allowed")
                return None
            symbol = self._symbol_for(signal.instrument)
            if symbol is None:
                logger.warning(f"Binance: {signal.instrument} is not tradable on Binance futures - signal skipped")
                return None
            await self._ensure_markets()
            price = await self._last_price(symbol)
            if price <= 0:
                logger.warning(f"Binance: no price for {symbol} - signal skipped")
                return None

            amount = self._to_precision_amount(symbol, signal.position_size_usd / price)
            problem = self._check_limits(symbol, amount, price)
            if problem:
                logger.warning(f"Binance: {signal.instrument} order rejected locally: {problem}")
                return None

            entry_side = self._side(signal.direction)
            order = await self.exchange.create_order(
                symbol, 'market', entry_side, amount, None,
                {'newClientOrderId': f"sqb{uuid.uuid4().hex[:20]}", **self._mode_params(signal.direction, closing=False)},
            )
            if _num(order.get('filled')) <= 0 and order.get('id'):
                order = await self.exchange.fetch_order(order['id'], symbol)
            if str(order.get('status')) not in ('closed', 'filled') and order.get('id') and _num(order.get('filled')) > 0:
                # Partial entry fill: stop the remainder from filling later (unprotected), then re-read the
                # final filled size so the stop / target cover exactly what we hold.
                await self._cancel_quiet(symbol, order.get('id'), algo=False)
                try:
                    final = await self.exchange.fetch_order(order['id'], symbol)
                    if _num(final.get('filled')) >= _num(order.get('filled')):
                        order = final
                except Exception as e:
                    logger.warning(f"Binance: could not re-read partially filled entry {order.get('id')}: {e}")
                logger.warning(f"Binance: partial entry fill on {symbol}: {order.get('filled')}/{amount}; "
                               f"remainder cancelled")
            filled = _num(order.get('filled'))
            if filled <= 0:
                await self._cancel_quiet(symbol, order.get('id'), algo=False)
                logger.error(f"Binance: entry for {signal.instrument} did not fill (status {order.get('status')})")
                return None
            fill_price = _num(order.get('average')) or _num(order.get('price')) or price

            stop_loss, take_profit = compute_sl_tp(
                signal.direction, fill_price, signal.stop_loss_pct, signal.take_profit_pct)
            ids: Dict[str, Optional[str]] = {"sl": None, "tp": None}
            try:
                ids["sl"] = await self._place_protective(symbol, signal.direction, filled, _SL_TYPE, stop_loss)
            except Exception as e:
                logger.error(f"Binance: stop-loss placement failed ({type(e).__name__}: {e}); flattening {symbol}")
                try:
                    await self._flatten(symbol, signal.direction, filled)
                except Exception as e2:
                    logger.critical(f"UNPROTECTED POSITION on {symbol}: stop AND flatten failed: {e2}")
                    self._track_unprotected(signal, symbol, filled, fill_price, stop_loss, take_profit, order)
                return None
            try:
                ids["tp"] = await self._place_protective(symbol, signal.direction, filled, _TP_TYPE, take_profit)
            except Exception as e:
                logger.warning(f"Binance: take-profit order failed ({e}); the software monitor will enforce it")

            position = Position(
                id=f"bn_{uuid.uuid4().hex[:10]}", signal_id=signal.signal_id, instrument=signal.instrument,
                symbol=symbol, direction=signal.direction, entry_price=fill_price, quantity=filled,
                position_usd=filled * fill_price, stop_loss=stop_loss, take_profit=take_profit,
                current_price=fill_price, headline_text=signal.headline_text, high_watermark=fill_price,
            )
            self.positions[position.id] = position
            self._orders[position.id] = ids
            self._entry_fees[position.id] = self._fee_usdt(order)
            get_signal_manager().on_trade_opened(signal.instrument)
            await get_signal_manager().flush(self.equity)

            db = await get_db()
            await db.insert_trade({
                "id": position.id, "signal_id": signal.signal_id, "instrument": signal.instrument,
                "symbol": symbol, "direction": signal.direction, "entry_price": fill_price,
                "quantity": filled, "position_usd": position.position_usd, "stop_loss": stop_loss,
                "take_profit": take_profit, "status": "OPEN", "headline_text": signal.headline_text,
            })
            logger.info(f"📈 {self.mode} TRADE OPENED: {signal.direction} {signal.instrument} qty={filled} "
                        f"@ {fill_price} SL={stop_loss} TP={take_profit}")
            await self._notify("trade_executed", {
                "action": "OPEN", "position": position.to_dict(), "signal": signal.to_dict(),
                "paper": False,
            })
            return position
        except Exception as e:
            logger.error(f"Binance execution failed for {getattr(signal, 'instrument', '?')}: "
                         f"{type(e).__name__}: {e}")
            return None

    def _track_unprotected(self, signal, symbol, qty, price, sl, tp, order):
        """Keep a position we could neither protect nor close so close_all / reconcile can still find it."""
        pos = Position(
            id=f"bn_{uuid.uuid4().hex[:10]}", signal_id=signal.signal_id, instrument=signal.instrument, symbol=symbol,
            direction=signal.direction, entry_price=price, quantity=qty, position_usd=qty * price,
            stop_loss=sl, take_profit=tp, current_price=price, headline_text=signal.headline_text,
            high_watermark=price)
        self.positions[pos.id] = pos
        self._orders[pos.id] = {"sl": None, "tp": None}
        self._entry_fees[pos.id] = self._fee_usdt(order)
        get_signal_manager().on_trade_opened(signal.instrument)

    async def close_position(self, position_id: str, reason: str = "MANUAL") -> Optional[float]:
        position = self.positions.get(position_id)
        if not position:
            logger.warning(f"Position {position_id} not found")
            return None
        try:
            ids = self._orders.get(position_id, {})
            for key in ("sl", "tp"):
                await self._cancel_quiet(position.symbol, ids.get(key))
            try:
                order = await self._flatten(position.symbol, position.direction, position.quantity)
            except Exception as e:
                if await self._exchange_is_flat(position):          # already closed (stop/target filled)
                    return await self._book_exchange_close(position, "EXCHANGE_CLOSED")
                logger.error(f"Binance close failed for {position.instrument}: {type(e).__name__}: {e}")
                # Orders were cancelled above: put the stop back so the position is not left naked.
                try:
                    ids["sl"] = await self._place_protective(
                        position.symbol, position.direction, position.quantity, _SL_TYPE, position.stop_loss)
                    self._orders[position_id] = ids
                except Exception as e2:
                    logger.critical(f"UNPROTECTED POSITION {position.instrument}: close and re-protect failed: {e2}")
                return None
            await self._cancel_all_algo(position.symbol)
            exit_price = _num(order.get('average')) or _num(order.get('price')) or await self._last_price(position.symbol)
            return await self._book_close(position, exit_price, reason, self._fee_usdt(order))
        except Exception as e:
            logger.error(f"Binance close_position error: {type(e).__name__}: {e}")
            return None

    async def _exchange_is_flat(self, position: Position) -> bool:
        try:
            for p in await self.exchange.fetch_positions([position.symbol]):
                if p.get('symbol') == position.symbol and abs(_num(p.get('contracts'))) > 0:
                    return False
            return True
        except Exception:
            return False                                        # unknown: assume still open

    async def _book_close(self, position: Position, exit_price: float, reason: str, exit_fee: float = 0.0) -> float:
        """Record a closed position: P&L, equity, risk manager, DB, notification."""
        position.update_pnl(exit_price)
        gross = position.unrealized_pnl
        fees = exit_fee + self._entry_fees.pop(position.id, 0.0)
        pnl = gross - fees
        self.positions.pop(position.id, None)
        self._orders.pop(position.id, None)
        self.realized_pnl += pnl
        self.equity += pnl
        get_signal_manager().on_trade_closed(position.instrument, pnl)
        await get_signal_manager().flush(self.equity)
        pnl_pct = (pnl / position.position_usd * 100) if position.position_usd else 0
        db = await get_db()
        await db.close_trade(position.id, exit_price, pnl, pnl_pct, reason)
        logger.info(f"{'💰' if pnl >= 0 else '💸'} {self.mode} TRADE CLOSED [{reason}]: {position.direction} "
                    f"{position.instrument} entry={position.entry_price} exit={exit_price} P&L=${pnl:,.2f}")
        await self._notify("trade_closed", {
            "action": "CLOSE", "position_id": position.id, "instrument": position.instrument,
            "direction": position.direction, "entry_price": position.entry_price, "exit_price": exit_price,
            "pnl": round(pnl, 2), "pnl_pct": round(pnl_pct, 2), "reason": reason, "equity": round(self.equity, 2),
        })
        return pnl

    async def _book_exchange_close(self, position: Position, fallback_reason: str) -> Optional[float]:
        """The exchange closed the position (stop or target filled): find out which and book it."""
        ids = self._orders.get(position.id, {})
        reason, exit_price, fee = fallback_reason, None, 0.0
        for key, label in (("sl", "STOP_LOSS"), ("tp", "TAKE_PROFIT")):
            oid = ids.get(key)
            if not oid:
                continue
            try:
                o = await self.exchange.fetch_order(oid, position.symbol, _ALGO_PARAMS)
            except Exception:
                continue
            if str(o.get('status')) == 'closed' and _num(o.get('filled')) > 0:
                reason, exit_price, fee = label, _num(o.get('average')) or _num(o.get('price')) or None, self._fee_usdt(o)
                break
        for key in ("sl", "tp"):                                # no OCO on futures: cancel the survivor
            await self._cancel_quiet(position.symbol, ids.get(key))
        await self._cancel_all_algo(position.symbol)
        if exit_price is None:
            try:
                exit_price = await self._last_price(position.symbol)
            except Exception:
                exit_price = position.current_price or position.entry_price
        return await self._book_close(position, exit_price, reason, fee)

    async def close_all(self, reason: str = "EMERGENCY") -> float:
        total = 0.0
        for pid in list(self.positions.keys()):
            pnl = await self.close_position(pid, reason)
            if pnl is not None:
                total += pnl
        if not self.positions:
            get_signal_manager().reset_positions()
        logger.info(f"🛑 ALL POSITIONS CLOSED [{reason}] - Total P&L: ${total:,.2f}")
        return total

    async def update_prices(self):
        """Sync with the exchange, enforce software stop/target/duration as a backstop, trail the stop."""
        try:
            if not self._ready:
                await self.initialize()
            if not self.positions:
                return
            flat_symbols = None
            try:
                live_positions = await self.exchange.fetch_positions(sorted({p.symbol for p in self.positions.values()}))
                open_syms = {p.get('symbol') for p in live_positions if abs(_num(p.get('contracts'))) > 0}
                flat_symbols = {p.symbol for p in self.positions.values()} - open_syms
            except Exception as e:
                logger.warning(f"Binance position sync failed: {type(e).__name__}: {e}")

            to_close = []
            for pid, position in list(self.positions.items()):
                try:
                    if flat_symbols is not None and position.symbol in flat_symbols:
                        await self._book_exchange_close(position, "EXCHANGE_CLOSED")
                        continue
                    price = await self._last_price(position.symbol)
                    if price <= 0:
                        continue
                    position.update_pnl(price)
                    if ratchet_trailing_stop(position):
                        await self._move_stop(pid, position)
                    if position.should_stop_loss(price):
                        to_close.append((pid, "STOP_LOSS"))
                    elif position.should_take_profit(price):
                        to_close.append((pid, "TAKE_PROFIT"))
                    else:
                        age = (datetime.now() - datetime.fromisoformat(position.opened_at)).total_seconds()
                        if age >= cfg.MAX_TRADE_DURATION_SEC:
                            to_close.append((pid, "MAX_DURATION"))
                except Exception as e:
                    logger.warning(f"Binance price update failed for {position.instrument}: {type(e).__name__}: {e}")
            for pid, reason in to_close:
                await self.close_position(pid, reason)
            if self.positions:
                await self._notify("position_update", {
                    "positions": self.get_open_positions(), "equity": round(self.equity, 2),
                    "starting_equity": round(self.starting_equity, 2),
                    "unrealized_pnl": round(sum(p.unrealized_pnl for p in self.positions.values()), 2),
                })
        except Exception as e:
            logger.error(f"Binance update_prices error: {type(e).__name__}: {e}")

    async def _move_stop(self, pid: str, position: Position):
        """Replace the exchange stop after a trailing ratchet (new stop first, then cancel the old one)."""
        ids = self._orders.setdefault(pid, {"sl": None, "tp": None})
        old = ids.get("sl")
        try:
            ids["sl"] = await self._place_protective(
                position.symbol, position.direction, position.quantity, _SL_TYPE, position.stop_loss)
        except Exception as e:
            logger.warning(f"Could not move exchange stop for {position.instrument}: {e} (old stop stays)")
            return
        await self._cancel_quiet(position.symbol, old)

    async def cleanup(self):
        if self.exchange is not None:
            try:
                await self.exchange.close()
            except Exception as e:
                logger.debug(f"Binance exchange close: {e}")


# ═══════════════════════════════════════════════════════════════
#  Factory
# ═══════════════════════════════════════════════════════════════

def create_executor() -> BaseExecutor:
    """
    Create the executor selected by EXECUTOR. "paper" (default) simulates fills; "binance" talks to
    the Binance futures TESTNET unless BINANCE_LIVE_CONFIRM=I_UNDERSTAND_THE_RISK is also set.
    """
    if cfg.EXECUTOR_TYPE == "paper":
        return PaperExecutor()
    if cfg.EXECUTOR_TYPE == "binance":
        if not (cfg.BINANCE_API_KEY and cfg.BINANCE_API_SECRET):
            logger.error("EXECUTOR=binance but BINANCE_API_KEY / BINANCE_SECRET are not set - "
                         "falling back to the PAPER executor (no orders will be placed)")
            return PaperExecutor()
        return BinanceExecutor()
    logger.warning(f"Unknown EXECUTOR '{cfg.EXECUTOR_TYPE}' - falling back to paper")
    return PaperExecutor()
