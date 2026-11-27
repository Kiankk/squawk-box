"""BinanceExecutor against a fake ccxt exchange. No real exchange (or network) is ever contacted."""
import math

import pytest

import executor as executor_mod
import signal_manager as sm_mod
import trading_config as cfg
from executor import BinanceExecutor, Position
from signal_manager import SignalManager, TradeSignal


class FakeExchange:
    """Just enough of ccxt's async binanceusdm surface to exercise the executor."""

    def __init__(self, price=100.0, balance=1000.0, min_amount=0.001, min_cost=5.0):
        self.sandbox = None
        self.price, self.balance = price, balance
        self.min_amount, self.min_cost = min_amount, min_cost
        self.contracts = 0.0                       # signed position size
        self.entry = 0.0
        self.created, self.cancelled = [], []
        self.cancel_all_calls = []
        self.open_orders = {}                      # id -> order dict
        self.closed_orders = {}
        self.fail = {}                             # key -> Exception raised by that call
        self.fail_types = {}                       # order type -> Exception
        self.preset_positions = []                 # for reconcile tests
        self.hedged = False                        # account position mode
        self._n = 0
        self.closed = False

    # --- ccxt surface ---
    def set_sandbox_mode(self, flag):
        self.sandbox = flag

    async def load_markets(self):
        self._maybe("load_markets")

    def market(self, symbol):
        return {"limits": {"amount": {"min": self.min_amount}, "cost": {"min": self.min_cost}}}

    def amount_to_precision(self, symbol, amount):
        return f"{math.floor(amount * 1000) / 1000:.3f}"

    def price_to_precision(self, symbol, price):
        return f"{price:.2f}"

    async def fetch_ticker(self, symbol):
        self._maybe("fetch_ticker")
        return {"last": self.price}

    async def fetch_balance(self):
        self._maybe("fetch_balance")
        return {"total": {"USDT": self.balance}}

    async def create_order(self, symbol, type_, side, amount, price=None, params=None):
        params = params or {}
        self._maybe("create_order")
        if type_ in self.fail_types:
            raise self.fail_types[type_]
        if self.hedged and ("reduceOnly" in params or "positionSide" not in params):
            raise Exception("binanceusdm -4061 Order's position side does not match user's setting / reduceOnly not allowed")
        if not self.hedged and "positionSide" in params:
            raise Exception("binanceusdm -4061 positionSide sent in one-way mode")
        self._n += 1
        oid = f"o{self._n}"
        self.created.append({"id": oid, "symbol": symbol, "type": type_, "side": side, "amount": float(amount),
                             "params": dict(params)})
        if type_ == "market":
            signed = float(amount) if side == "buy" else -float(amount)
            if params.get("reduceOnly") and (self.contracts == 0 or (self.contracts > 0) == (signed > 0)):
                raise Exception("binanceusdm ReduceOnly Order is rejected")
            if not params.get("reduceOnly"):
                self.entry = self.price
            self.contracts += signed
            if abs(self.contracts) < 1e-12:
                self.contracts = 0.0
            return {"id": oid, "status": "closed", "filled": float(amount), "average": self.price,
                    "fees": [{"currency": "USDT", "cost": 0.01}]}
        order = {"id": oid, "status": "open", "type": type_, "filled": 0.0, "reduceOnly": params.get("reduceOnly"),
                 "stopPrice": params.get("stopPrice"), "symbol": symbol, "side": side,
                 "algo": "stopPrice" in params}          # stop/TP market orders are algo orders (ccxt>=4.5)
        self.open_orders[oid] = order
        return {k: v for k, v in order.items() if k != "algo"}

    def _check_algo(self, order, params):
        """Binance algo orders are only visible to calls that pass {'trigger': True}, and vice versa."""
        if bool(order.get("algo")) != bool((params or {}).get("trigger")):
            raise Exception("Order does not exist (algo/regular endpoint mismatch)")

    async def cancel_order(self, oid, symbol, params=None):
        self._maybe("cancel_order")
        if oid not in self.open_orders:
            raise Exception("Unknown order sent")
        self._check_algo(self.open_orders[oid], params)
        self.cancelled.append(oid)
        del self.open_orders[oid]

    async def cancel_all_orders(self, symbol, params=None):
        self._maybe("cancel_all_orders")
        self.cancel_all_calls.append((symbol, dict(params or {})))
        for oid in [o for o, v in self.open_orders.items() if bool(v.get("algo")) == bool((params or {}).get("trigger"))]:
            self.cancelled.append(oid)
            del self.open_orders[oid]

    async def fetch_order(self, oid, symbol, params=None):
        if oid in self.closed_orders:
            self._check_algo(self.closed_orders[oid], params)
            return self.closed_orders[oid]
        if oid in self.open_orders:
            self._check_algo(self.open_orders[oid], params)
            return self.open_orders[oid]
        raise Exception("Order does not exist")

    async def fetch_positions(self, symbols=None):
        self._maybe("fetch_positions")
        out = list(self.preset_positions)
        if self.contracts:
            out.append({"symbol": "BTC/USDT:USDT", "contracts": abs(self.contracts),
                        "side": "long" if self.contracts > 0 else "short", "entryPrice": self.entry})
        return out

    async def fetch_open_orders(self, symbol=None, since=None, limit=None, params=None):
        self._maybe("fetch_open_orders")
        want = bool((params or {}).get("trigger"))
        return [dict(o) for o in self.open_orders.values() if bool(o.get("algo")) == want]

    async def fetch_position_mode(self, symbol=None, params=None):
        self._maybe("fetch_position_mode")
        return {"hedged": self.hedged, "info": {"dualSidePosition": self.hedged}}

    async def close(self):
        self.closed = True

    # --- test controls ---
    def _maybe(self, key):
        if key in self.fail:
            raise self.fail[key]

    def trigger(self, oid, fill_price):
        """The exchange fills a resting stop/target: position goes flat, order becomes closed."""
        order = self.open_orders.pop(oid)
        order.update(status="closed", filled=abs(self.contracts), average=fill_price, fees=[{"currency": "USDT", "cost": 0.02}])
        self.closed_orders[oid] = order
        self.contracts = 0.0


class FakeDB:
    def __init__(self, open_rows=None):
        self.trades, self.closed, self.open_rows = [], [], open_rows or []

    async def insert_trade(self, t):
        self.trades.append(t)

    async def close_trade(self, *a):
        self.closed.append(a)

    async def get_open_trades(self):
        return self.open_rows

    async def save_risk_state(self, *a, **k):
        pass

    async def get_risk_state(self, day):
        return None

    async def insert_signal(self, s):
        pass


@pytest.fixture
def env(monkeypatch):
    db = FakeDB()

    async def _db():
        return db

    mgr = SignalManager()
    monkeypatch.setattr(executor_mod, "get_db", _db)
    monkeypatch.setattr(sm_mod, "get_db", _db)
    monkeypatch.setattr(executor_mod, "get_signal_manager", lambda: mgr)
    monkeypatch.setattr(cfg, "EXECUTOR_TYPE", "binance")
    monkeypatch.setattr(cfg, "BINANCE_LIVE_CONFIRM", "")
    monkeypatch.setattr(cfg, "ENABLE_TRAILING_STOP", False)
    return db, mgr


def make(env_, **kw):
    ex = FakeExchange(**kw)
    return BinanceExecutor(exchange=ex), ex


def tsig(direction="LONG", instrument="BTC", usd=1000.0, sl=2.0, tp=4.0):
    return TradeSignal(id="ts", signal_id="h1", instrument=instrument, symbol="X", direction=direction,
                       confidence=0.9, position_size_usd=usd, stop_loss_pct=sl, take_profit_pct=tp,
                       urgency="IMMEDIATE", magnitude="MEDIUM", reasoning="r", headline_text="headline")


# ═══ live vs testnet gating ═══════════════════════════════════════

def test_testnet_is_default_even_with_binance_executor(env):
    ex, fake = make(env)
    assert fake.sandbox is True and ex.mode == "TESTNET" and ex.live is False
    assert ex.get_status()["mode"] == "TESTNET"


def test_live_needs_both_executor_and_exact_confirmation(env, monkeypatch):
    monkeypatch.setattr(cfg, "BINANCE_LIVE_CONFIRM", "yes please")
    assert BinanceExecutor(exchange=FakeExchange()).live is False
    monkeypatch.setattr(cfg, "BINANCE_LIVE_CONFIRM", "i_understand_the_risk")      # case matters
    assert BinanceExecutor(exchange=FakeExchange()).live is False
    monkeypatch.setattr(cfg, "EXECUTOR_TYPE", "paper")
    monkeypatch.setattr(cfg, "BINANCE_LIVE_CONFIRM", cfg.BINANCE_LIVE_PHRASE)
    assert cfg.binance_is_live() is False and cfg.trading_mode() == "PAPER"
    fake = FakeExchange()
    monkeypatch.setattr(cfg, "EXECUTOR_TYPE", "binance")
    ex = BinanceExecutor(exchange=fake)
    assert ex.live is True and ex.mode == "LIVE" and fake.sandbox is None            # sandbox NOT enabled


# ═══ entries ══════════════════════════════════════════════════════

async def test_long_entry_places_market_buy_then_reduce_only_stop_and_target(env):
    db, mgr = env
    ex, fake = make(env)
    pos = await ex.execute_signal(tsig("LONG", usd=1000.0))
    assert pos is not None and pos.quantity == pytest.approx(10.0)
    market, sl, tp = fake.created
    assert (market["type"], market["side"], market["amount"]) == ("market", "buy", 10.0)
    assert market["params"]["newClientOrderId"].startswith("sqb")
    assert (sl["type"], sl["side"], sl["params"]["reduceOnly"], sl["params"]["stopPrice"]) == ("STOP_MARKET", "sell", True, 98.0)
    assert (tp["type"], tp["side"], tp["params"]["reduceOnly"], tp["params"]["stopPrice"]) == ("TAKE_PROFIT_MARKET", "sell", True, 104.0)
    assert pos.stop_loss == pytest.approx(98.0) and pos.take_profit == pytest.approx(104.0)
    assert db.trades[0]["id"] == pos.id and mgr.stats["open_positions"] == 1
    assert ex.get_status()["open_positions"] == 1


async def test_short_entry_sells_and_protects_with_buy_orders(env):
    ex, fake = make(env)
    pos = await ex.execute_signal(tsig("SHORT"))
    market, sl, tp = fake.created
    assert market["side"] == "sell" and sl["side"] == "buy" and tp["side"] == "buy"
    assert sl["params"]["stopPrice"] == 102.0 and tp["params"]["stopPrice"] == 96.0 and pos.direction == "SHORT"


async def test_amount_respects_precision_floor(env):
    ex, fake = make(env, price=33333.0)
    await ex.execute_signal(tsig(usd=1000.0))               # 0.0300003... -> 0.030
    assert fake.created[0]["amount"] == 0.030


async def test_order_below_min_notional_is_rejected_locally(env):
    ex, fake = make(env, min_cost=100.0)
    assert await ex.execute_signal(tsig(usd=50.0)) is None
    assert fake.created == [] and not ex.positions


async def test_order_below_min_amount_is_rejected_locally(env):
    ex, fake = make(env, price=100000.0, min_amount=0.01)
    assert await ex.execute_signal(tsig(usd=500.0)) is None  # 0.005 < 0.01
    assert fake.created == []


async def test_instrument_not_on_binance_is_skipped(env):
    ex, fake = make(env)
    assert await ex.execute_signal(tsig(instrument="NQ")) is None
    assert fake.created == []


async def test_failed_stop_placement_flattens_the_position(env):
    db, mgr = env
    ex, fake = make(env)
    fake.fail_types["STOP_MARKET"] = Exception("exchange says no")
    assert await ex.execute_signal(tsig("LONG")) is None
    assert not ex.positions and fake.contracts == 0.0                      # flattened, not left naked
    flatten = fake.created[-1]
    assert flatten["type"] == "market" and flatten["side"] == "sell" and flatten["params"]["reduceOnly"] is True
    assert db.trades == [] and mgr.stats["open_positions"] == 0


async def test_failed_stop_and_failed_flatten_keeps_tracking_the_position(env):
    ex, fake = make(env)
    fake.fail_types["STOP_MARKET"] = Exception("no stop")

    orig = fake.create_order

    async def flaky(symbol, type_, side, amount, price=None, params=None):
        if (params or {}).get("reduceOnly") and type_ == "market":
            raise Exception("network down")
        return await orig(symbol, type_, side, amount, price, params)

    fake.create_order = flaky
    assert await ex.execute_signal(tsig()) is None
    assert len(ex.positions) == 1                                            # still tracked so close_all can retry


async def test_missing_take_profit_is_tolerated(env):
    ex, fake = make(env)
    fake.fail_types["TAKE_PROFIT_MARKET"] = Exception("tp rejected")
    pos = await ex.execute_signal(tsig())
    assert pos is not None and ex._orders[pos.id]["sl"] and ex._orders[pos.id]["tp"] is None


async def test_exchange_errors_never_escape_execute_signal(env):
    ex, fake = make(env)
    fake.fail["fetch_ticker"] = RuntimeError("timeout")
    assert await ex.execute_signal(tsig()) is None
    fake.fail.clear()
    fake.fail["create_order"] = RuntimeError("503")
    assert await ex.execute_signal(tsig()) is None
    assert not ex.positions


async def test_unfilled_entry_is_cancelled(env):
    ex, fake = make(env)

    async def never_fills(symbol, type_, side, amount, price=None, params=None):
        fake._n += 1
        o = {"id": f"x{fake._n}", "status": "open", "filled": 0.0}
        fake.open_orders[o["id"]] = dict(o)
        return o

    fake.create_order = never_fills
    assert await ex.execute_signal(tsig()) is None
    assert fake.cancelled and not ex.positions


# ═══ exits ════════════════════════════════════════════════════════

async def test_close_position_is_reduce_only_cancels_orders_and_books_pnl(env):
    db, mgr = env
    ex, fake = make(env)
    pos = await ex.execute_signal(tsig("LONG", usd=1000.0))
    sl_id, tp_id = ex._orders[pos.id]["sl"], ex._orders[pos.id]["tp"]
    fake.price = 101.0
    pnl = await ex.close_position(pos.id, "MANUAL")
    exit_order = fake.created[-1]
    assert exit_order["type"] == "market" and exit_order["side"] == "sell" and exit_order["params"]["reduceOnly"] is True
    assert {sl_id, tp_id} <= set(fake.cancelled)
    assert pnl == pytest.approx(10.0 - 0.01 - 0.01)                           # gross minus entry and exit fees
    assert ex.equity == pytest.approx(1000.0 + pnl) and ex.realized_pnl == pytest.approx(pnl)   # 1000 = fake balance
    assert not ex.positions and db.closed[0][4] == "MANUAL" and mgr.stats["open_positions"] == 0
    assert await ex.close_position("nope") is None


async def test_close_when_exchange_already_flat_books_the_filled_stop(env):
    db, _ = env
    ex, fake = make(env)
    pos = await ex.execute_signal(tsig("LONG"))
    fake.trigger(ex._orders[pos.id]["sl"], 98.0)                               # stop filled on the exchange
    pnl = await ex.close_position(pos.id, "MANUAL")                            # reduce-only market is rejected
    assert pnl is not None and pnl < 0 and not ex.positions
    assert db.closed[0][4] == "STOP_LOSS"
    assert ex._orders == {}


async def test_failed_close_keeps_position_and_restores_the_stop(env):
    ex, fake = make(env)
    pos = await ex.execute_signal(tsig("LONG"))
    old_sl = ex._orders[pos.id]["sl"]
    fake.fail_types["market"] = RuntimeError("503")                            # the exit order fails, others work
    assert await ex.close_position(pos.id) is None
    assert pos.id in ex.positions
    new_sl = ex._orders[pos.id]["sl"]
    assert new_sl != old_sl and new_sl in fake.open_orders                     # protection re-established after the cancel
    assert fake.open_orders[new_sl]["type"] == "STOP_MARKET"


async def test_close_all(env):
    db, mgr = env
    ex, fake = make(env)
    await ex.execute_signal(tsig("LONG", usd=500.0))
    fake.price = 102.0
    total = await ex.close_all("EMERGENCY")
    assert total == pytest.approx(10.0 - 0.02, abs=1e-6) and not ex.positions
    assert mgr.stats["open_positions"] == 0


async def test_update_prices_books_a_stop_that_filled_on_the_exchange(env):
    db, _ = env
    ex, fake = make(env)
    pos = await ex.execute_signal(tsig("LONG"))
    sl_id, tp_id = ex._orders[pos.id]["sl"], ex._orders[pos.id]["tp"]
    fake.trigger(sl_id, 97.5)
    await ex.update_prices()
    assert not ex.positions and db.closed[0][4] == "STOP_LOSS" and db.closed[0][1] == 97.5
    assert tp_id in fake.cancelled                                             # survivor cancelled (no OCO on futures)


async def test_update_prices_books_a_target_that_filled_on_the_exchange(env):
    db, _ = env
    ex, fake = make(env)
    pos = await ex.execute_signal(tsig("SHORT"))
    fake.trigger(ex._orders[pos.id]["tp"], 96.0)
    await ex.update_prices()
    assert db.closed[0][4] == "TAKE_PROFIT" and db.closed[0][2] > 0


async def test_software_backstop_closes_when_price_crosses_the_stop(env):
    db, _ = env
    ex, fake = make(env)
    await ex.execute_signal(tsig("LONG"))
    fake.price = 97.0                                                          # through the 98 stop, exchange silent
    await ex.update_prices()
    assert not ex.positions and db.closed[0][4] == "STOP_LOSS"
    assert fake.created[-1]["params"]["reduceOnly"] is True


async def test_max_duration_closes(env, monkeypatch):
    db, _ = env
    ex, fake = make(env)
    await ex.execute_signal(tsig("LONG"))
    monkeypatch.setattr(cfg, "MAX_TRADE_DURATION_SEC", 0)
    await ex.update_prices()
    assert db.closed[0][4] == "MAX_DURATION"


async def test_trailing_stop_replaces_exchange_stop_new_first_then_cancel_old(env, monkeypatch):
    monkeypatch.setattr(cfg, "ENABLE_TRAILING_STOP", True)
    ex, fake = make(env)
    pos = await ex.execute_signal(tsig("LONG", sl=2.0, tp=10.0))
    old_sl = ex._orders[pos.id]["sl"]
    fake.price = 101.0                                                         # +1% > 0.3% activation
    await ex.update_prices()
    new_sl = ex._orders[pos.id]["sl"]
    assert new_sl != old_sl and old_sl in fake.cancelled and new_sl in fake.open_orders
    assert fake.open_orders[new_sl]["stopPrice"] == pytest.approx(round(101.0 * (1 - cfg.TRAILING_STOP_DISTANCE_PCT / 100), 2))


async def test_update_prices_and_close_all_survive_exchange_outages(env):
    ex, fake = make(env)
    await ex.execute_signal(tsig("LONG"))
    for key in ("fetch_positions", "fetch_ticker"):
        fake.fail[key] = RuntimeError("down")
    await ex.update_prices()                                                   # must not raise
    fake.fail.clear()
    fake.fail["create_order"] = RuntimeError("down")
    assert await ex.close_all() == 0.0 and len(ex.positions) == 1


# ═══ startup reconciliation ═══════════════════════════════════════

async def test_initialize_pulls_balance_and_marks_ready(env):
    ex, fake = make(env, balance=2500.0)
    await ex.initialize()
    assert ex._ready and ex.equity == 2500.0 and ex.starting_equity == 2500.0
    assert ex.get_status()["starting_equity"] == 2500.0


async def test_initialize_failure_does_not_raise_and_retries_later(env):
    ex, fake = make(env)
    fake.fail["load_markets"] = RuntimeError("down")
    await ex.initialize()
    assert not ex._ready
    fake.fail.clear()
    assert await ex.execute_signal(tsig()) is not None                         # lazy re-initialise on first use
    assert ex._ready


async def test_reconcile_adopts_unknown_exchange_position_and_adds_a_stop(env):
    db, mgr = env
    ex, fake = make(env)
    fake.preset_positions = [{"symbol": "BTC/USDT:USDT", "contracts": 0.5, "side": "long", "entryPrice": 100.0}]
    await ex.initialize()
    assert len(ex.positions) == 1
    pos = next(iter(ex.positions.values()))
    assert pos.direction == "LONG" and pos.quantity == 0.5 and pos.instrument == "BTC"
    sl = fake.created[-1]
    assert sl["type"] == "STOP_MARKET" and sl["params"]["reduceOnly"] is True and sl["side"] == "sell"
    assert mgr.stats["open_positions"] == 1 and mgr.stats["daily_trade_count"] == 0     # adopted, not a new trade
    assert db.trades[0]["id"] == pos.id


async def test_reconcile_uses_db_row_and_existing_exchange_stop(env):
    db, mgr = env
    db.open_rows = [{"id": "bn_abc", "instrument": "BTC", "direction": "LONG", "stop_loss": 97.0,
                     "take_profit": 105.0, "signal_id": "s9", "headline_text": "old headline", "entry_price": 100.0}]
    ex, fake = make(env)
    fake.preset_positions = [{"symbol": "BTC/USDT:USDT", "contracts": 1.0, "side": "long", "entryPrice": 100.0}]
    fake.open_orders["pre1"] = {"id": "pre1", "type": "STOP_MARKET", "reduceOnly": True, "stopPrice": 97.5, "algo": True}
    await ex.initialize()
    pos = ex.positions["bn_abc"]
    assert pos.stop_loss == 97.5 and pos.headline_text == "old headline"
    assert ex._orders["bn_abc"]["sl"] == "pre1" and fake.created == []         # nothing duplicated
    assert db.trades == [] and db.closed == []


async def test_reconcile_closes_stale_db_rows_with_no_exchange_position(env):
    db, _ = env
    db.open_rows = [{"id": "bn_gone", "instrument": "ETH", "direction": "SHORT", "entry_price": 50.0}]
    ex, fake = make(env)
    await ex.initialize()
    assert not ex.positions
    assert db.closed == [("bn_gone", 50.0, 0.0, 0.0, "RECONCILED_NO_POSITION")]


async def test_cleanup_closes_the_exchange(env):
    ex, fake = make(env)
    await ex.cleanup()
    assert fake.closed


# ═══ factory ═══════════════════════════════════════════════════════

def test_factory_paper_by_default_and_without_keys(monkeypatch):
    monkeypatch.setattr(cfg, "EXECUTOR_TYPE", "paper")
    assert type(executor_mod.create_executor()) is executor_mod.PaperExecutor
    monkeypatch.setattr(cfg, "EXECUTOR_TYPE", "binance")
    monkeypatch.setattr(cfg, "BINANCE_API_KEY", "")
    monkeypatch.setattr(cfg, "BINANCE_API_SECRET", "")
    assert type(executor_mod.create_executor()) is executor_mod.PaperExecutor      # refuses without keys


async def test_factory_builds_binance_executor_on_testnet_with_keys(monkeypatch):
    monkeypatch.setattr(cfg, "EXECUTOR_TYPE", "binance")
    monkeypatch.setattr(cfg, "BINANCE_LIVE_CONFIRM", "")
    monkeypatch.setattr(cfg, "BINANCE_API_KEY", "k")
    monkeypatch.setattr(cfg, "BINANCE_API_SECRET", "s")
    ex = executor_mod.create_executor()
    try:
        assert isinstance(ex, BinanceExecutor) and ex.mode == "TESTNET"
        assert "testnet" in str(ex.exchange.urls.get("api")).lower() or ex.exchange.isSandboxModeEnabled
    finally:
        await ex.cleanup()


def test_position_dataclass_unchanged():
    assert Position(id="p", signal_id="s", instrument="BTC", symbol="X", direction="LONG", entry_price=1, quantity=1,
                    position_usd=1, stop_loss=0.5, take_profit=2).to_dict()["trailing_active"] is False


# ═══ algo (trigger) orders ═════════════════════════════════════════

async def test_stop_orders_are_cancelled_fetched_and_listed_as_algo_orders(env):
    ex, fake = make(env)
    pos = await ex.execute_signal(tsig())
    sl, tp = ex._orders[pos.id]["sl"], ex._orders[pos.id]["tp"]
    assert fake.open_orders[sl]["algo"] and fake.open_orders[tp]["algo"]
    await ex.close_position(pos.id, "MANUAL")
    assert sl in fake.cancelled and tp in fake.cancelled                      # real cancels, not swallowed errors
    assert not [o for o in fake.open_orders.values() if o.get("algo")]
    assert ("BTC/USDT:USDT", {"trigger": True}) in fake.cancel_all_calls     # sweep after flattening


async def test_cancel_failures_are_logged_at_warning(env, caplog):
    import logging
    ex, fake = make(env)
    pos = await ex.execute_signal(tsig())
    fake.fail["cancel_order"] = RuntimeError("boom")
    with caplog.at_level(logging.WARNING):
        await ex._cancel_quiet(pos.symbol, "whatever")
    assert any(r.levelno >= logging.WARNING and "boom" in r.getMessage() for r in caplog.records)


# ═══ entries refused until the startup sync has succeeded ═════════

async def test_entries_refused_when_balance_unverified_but_exits_allowed(env):
    ex, fake = make(env)
    pos = await ex.execute_signal(tsig())                                      # normal entry while healthy
    assert pos is not None
    ex._ready = False
    ex._balance_ok = False
    fake.fail["fetch_balance"] = RuntimeError("down")
    n_created = len(fake.created)
    assert await ex.execute_signal(tsig("SHORT", "ETH")) is None               # no new entry
    assert len(fake.created) == n_created and not ex.balance_verified
    assert await ex.close_position(pos.id, "MANUAL") is not None               # exit still works


async def test_entry_refused_when_reconcile_fails_then_allowed_after_retry(env):
    ex, fake = make(env)
    fake.fail["fetch_positions"] = RuntimeError("down")
    assert await ex.execute_signal(tsig()) is None
    assert fake.created == [] and not ex._ready
    fake.fail.clear()
    ex._last_init_attempt = float("-inf")
    await ex.maintain()                                                        # periodic retry
    assert ex._ready
    assert await ex.execute_signal(tsig()) is not None


async def test_maintain_retries_are_throttled(env):
    ex, fake = make(env)
    fake.fail["fetch_balance"] = RuntimeError("down")
    await ex.maintain()
    fake.fail.clear()
    await ex.maintain()                                                        # too soon: still not ready
    assert not ex._ready
    ex._last_init_attempt = float("-inf")
    await ex.maintain()
    assert ex._ready


async def test_failed_balance_leaves_executor_unverified_and_baseline_unset(env):
    db, mgr = env
    ex, fake = make(env)
    fake.fail["fetch_balance"] = RuntimeError("down")
    await ex.initialize()
    assert not ex.balance_verified and not ex._ready
    assert mgr._baseline_known is False
    fake.fail.clear()
    ex._last_init_attempt = float("-inf")
    await ex.maintain()
    assert ex.balance_verified and mgr._baseline_known and mgr._day_start_equity == 1000.0


async def test_retried_reconcile_does_not_double_adopt(env):
    db, mgr = env
    ex, fake = make(env)
    fake.preset_positions = [{"symbol": "BTC/USDT:USDT", "contracts": 0.5, "side": "long", "entryPrice": 100.0}]
    await ex.initialize()
    await ex.reconcile()
    assert len(ex.positions) == 1


async def test_unverified_start_equity_is_not_persisted():
    from signal_manager import SignalManager as SM
    saved = []

    class DB:
        async def get_risk_state(self, day):
            return None

        async def save_risk_state(self, day, pnl, n, start):
            saved.append(start)

    import signal_manager as smm
    orig = smm.get_db

    async def _db():
        return DB()
    smm.get_db = _db
    try:
        m = SM()
        await m.load_state(None)                       # balance unverified: nothing recorded
        await m.flush()
        assert saved == [None]
        await m.ensure_baseline(2500.0)
        assert saved[-1] == 2500.0
        await m.ensure_baseline(9999.0)                # never overwrites an established baseline
        assert m._day_start_equity == 2500.0
    finally:
        smm.get_db = orig


# ═══ hedge mode and partial entry fills ═══════════════════════════

async def test_hedge_mode_orders_use_position_side_instead_of_reduce_only(env):
    ex, fake = make(env)
    fake.hedged = True
    pos = await ex.execute_signal(tsig())
    assert pos is not None
    assert all("reduceOnly" not in c["params"] and c["params"]["positionSide"] == "LONG" for c in fake.created)
    assert await ex.close_position(pos.id, "MANUAL") is not None
    assert fake.contracts == 0
    assert all(c["params"].get("positionSide") == "LONG" for c in fake.created)


async def test_hedge_mode_detection_failure_blocks_entries(env):
    ex, fake = make(env)
    fake.fail["fetch_position_mode"] = RuntimeError("down")
    assert await ex.execute_signal(tsig()) is None and fake.created == []


async def test_one_way_mode_still_uses_reduce_only(env):
    ex, fake = make(env)
    await ex.execute_signal(tsig())
    stops = [c for c in fake.created if c["type"] != "market"]
    assert stops and all(c["params"]["reduceOnly"] is True and "positionSide" not in c["params"] for c in stops)


async def test_partial_entry_fill_cancels_remainder_and_protects_filled_size(env):
    ex, fake = make(env)
    orig = fake.create_order

    async def partial(symbol, type_, side, amount, price=None, params=None):
        params = params or {}
        if type_ != "market" or params.get("reduceOnly"):
            return await orig(symbol, type_, side, amount, price, params)
        fake._n += 1
        oid = f"p{fake._n}"
        half = float(amount) / 2
        fake.contracts += half
        fake.entry = fake.price
        fake.open_orders[oid] = {"id": oid, "status": "open", "type": "market", "filled": half, "algo": False,
                                 "average": fake.price, "symbol": symbol}
        return {"id": oid, "status": "open", "filled": half, "remaining": half, "average": fake.price}

    fake.create_order = partial
    pos = await ex.execute_signal(tsig(usd=1000.0))
    assert pos is not None and pos.quantity == pytest.approx(5.0)               # 10 requested, 5 filled
    assert any(o.startswith("p") for o in fake.cancelled)                        # remainder cancelled
    stops = [c for c in fake.created if c["type"] in ("STOP_MARKET", "TAKE_PROFIT_MARKET")]
    assert stops and all(c["amount"] == pytest.approx(5.0) for c in stops)
