"""
The trading loop, event-driven over websockets.

Event sources, all arriving on one queue:
    Tick          every second -- drives proximity alerts to TP/SL
    BarClosed     drives strategy decisions
    OrderUpdate   real fills from the user-data stream
    StreamStale   connected-but-silent socket, treated as an outage

Ordering discipline is unchanged from the polling version: reconcile, gate on
risk, only then ask the strategy, then size, then place entry AND stop. A
position is never opened without its protective stop.
"""

from __future__ import annotations

import json
import logging
import math
import time
from collections import deque
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

from .binanceapi import Binance, BinanceError
from .dashboard import Dashboard, generate_token
from .filters import SymbolRules
from .notify import Event, Notifier
from .portfolio import allocate
from .positions import RISK_UNKNOWN, ActivePosition
from .regime import efficiency_ratio, realised_vol_pct
from .risk import KILL_FILE, RiskManager
from .state import State, client_order_id, reconcile
from .telegram_control import TelegramControl
from .stream import BarClosed, Disconnected, MarketStream, OrderUpdate, StreamStale, Tick
from .strategies import build
from .strategies.base import Bar
from .strategies.trend_atr import atr as true_range
from .context import closed_closes, trend_direction
from .journal import SupervisorReview, TradeJournal, describe as describe_review, position_report
from .protect import plan_protection, stop_room
from .supervise import Reading, supervise
from .targets import TargetSchedule, format_duration, seconds_to_day_end

log = logging.getLogger("engine")

#: RestartSec in the systemd unit. Only used to set expectations in the message
#: a /restart sends back, so being a few seconds out is harmless.
RESTART_DELAY_HINT = 15

#: systemd's start rate limit, mirrored from deploy/trading-bot.service
#: (StartLimitIntervalSec and StartLimitBurst). Unlike RESTART_DELAY_HINT
#: these are load-bearing, so tests assert the unit file still agrees with
#: them -- a silent drift here hands out a restart budget that does not exist.
START_LIMIT_INTERVAL = 300
START_LIMIT_BURST = 5

#: How many of those starts /restart may spend. The rest are held back for
#: crash recovery, because systemd counts every start against one budget and
#: does not care which were deliberate. Spending the last one is not a
#: throttle you can wait out: the unit enters `failed` and stays down until
#: someone runs `systemctl reset-failed` -- from a shell, which is exactly
#: what a Telegram-only operator does not have. Refusing the fourth restart
#: costs a minute; allowing it can cost the whole session.
RESTART_BUDGET = START_LIMIT_BURST - 2

#: Timestamps of restarts this bot asked for, kept across the restart itself.
#: In data/ because ProtectSystem=strict leaves that as one of the few
#: writable paths.
RESTART_LEDGER = Path(__file__).resolve().parent.parent / "data" / "restarts.json"


def recent_restarts(now: float, path: Path = RESTART_LEDGER) -> list[float]:
    """Deliberate restarts still inside systemd's rate-limit window.

    A missing or corrupt ledger reads as empty rather than raising: losing the
    history spends budget the bot did not know it had, which is survivable,
    while an exception here would take down the command loop.
    """
    try:
        stamps = json.loads(path.read_text())
    except (OSError, ValueError):
        return []
    if not isinstance(stamps, list):
        return []
    # Clock changes can leave stamps in the future; treat them as current
    # rather than trusting them to expire.
    return [float(t) for t in stamps
            if isinstance(t, (int, float)) and now - float(t) < START_LIMIT_INTERVAL]


def record_restart(now: float, path: Path = RESTART_LEDGER) -> None:
    """Charge one start against the budget. Best effort -- a restart that
    cannot be written down is still better than one that does not happen."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(recent_restarts(now, path) + [now]))
    except OSError as e:
        log.warning("could not record the restart in %s: %s", path, e)


# The KILL file used to raise a KillSwitch exception from emergency_check().
# That was worse than the bug it replaced: KillSwitch subclasses Exception, and
# the trading loop catches `Exception` per iteration to survive transient
# errors -- so the kill would have been logged as "unhandled error, continuing"
# and the bot would have kept trading. The kill is now plain state, acted on
# inline and checked by the loop. (QA R2)

RECONCILE_SECONDS = 60
# How long a manual close waits for its fills to show up in userTrades before
# booking what is there. A market order is acknowledged before it is listed.
FILL_WAIT_ATTEMPTS = 4
FILL_WAIT_SECONDS = 0.5
CLOCK_RESYNC_SECONDS = 1800   # a long-running process drifts; startup-only was not enough


class Engine:
    # Class-level defaults for the tracking counters. Test harnesses (ours and
    # the QA probes) build a partial Engine with object.__new__ to drive one
    # method in isolation; without these, reconcile_position and the dry-run
    # simulator raise AttributeError instead of exercising the logic. They are
    # plain immutable defaults, so no state is shared between instances.
    _flat_reconciles = 0
    _entry_placed_at = 0.0
    _dry_pending: dict = None
    _last_guard = 0.0
    _last_publish = 0.0
    _last_heartbeat = 0.0
    _last_reconcile = 0.0
    _stopping = False
    _stop_reason = ""
    #: Exit code run() hands back to systemd. `Restart=on-failure` in the unit
    #: is what turns this into process control: 0 leaves the bot down, any
    #: non-zero code brings it back after RestartSec. That is the only lever
    #: available -- NoNewPrivileges and the @privileged syscall filter mean the
    #: bot cannot call systemctl on itself.
    _exit_code = 0
    #: False when the loop is being left by a request that has NOT already done
    #: the exchange work, so shutdown() still cancels resting orders.
    _stop_exchange_done = True
    #: Where deliberate restarts are counted. An attribute rather than a
    #: constant so a test can spend the budget without touching the real one.
    restart_ledger = RESTART_LEDGER
    _seq = 0
    position_amt = 0.0
    last_prices: dict = None
    scanner = None
    signals = None
    equity = 0.0
    actual_equity = 0.0
    last_price = 0.0
    aggressive_profile = None
    _rules_cache: dict = None
    _exchange_info = None
    _prepared: set = None
    #: bot/gainer.py's GainerMiner when gainer.enabled, else None
    gainer = None
    #: bot/squeeze.py's SqueezeTrader when squeeze.enabled, else None
    squeeze = None
    #: Net realised P&L booked since this process started, and when it did.
    #: In memory on purpose: "since the last restart" resets with the process.
    session_realized = 0.0
    session_started = 0.0
    #: bot/journal.py, created in __init__ (None in tests built without it)
    journal = None
    review = None
    _last_review_check = 0.0
    _last_position_report = 0.0

    def __init__(self, cfg):
        self.cfg = cfg
        self.api = Binance(cfg.api_key, cfg.api_secret, testnet=cfg.testnet)
        self.state = State.load()
        self.risk = RiskManager(cfg, self.state)
        self.session_realized = 0.0
        self.session_started = time.time()
        self.journal = TradeJournal()
        self.review = SupervisorReview()
        self._last_position_report = time.time()
        self.strategy = build(cfg.strategy, cfg.params)
        self.notify = Notifier.from_config(cfg)
        self.schedule = TargetSchedule.from_config(cfg.targets)
        self.rules: SymbolRules | None = None
        self.stream: MarketStream | None = None
        #: symbol -> ActivePosition. The single-position path is the one-entry
        #: case of this, so there is no parallel code for the two modes.
        self._book: dict[str, ActivePosition] = {}
        self._rules_cache: dict = {}
        self._prepared: set = set()
        self._exchange_info = None
        self.scanner = None
        self.last_price = 0.0
        self.equity = 0.0
        self.bars: list[Bar] = []
        self._seq = self.state.total_trades
        self._last_reconcile = 0.0
        self._last_heartbeat = time.time()
        self._last_publish = 0.0
        self._last_guard = 0.0
        self._last_price_poll = 0.0
        self.events: deque = deque(maxlen=40)
        self.position_amt = 0.0
        self.last_prices: dict[str, float] = {}
        self._entry_placed_at = 0.0
        #: symbol -> resting dry-run entry. A single slot dropped every entry
        #: but the last as soon as the portfolio opened more than one.
        self._dry_pending: dict[str, ActivePosition] = {}
        self._flat_reconciles = 0
        self._stopping = False
        self._stop_reason = ""
        self._exit_code = 0
        self._stop_exchange_done = True
        self.dashboard: Dashboard | None = None
        self.telegram: TelegramControl | None = None
        from .signals import SignalChannel
        self.signals = SignalChannel(cfg.telegram_token, cfg.signal_chat_id)
        self.notify.listener = self._record_event
        self.notify.context = self.mode_line
        gcfg = getattr(cfg, "gainer", None)
        if gcfg is not None and gcfg.enabled:
            from .gainer import GainerMiner
            self.gainer = GainerMiner(self, gcfg)
        scfg = getattr(cfg, "squeeze", None)
        if scfg is not None and scfg.enabled:
            from .squeeze import SqueezeTrader
            self.squeeze = SqueezeTrader(self, scfg)

    # ------------------------------------------------------------ dashboard
    # ------------------------------------------------------------- the book
    #: A mutable class attribute would be SHARED by every Engine built with
    #: object.__new__, so the default is a sentinel and the property
    #: materialises a per-instance dict on first use.
    _book: dict | None = None

    @property
    def book(self) -> dict:
        if self._book is None:
            self._book = {}
        return self._book

    @book.setter
    def book(self, value: dict) -> None:
        self._book = dict(value or {})

    @property
    def active(self) -> "ActivePosition | None":
        """
        The single open position, or None.

        Kept as a view over the book so every existing call site and test goes
        on working untouched while the book is the real storage underneath.
        With more than one position open it returns the first, which only
        happens in portfolio mode where callers use the book directly.
        """
        return next(iter(self.book.values()), None)

    @active.setter
    def active(self, position) -> None:
        if position is None:
            self.book = {}
        else:
            self.book = {position.symbol: position}

    def position_for(self, symbol: str) -> "ActivePosition | None":
        return self.book.get(symbol)

    def opened_ms_for(self, symbol: str, amt: float = 0.0) -> int:
        """
        When the position currently open on `symbol` was first opened.

        The exchange reports a position's updateTime, which is its LAST change
        -- on a position that was added to, that is not the opening fill, and
        booking realised P&L from it would miss the entry and its commission.
        So walk the fills forward instead and keep the timestamp of whichever
        one last took the running quantity away from flat.

        Returns 0 when it cannot be determined; the caller falls back.

        With amt (the signed positionAmt now open), walk BACKWARD from it
        instead: the fill that brings the running quantity back to flat is the
        opening fill. userTrades without a start time returns only the last 7
        days, so a forward walk can start mid-way through an earlier round trip
        whose opening buy fell outside the window; its closing sell then looks
        like an opening, and that earlier trade's P&L is booked onto this one
        (EULUSDT, 2026-12-08: -5.27 booked for a -1.58 trade).
        """
        try:
            fills = self.api.user_trades(symbol)
        except BinanceError as e:
            log.warning("could not date the open position on %s: %s", symbol, e)
            return 0

        if amt:
            running = float(amt)
            for f in sorted(fills, key=lambda r: int(r.get("time") or 0), reverse=True):
                try:
                    qty = float(f["qty"])
                    when = int(f["time"])
                except (KeyError, TypeError, ValueError):
                    continue
                running -= qty if f.get("side") == "BUY" else -qty
                if abs(running) < 1e-9 * max(1.0, abs(float(amt))):
                    return when
            return 0

        running, opened = 0.0, 0
        for f in sorted(fills, key=lambda r: int(r.get("time") or 0)):
            try:
                qty = float(f["qty"])
                when = int(f["time"])
            except (KeyError, TypeError, ValueError):
                continue
            if abs(running) < 1e-9:
                opened = when                   # this fill starts a position
            running += qty if f.get("side") == "BUY" else -qty
            if abs(running) < 1e-9:
                opened = 0                      # and that position is closed
        return opened

    #: A stop this close to entry, as a fraction of price, is a stop that has
    #: already been walked to break even -- not an original. Real stops on this
    #: account have ranged 0.88% to 12.1%; the round-trip cost buffer the
    #: supervisor parks a break-even stop at is 0.15%. 0.4% sits clear of both.
    ADOPTED_BREAKEVEN_PCT = 0.4

    def adopted_risk(self, entry: float, stop: float, symbol: str = "?") -> float:
        """
        1R for a position being adopted, or RISK_UNKNOWN when it cannot be.

        The stop resting on the exchange is the only risk figure a restart can
        see, and it is the ORIGINAL one only if nothing has moved it. Once the
        supervisor has walked it to break even the gap to entry is ~0, and
        pinning 1R to it does not preserve the trade's risk, it destroys it:
        UAIUSDT was re-adopted on 2026-09-12 with a stop 0.1% from entry, so
        1R read 0.0008 instead of 0.0671 and the supervisor reported a 0.6R
        trade as "peak reached 19.70R".

        There is no way to reconstruct the real number from the exchange, so
        this does not invent one. On RISK_UNKNOWN supervise() stands down and
        the exchange-side stop and take-profit run the position -- which is
        exactly what was protecting it while the bot was down.
        """
        if entry <= 0 or stop <= 0:
            return RISK_UNKNOWN
        gap = abs(entry - stop)
        if gap / entry * 100.0 < self.ADOPTED_BREAKEVEN_PCT:
            log.warning("%s adopted with a stop %.3f%% from entry: that is a "
                        "break-even stop, not an original, so 1R is unknown "
                        "and the supervisor stands down on this position",
                        symbol, gap / entry * 100.0)
            return RISK_UNKNOWN
        return gap

    @staticmethod
    def protective_legs(orders: list) -> tuple[dict | None, dict | None]:
        """(stop, take-profit) among one symbol's open orders, None if absent.

        A TRAILING_STOP_MARKET counts as the stop. The entry is a plain LIMIT,
        so it is never mistaken for either.
        """
        stop_o = tp_o = None
        for o in orders:
            kind = (o.get("type") or "").upper()
            if "TAKE_PROFIT" in kind:
                tp_o = tp_o or o
            elif "STOP" in kind:
                stop_o = stop_o or o
        return stop_o, tp_o

    def is_manual(self, symbol: str) -> bool:
        """manual_trades.symbols: the user's own positions, never touched."""
        mt = getattr(self.cfg, "manual_trades", None)
        return bool(mt and symbol in (mt.symbols or ()))

    def adopt_row(self, row: dict, orders: list) -> ActivePosition:
        """Track one position the exchange holds, from its row in positions()
        and that symbol's open orders. See adopt_open_positions."""
        symbol = row["symbol"]
        amt = float(row["positionAmt"])
        stop_o, tp_o = self.protective_legs(orders)

        def price_of(o):
            try:
                return float(o.get("stopPrice") or 0.0) if o else 0.0
            except (TypeError, ValueError):
                return 0.0

        pos = ActivePosition(
            symbol=symbol,
            side="BUY" if amt > 0 else "SELL",
            entry=float(row.get("entryPrice") or 0.0),
            stop=price_of(stop_o),
            take_profit=price_of(tp_o),
            qty=abs(amt),
            # Synthetic, and deliberately not empty: reconcile_position
            # intersects these ids with the open-order list, and a blank
            # would collide with any order whose id failed to normalise.
            entry_order_id=f"adopted-{symbol}",
            stop_order_id=(stop_o or {}).get("clientOrderId", ""),
            tp_order_id=(tp_o or {}).get("clientOrderId", ""),
            tag=f"adopted-{symbol}",
            opened_ms=(self.opened_ms_for(symbol, amt)
                       or int(row.get("updateTime") or 0)),
            # 1R, or RISK_UNKNOWN -- see adopted_risk above. The stop as
            # adopted is pinned too, but it is consulted only when the gap
            # is still a plausible original.
            # ref_level stays 0: the strategy that opened this position is
            # not around to say what it broke, so the failed-breakout rule
            # stays off for adopted trades.
            initial_stop=price_of(stop_o),
            initial_target=price_of(tp_o),
            initial_risk=self.adopted_risk(
                float(row.get("entryPrice") or 0.0), price_of(stop_o),
                symbol),
            # The exchange says this position is open, so it is.
            filled=True)
        self.book[symbol] = pos
        # Margin type and leverage are already whatever this position was
        # opened with, and Binance rejects changing either while it is
        # open. Marking it prepared skips a call that can only fail.
        if getattr(self, "_prepared", None) is not None:
            self._prepared.add(symbol)
        log.warning("adopted %s %s %g @ %.6f (stop %.6f, tp %.6f)",
                    symbol, pos.side, pos.qty, pos.entry, pos.stop,
                    pos.take_profit)
        return pos

    def adopt_open_positions(self) -> int:
        """
        Rebuild the book from what the exchange says is actually open.

        The book lived in memory only, and startup reconciled cfg.symbol alone.
        So a restart -- including the automatic one after a crash -- forgot
        every scanner-opened position still running: no close alert, its P&L
        never booked, and, because the slot it occupied was forgotten with it,
        the scanner was free to open a second position alongside the first.
        The protective stop survived, since it lives on the exchange, so the
        money stayed covered; the bot's picture of it did not.

        Adoption is deliberately not a halt. A position found without a stop is
        reported loudly and kept, because adopting it is what stops the bot
        stacking another trade on top of it -- refusing to start would leave it
        both unprotected and untracked, which is strictly worse.
        """
        if self.cfg.dry_run:
            return 0
        try:
            live = [r for r in self.api.positions()
                    if float(r.get("positionAmt") or 0.0) != 0.0
                    and not self.is_manual(r.get("symbol", ""))]
            orders = list(self.api.open_orders()) + list(self.api.open_algo_orders())
        except BinanceError as e:
            log.error("could not read open positions to adopt: %s", e)
            return 0
        if not live:
            return 0

        by_symbol: dict[str, list] = {}
        for o in orders:
            by_symbol.setdefault(o.get("symbol", ""), []).append(o)

        unprotected = []
        for row in live:
            pos = self.adopt_row(row, by_symbol.get(row["symbol"], []))
            if not pos.stop:
                unprotected.append(pos.symbol)

        lines = "\n".join(
            f"  {p.symbol} {p.side} {p.qty:g} @ {p.entry:,.6f}"
            + ("  NO STOP" if not p.stop else f"  SL {p.stop:,.6f}")
            for p in self.book.values())
        self.notify.send(
            Event.DAILY_SUMMARY,
            f"Resumed tracking {len(live)} position(s) already open:\n{lines}")

        if unprotected:
            log.critical("adopted position(s) with NO protective stop: %s",
                         ", ".join(unprotected))
            fix = ("The protection watchdog will place a stop and take-profit "
                   "within a minute." if self.cfg.supervise.protect.watch.enabled
                   else "Close it or set a stop by hand.")
            self.notify.send(
                Event.ERROR,
                f"{', '.join(unprotected)} is open with NO stop on the "
                f"exchange. It is tracked, so nothing new will be stacked on "
                f"it, but it is not protected. {fix}")
        return len(live)

    def realized_from_exchange(self, pos: ActivePosition,
                               expect_order_id=None) -> float | None:
        """
        What this position actually made, read back from the exchange's fills.

        Realised P&L was booked in exactly one place: on_order, which is fed by
        the user-data websocket. With realtime false there is no websocket, so
        a stop or take-profit filling -- how almost every trade here ends --
        moved nothing. realized_today sat at 0.00 while the balance changed
        under it, /pnl showed 0% of target forever, the daily target could
        never fire, and no "closed" alert was ever sent.

        Returns None when the exchange cannot be asked; the caller then
        releases the position without inventing a number.

        Commission is subtracted. The gross realizedPnl is not what the account
        gained: this trade grossed 0.1626 and netted 0.1520 after 0.0106 of
        fees, and the balance moved by the latter. On a $2.45 account against a
        $2/day target that difference is not a rounding detail.

        expect_order_id is the closing order we just sent. Its fills can lag
        the order acknowledgement by a moment, and booking before they land
        would credit only the entry commission. Wait briefly for them; after
        that, book what is there rather than never booking at all.
        """
        for attempt in range(FILL_WAIT_ATTEMPTS):
            try:
                fills = self.api.user_trades(pos.symbol, start_ms=pos.opened_ms or None)
            except BinanceError as e:
                log.error("could not read %s fills to book realised P&L: %s",
                          pos.symbol, e)
                return None
            if expect_order_id is None or any(
                    str(f.get("orderId")) == str(expect_order_id) for f in fills):
                break
            if attempt + 1 < FILL_WAIT_ATTEMPTS:
                time.sleep(FILL_WAIT_SECONDS)
        else:
            log.warning("%s: close order %s not in the fills yet; booking "
                        "what is there", pos.symbol, expect_order_id)

        total = 0.0
        for f in fills:
            try:
                if pos.opened_ms and int(f.get("time", 0)) < pos.opened_ms:
                    continue
                total += float(f.get("realizedPnl") or 0.0)
                # Fees in BNB do not come out of the USDT balance, so counting
                # them here would understate a trade that was actually flat.
                if f.get("commissionAsset") == "USDT":
                    total -= float(f.get("commission") or 0.0)
            except (TypeError, ValueError):
                continue
        return total

    def book_close(self, pos: ActivePosition, how: str,
                   expect_order_id=None) -> float | None:
        """
        Credit a finished trade's realised P&L and count it. Returns the P&L,
        or None when the exchange could not be asked.

        Nothing in here may raise: every caller releases the position straight
        afterwards, and a slot that is never freed is worse than a P&L figure
        that is never booked.

        total_trades is counted here in polling mode because record_fill is
        only reached from on_order, i.e. the websocket. With realtime false it
        never ran, and total_trades read 0 after a week of live trading.
        """
        try:
            pnl = self.realized_from_exchange(pos, expect_order_id=expect_order_id)
            if pnl is None:
                return None
            self.state.realized_today += pnl
            self.note_realized(pnl)
            self.after_close(pos, how, pnl)
            if not self.cfg.realtime:
                self.state.total_trades += 1
            self.state.save()
            log.info("%s closed %s for %+.4f USDT (realised today %+.4f)",
                     pos.symbol, how, pnl, self.state.realized_today)
            return pnl
        except Exception:
            log.exception("could not book the close of %s", pos.symbol)
            return None

    def book_exchange_close(self, pos: ActivePosition) -> None:
        """
        Record a position that the exchange closed while we were not looking.

        Nothing in here may raise. The caller releases the position -- frees
        its slot -- immediately afterwards, and a slot that is never freed is
        worse than a P&L figure that is never booked: with one slot configured,
        one stuck entry stops the bot trading entirely, silently, until someone
        restarts it. Bookkeeping is best-effort; releasing is not.
        """
        try:
            pnl = self.book_close(pos, "exchange-side")
            if pnl is None:
                return
            prog = self.progress()
            self.notify.send(
                Event.TP_HIT if pnl >= 0 else Event.SL_HIT,
                f"{pos.symbol} closed for {pnl:+.2f} USDT\n{prog}\n"
                f"equity ${self.equity:,.2f}",
                symbol=pos.symbol)
            self.check_target_reached()
        except Exception:
            log.exception("could not book the close of %s; releasing it anyway",
                          pos.symbol)

    def release(self, symbol: str) -> None:
        """Forget ONE position and free its slot. Never touches the others."""
        p = self.book.pop(symbol, None)
        if p is not None:
            self.notify.clear_position_alerts(p.tag)
            # Only a trade that happened starts a cooldown: an entry that
            # rested and was cancelled never took the move being chased.
            if p.filled and getattr(p, "strategy", "") not in ("gainer", "squeeze"):
                self.note_exit(symbol)
        if self.stream is not None and symbol != self.cfg.symbol:
            self.stream.remove_symbol(symbol)

    def note_exit(self, symbol: str, now_ms: int | None = None) -> None:
        """Remember when `symbol` last closed, for the coin cooldown."""
        now_ms = int(time.time() * 1000) if now_ms is None else now_ms
        exits = self.state.last_exit_ms
        # A day covers any sensible cooldown; older entries only grow the file.
        for s in [s for s, t in exits.items() if now_ms - t > 86_400_000]:
            del exits[s]
        exits[symbol] = now_ms
        self.state.save()

    def cooling_down(self, symbol: str, now_ms: int | None = None) -> float:
        """Minutes left before `symbol` may be opened again; 0 = free."""
        minutes = self.cfg.context.entry.coin_cooldown_minutes
        last = self.state.last_exit_ms.get(symbol)
        if minutes <= 0 or not last:
            return 0.0
        now_ms = int(time.time() * 1000) if now_ms is None else now_ms
        return max(0.0, minutes - (now_ms - last) / 60_000)

    def prepare_symbol(self, symbol: str) -> bool:
        """
        Set ISOLATED margin and the configured leverage before this symbol's
        first order. Once per symbol, cached.

        Margin mode and leverage were configured at startup for cfg.symbol
        alone. Every scanner-opened symbol therefore inherited the ACCOUNT
        DEFAULT -- on Binance futures typically cross margin at 20x. Cross is
        the dangerous half: isolated caps a position's loss at its own margin,
        while cross lets one bad position reach the whole balance and take the
        rest of the book with it. That is the opposite of the per-position
        risk model everything else here is built on.
        """
        if self._prepared is None:
            self._prepared = set()
        if symbol in self._prepared:
            return True
        try:
            self.api.set_margin_type(symbol, "ISOLATED")
            self.api.set_leverage(symbol, self.cfg.risk.max_leverage)
        except (BinanceError, AttributeError) as e:
            log.error("%s: could not set ISOLATED %dx (%s) -- refusing to trade "
                      "it rather than inheriting the account default",
                      symbol, self.cfg.risk.max_leverage, e)
            self.notify.send(Event.ERROR,
                             f"{symbol}: could not set isolated margin or "
                             f"leverage ({e}). Skipping it.")
            return False
        self._prepared.add(symbol)
        log.info("%s prepared: ISOLATED, %dx", symbol, self.cfg.risk.max_leverage)
        return True

    def effective_equity(self, actual: float) -> float:
        """
        The equity every sizing and allocation decision uses.

        With `risk.equity_cap_usdt` set, the bot behaves as though the account
        held that much. It is the only honest way to rehearse a $100 account on
        a testnet that hands you 5,000 -- otherwise position sizes, slot counts
        and the minimum-order refusals all belong to an account you do not have.
        """
        cap = getattr(self.cfg.risk, "equity_cap_usdt", 0.0) or 0.0
        if cap <= 0:
            return actual
        if not getattr(self.cfg.risk, "equity_cap_tracks_pnl", False):
            return min(actual, cap)
        # Tracking: behave like an account funded with `cap` when this began.
        # The anchor is re-taken whenever the cap itself changes, so moving the
        # cap starts a fresh rehearsal rather than inheriting the old drift.
        st = self.state
        if st.cap_anchor_equity <= 0 or st.cap_anchor_cap != cap:
            st.cap_anchor_equity = actual
            st.cap_anchor_cap = cap
            st.save()
            log.info("equity cap: rehearsing a $%.2f account from real equity "
                     "%.2f; gains and losses from here move it", cap, actual)
        return max(0.0, min(actual, cap + (actual - st.cap_anchor_equity)))

    def rebase_day_start_equity(self) -> None:
        """
        Keep both halves of the daily-loss comparison on one basis.

        The limit measures day_start_equity against the equity every other
        decision uses -- the capped one. Setting or lowering
        `risk.equity_cap_usdt` mid-day changes only the second half: the day
        was anchored at the account's real 5,000 and is then measured at 100,
        which reads as -98% and halts on the very next bar. Re-anchor the day
        through the same cap instead. (QA R9)
        """
        anchor = self.state.day_start_equity
        if anchor <= 0:
            return
        cap = getattr(self.cfg.risk, "equity_cap_usdt", 0.0) or 0.0
        if cap > 0 and getattr(self.cfg.risk, "equity_cap_tracks_pnl", False):
            # effective_equity() takes a REAL balance, not a day-start figure,
            # so it cannot be applied to the anchor here. A day anchored on the
            # real balance shows up as a gap larger than the whole rehearsed
            # account, which no day's trading on it could produce.
            if anchor > self.equity + cap:
                log.warning("day start equity re-based %.2f -> %.2f to match the "
                            "tracking equity cap", anchor, self.equity)
                self.state.day_start_equity = self.equity
                self.state.save()
            return
        capped = self.effective_equity(anchor)
        if capped < anchor:
            log.warning("day start equity re-based %.2f -> %.2f to match the "
                        "equity cap; the daily loss limit was measuring a "
                        "drawdown that never happened", anchor, capped)
            self.state.day_start_equity = capped
            self.state.save()

    def rules_for(self, symbol: str):
        """Per-symbol filters, cached. exchangeInfo is one request for all."""
        if symbol not in self._rules_cache:
            if self._exchange_info is None:
                self._exchange_info = self.api.exchange_info()
            self._rules_cache[symbol] = SymbolRules.from_exchange_info(
                self._exchange_info, symbol)
        return self._rules_cache[symbol]

    def mode_line(self) -> str:
        """
        One line naming what is running: risk profile, strategy, and how the
        strategy was chosen. Prefixed to every alert so no message is ambiguous
        about which configuration produced it.
        """
        profile = "AGGRESSIVE" if getattr(self.cfg, "aggressive_on", False) else "safe"
        name = self.strategy.name
        mode = getattr(self.strategy, "mode", None)
        if mode and mode != "auto":
            name = f"{name}/{mode.replace('manual/', '')}"
        elif mode == "auto":
            name = f"{name}/auto"
        if self.gainer is not None:
            name += "+gainer" + ("(paper)" if self.gainer.paper else "")
        bits = [profile, name, self.cfg.mode]
        if self.cfg.dry_run:
            bits.append("dry-run")
        return "[" + " · ".join(bits) + "]"

    def _record_event(self, event, subject, body) -> None:
        self.events.append({
            "t": datetime.now(timezone.utc).strftime("%H:%M:%S"),
            "text": f"{event.value}: " + body.replace("\n", " · "),
        })

    def snapshot(self) -> dict:
        prog = self.progress()
        # One source of truth. The old duplicate here referenced `sym` and `px`
        # from _position_book's loop, so snapshot() raised NameError the moment
        # any position opened -- freezing the dashboard and /status on the
        # shipped single-symbol config. (QA S1)
        book = self._position_book()
        pos = book[0] if book else None
        return {
            "symbol": self.cfg.symbol, "mode": self.cfg.mode,
            "strategy": self.strategy.name, "dry_run": self.cfg.dry_run,
            "equity": self.equity, "actual_equity": self.actual_equity,
            "equity_capped": self.equity != self.actual_equity,
            "price": self.last_price,
            "realized_today": self.state.realized_today,
            "day": prog.day, "target": prog.target, "target_pct": prog.pct,
            # How long today's target has left to run. /status only -- the
            # alerts carry the progress bar and do not need a clock on it.
            "day_ends_in": format_duration(seconds_to_day_end()),
            "target_reached": prog.reached,
            "stop_when_reached": self.schedule.stop_when_reached,
            "day_start_equity": prog.equity,
            "realized_pct_of_equity": prog.equity_pct,
            "since_restart": self.session_realized,
            "session_started": (datetime.fromtimestamp(self.session_started, timezone.utc)
                                .strftime("%Y-%m-%d %H:%M UTC")
                                if self.session_started else ""),
            "target_note": self.schedule.describe(self.equity),
            "halted": self.state.halted, "halt_reason": self.state.halt_reason,
            "trades_today": self.state.trades_today,
            "position": pos, "events": list(self.events),
            "stream_ok": bool(self.stream and self.stream.connected.is_set()),
            "feed": self._feed_state(),
            "clock_offset_ms": getattr(self.api, "_offset_ms", 0),
            "clock_rtt_ms": getattr(self.api, "last_rtt_ms", 0),
            "regime": self._regime_note(),
            "aggressive": bool(self.cfg.aggressive.enabled),
            "aggressive_profile": (self.aggressive_profile.name
                                   if self.aggressive_profile else ""),
            "strategy_mode": getattr(self.strategy, "mode", "fixed"),
            "strategy_choices": getattr(self.strategy, "choices", []),
            "mode_line": self.mode_line(),
            "positions": book,
            "pending": self._pending_book(),
            "config": self._config_summary(),
            "editable": self._editable_summary(),
            "restarts_left": self.restarts_left(),
            "scan": self._scan_summary(),
        }

    def _feed_state(self) -> str:
        """
        What is actually supplying prices. `stream_ok` alone reported the
        supported polling setup on this host as "stream DOWN", which reads as
        a fault rather than the configuration it is.
        """
        if self.cfg.realtime:
            return "live" if (self.stream
                              and self.stream.connected.is_set()) else "DOWN"
        if not self._last_price_poll:
            return "polling -- no prices yet"
        age = time.time() - self._last_price_poll
        if age > max(60.0, self.cfg.poll_seconds * 3):
            return f"polling STALLED ({age:.0f}s since last price)"
        return f"polling every {self.cfg.poll_seconds}s"

    def _pending_book(self) -> list[dict]:
        """Dry-run entries that are resting, not yet filled."""
        out = []
        for sym, p in (self._dry_pending or {}).items():
            out.append({"symbol": sym, "side": p.side, "qty": p.qty,
                        "entry": p.entry, "stop": p.stop,
                        "take_profit": p.take_profit,
                        "price": (self.last_prices or {}).get(sym, 0.0)})
        return out

    def _position_book(self) -> list[dict]:
        """Every open position. A list even when there is one, so the control
        surfaces need no special case once portfolio mode lands."""
        book = []
        for sym, p in self._positions().items():
            # Each position is valued at ITS OWN last price, not a single
            # global one -- with several symbols open, one shared price would
            # report every position's P&L against the wrong market.
            px = (self.last_prices or {}).get(sym, 0.0)
            book.append({
                "symbol": sym, "side": p.side, "qty": p.qty, "entry": p.entry,
                "stop": p.stop, "take_profit": p.take_profit,
                "strategy": getattr(p, "strategy", "") or "",
                # `px`, NOT a fallback to self.last_price: that fallback is the
                # very cross-symbol leak the comment above describes, and it
                # survived here after the P&L lines were fixed -- an unpriced
                # AEROUSDT position was published at BTCUSDT's 79,097. Zero
                # means "no price yet", which the surfaces render as such.
                "price": px,
                "unrealized": p.unrealized(px) if px else 0.0,
                "to_tp": p.progress_to_tp(px) if px else 0.0,
                "to_sl": p.progress_to_stop(px) if px else 0.0,
            })
        return book

    def _positions(self) -> dict:
        return self.book

    def _config_summary(self) -> dict:
        """The settings that actually decide behaviour, for /config."""
        r = self.cfg.risk
        return {
            # First line, because "my edit did not apply" is almost always the
            # wrong file: setup.sh copies the clone over /opt/trading-bot, so
            # editing the clone after install changes nothing until you re-run
            # it, and editing /opt is undone by the next re-run.
            "config file": self.cfg.config_path or "(defaults)",
            "mode": self.cfg.mode,
            "dry_run": self.cfg.dry_run,
            "symbol": self.cfg.symbol,
            "interval": self.cfg.interval,
            "strategy": self.cfg.strategy,
            "equity used": (f"${self.equity:,.2f} (capped from "
                            f"${self.actual_equity:,.2f})"
                            if self.equity != self.actual_equity
                            else f"${self.equity:,.2f}"),
            "max_leverage": f"{r.max_leverage}x",
            "risk_per_trade": f"{r.risk_per_trade_pct}%",
            "daily_loss_limit": f"{r.daily_loss_limit_pct}%",
            "kill_action": r.kill_action,
            "portfolio": ("on" if self.cfg.portfolio.enabled else "off"),
            "target": (f"${self.schedule.today_target():.2f}/day"
                       if self.schedule.stop_when_reached else "not enforced"),
        }

    def restarts_left(self) -> int:
        """How many more /restart requests the budget allows right now, so
        the confirmation can say so before the button is pressed rather than
        refusing afterwards."""
        return max(0, RESTART_BUDGET - len(recent_restarts(time.time(),
                                                           self.restart_ledger)))

    def _editable_summary(self) -> dict:
        """
        Current value of every allowlisted setting, for /set to display.

        These come from the RUNNING config, which for the risk block is what
        aggressive.apply() left behind rather than what config.yaml says. That
        is the honest number to show next to a proposed edit -- it is what the
        bot is actually using -- and /set's reply is explicit that the write
        goes to the file and needs a restart.
        """
        from . import settings as settings_mod
        return {key: settings_mod.current_value(self.cfg, key)
                for key in settings_mod.EDITABLE}

    def _scan_summary(self) -> dict:
        """
        Three distinct states, previously collapsed into one unhelpful message:
        portfolio off, portfolio on but nothing scanned yet, and a real result.
        """
        if not self.cfg.portfolio.enabled:
            return {"state": "portfolio mode is off -- set portfolio.enabled: "
                             "true in config.yaml and restart"}
        scanner = getattr(self, "scanner", None)
        if scanner is None:
            return {"state": "portfolio is on but the scanner did not start -- "
                             "check the startup log"}
        last = getattr(scanner, "last", None)
        if last is None:
            return {"state": f"no scan yet; the first runs at startup and then "
                             f"every {scanner.cfg.rescan_seconds // 60} min"}
        age = int(time.time() - last.scanned_at)
        return {
            "considered": last.considered,
            "passed": len(last.ranked),
            "age": f"{age // 60}m" if age >= 60 else f"{age}s",
            "top": [{"symbol": c.symbol, "score": round(c.score, 3)}
                    for c in last.ranked[:10]],
        }

    def _regime_note(self) -> str:
        """Which strategy the router is currently willing to run, if any."""
        reading = getattr(self.strategy, "last_reading", None)
        if reading is None:
            return ""
        target = getattr(self.strategy, "routes", {}).get(reading.regime.value)
        return f"{reading} -> {target or 'standing down'}"

    @property
    def controllers(self) -> list:
        """Everything that can observe state and issue commands."""
        return [c for c in (self.dashboard, self.telegram) if c is not None]

    def publish(self) -> None:
        if not self.controllers:
            return
        now = time.time()
        if now - self._last_publish < 0.5:
            return
        self._last_publish = now
        snap = self.snapshot()
        for c in self.controllers:
            c.publish(snap)

    def process_commands(self) -> None:
        """
        One handler for every control surface. Both the dashboard and Telegram
        only ever enqueue; execution happens here, on the engine thread, so
        order placement stays single-threaded regardless of where the command
        came from.
        """
        for controller in self.controllers:
            for cmd in controller.pop_commands():
                origin = cmd.note or type(controller).__name__
                log.info("executing command %s (%s)", cmd.action, origin)
                if cmd.action == "close":
                    target = (cmd.value or "").strip().upper()
                    if target in ("", "ALL"):
                        self.close_all(f"closed manually ({origin})")
                    elif target in self.book:
                        self.close_position(f"closed manually ({origin})",
                                            symbol=target)
                    else:
                        held = ", ".join(sorted(self.book)) or "nothing"
                        self.notify.send(Event.ERROR,
                                         f"Not holding {target}. Currently: {held}")
                elif cmd.action == "halt":
                    self.state.halt(f"halted manually ({origin})")
                    self.notify.send(Event.HALT, f"Halted ({origin}). "
                                                 f"Open positions are untouched.")
                elif cmd.action == "scan":
                    self.run_scan_now(origin)
                elif cmd.action == "strategy":
                    self.set_strategy(cmd.value, origin)
                elif cmd.action == "resume":
                    previous = self.state.halt_reason
                    self.state.halted = False
                    self.state.halt_reason = ""
                    self.state.save()
                    self.notify.send(Event.STARTUP,
                                     f"Resumed ({origin}).\nCleared halt: {previous}")
                elif cmd.action == "set":
                    self.apply_setting(cmd.value, origin)
                elif cmd.action == "restart":
                    self.request_restart(origin)
                elif cmd.action == "stop":
                    self.notify.send(Event.HALT,
                                     f"Stopping ({origin}). The bot will NOT come "
                                     f"back on its own -- nothing will be polling "
                                     f"Telegram, so this cannot be undone from here. "
                                     f"Start it from a shell:\n"
                                     f"  sudo systemctl start trading-bot\n\n"
                                     f"Open positions and their stops stay on the "
                                     f"exchange, unmonitored.")
                    self.request_stop(f"stop requested ({origin})", 0)

    def request_restart(self, origin: str = "") -> None:
        """
        Restart the process, unless doing so would spend systemd's last start.

        There is no way to restart from inside the unit: NoNewPrivileges and
        the @privileged syscall filter mean the bot cannot call systemctl on
        itself, so the only lever is exiting non-zero and letting
        `Restart=on-failure` bring it back. That lever is rate limited, and
        running it out does not merely delay the next restart -- the unit
        enters `failed` and needs `systemctl reset-failed` from a shell. So a
        restart that would exhaust the budget is refused with the time to
        wait, which is recoverable, instead of taken, which is not.
        """
        now = time.time()
        spent = recent_restarts(now, self.restart_ledger)
        if len(spent) >= RESTART_BUDGET:
            wait = int(START_LIMIT_INTERVAL - (now - min(spent))) + 1
            self.notify.send(
                Event.ERROR,
                f"Restart refused ({origin}): {len(spent)} already in the last "
                f"{START_LIMIT_INTERVAL // 60} minutes.\n\nsystemd allows "
                f"{START_LIMIT_BURST} starts per {START_LIMIT_INTERVAL // 60} "
                f"minutes and stops the service for good once that runs out -- "
                f"which would need a shell to undo, not Telegram. The remaining "
                f"starts are kept for crash recovery.\n\nTry again in about "
                f"{wait}s. The bot is still running and trading normally.")
            return
        record_restart(now, self.restart_ledger)
        self.notify.send(Event.STARTUP,
                         f"Restarting ({origin}). Back in about "
                         f"{RESTART_DELAY_HINT}s; config.yaml is re-read "
                         f"on the way up.\nOpen positions and their stops "
                         f"stay on the exchange.")
        self.request_stop(f"restart requested ({origin})",
                          self.RESTART_EXIT_CODE)

    def apply_setting(self, spec: str, origin: str = "") -> None:
        """
        Write one allowlisted setting to config.yaml.

        Runs on the engine thread like every other command, but unlike the
        others it does NOT change the running bot: most of these are read once
        during startup, and aggressive.apply() overwrites the risk block
        wholesale, so there is no honest way to un-apply a profile in place.
        The write lands in the file and the next restart picks it up -- which
        is what the reply says, rather than implying a change that has not
        happened.
        """
        from . import settings as settings_mod

        key, _, raw = (spec or "").partition("=")
        key, raw = key.strip(), raw.strip()
        setting = settings_mod.EDITABLE.get(key)
        if setting is None:
            self.notify.send(Event.ERROR, f"{key!r} is not an editable setting.")
            return
        try:
            value = settings_mod.parse_value(setting, raw)
            target = (self.cfg.config_path or "").split(" + ")[0]
            old, new = settings_mod.write_setting(key, value, target)
        except (ValueError, KeyError) as e:
            self.notify.send(Event.ERROR, f"Refused: {e}")
            return
        except OSError as e:
            # ProtectSystem=strict makes config.yaml read-only unless the unit
            # lists it in ReadWritePaths. Say which, rather than "permission
            # denied" against a path the operator cannot place.
            self.notify.send(Event.ERROR,
                             f"Could not write {target}: {e}\n\n"
                             f"If this is a permission error, the systemd unit "
                             f"needs config.yaml in ReadWritePaths.")
            return
        log.warning("config edit (%s): %s %s -> %s", origin, key, old, new)
        self.notify.send(Event.STARTUP,
                         f"config.yaml updated ({origin})\n\n"
                         f"{key}\n  {old}  ->  {new}\n\n"
                         f"Not live yet -- this is read at startup. "
                         f"Send /restart to apply it.")

    #: A scan is ~101 REST calls and 40-60s of work. Cheap enough to ask for,
    #: expensive enough that it should not be spammable.
    MIN_SCAN_INTERVAL = 60

    def run_scan_now(self, origin: str = "") -> str:
        """
        Force a scan on the engine thread.

        The control surfaces cannot do this themselves -- they never call the
        exchange -- so they queue it and the engine runs it here, the same way
        /close works.
        """
        if not self.cfg.portfolio.enabled or self.scanner is None:
            msg = ("Portfolio mode is off, so there is nothing to scan. "
                   "Set portfolio.enabled: true in config.yaml and restart.")
            self.notify.send(Event.ERROR, msg)
            return msg

        last = getattr(self.scanner, "last", None)
        if last is not None:
            age = time.time() - last.scanned_at
            if age < self.MIN_SCAN_INTERVAL:
                msg = (f"A scan finished {age:.0f}s ago. Rescanning is limited "
                       f"to once every {self.MIN_SCAN_INTERVAL}s -- send /scan "
                       f"to see that result.")
                self.notify.send(Event.SCAN, msg, symbol="market")
                return msg

        # A market-wide scan is not the configured symbol's daily summary, and
        # titling it that way put "[ i ] BTCUSDT daily summary" above a message
        # about a hundred other coins. (QA R9)
        self.notify.send(Event.SCAN,
                         f"Scanning up to {self.scanner.cfg.max_symbols} symbols "
                         f"({origin or 'local'})... this takes about a minute.",
                         symbol="market")
        try:
            res = self.scanner.scan(risk_budget_notional=self._scan_budget(),
                                    rules_for=self.rules_for)
        except Exception as e:
            log.exception("forced scan failed")
            self.notify.send(Event.ERROR, f"Scan failed: {e}")
            return f"scan failed: {e}"

        top = ", ".join(c.symbol for c in res.ranked[:5]) or "nothing passed"
        msg = (f"Scan complete: {len(res.ranked)}/{res.considered} passed "
               f"in {res.elapsed:.0f}s\nTop: {top}\n\nSend /scan for the full list.")
        self.notify.send(Event.SCAN, msg, symbol="market")
        return msg

    def set_strategy(self, name: str, origin: str = "") -> str:
        """
        Manual override of automatic strategy selection.

        Only meaningful for the router; a bot configured with a single strategy
        has nothing to switch between, and says so rather than failing quietly.
        """
        if not hasattr(self.strategy, "set_override"):
            msg = (f"strategy is {self.strategy.name}, which does not route. "
                   f"Set `strategy: switcher` in config.yaml to enable "
                   f"automatic selection and manual overrides.")
            log.warning(msg)
            self.notify.send(Event.ERROR, msg)
            return msg
        try:
            result = self.strategy.set_override(name or "auto")
        except ValueError as e:
            log.warning("rejected strategy override: %s", e)
            self.notify.send(Event.ERROR, str(e))
            return str(e)

        self.state.strategy_override = self.strategy.override or ""
        self.state.save()
        log.info("strategy selection -> %s (%s)", result, origin or "local")
        reading = getattr(self.strategy, "last_reading", None)
        self.notify.send(Event.STARTUP,
                         f"Strategy selection changed ({origin or 'local'}):\n{result}"
                         + (f"\n\nCurrent market reading: {reading}" if reading else ""))
        return result

    def _booked_line(self, pos: ActivePosition | None, how: str,
                     expect_order_id=None) -> str:
        """Book a close this engine made or found, as a line for its alert."""
        if pos is None:
            return ""
        pnl = self.book_close(pos, how, expect_order_id=expect_order_id)
        if pnl is None:
            return "\nP&L could not be read from the exchange; not booked."
        return (f"\nresult {pnl:+.2f} USDT\n"
                f"{self.progress()}")

    def close_all(self, reason: str) -> int:
        """
        Flatten every open position, one at a time.

        Sequential and individually reported on purpose: if the third close
        fails, the first two are already flat and the remaining ones still
        hold their exchange-side stops. A batch that aborts halfway must never
        leave a position unprotected.
        """
        symbols = list(self.book) or [self.cfg.symbol]
        closed, failed = 0, []
        for sym in symbols:
            try:
                if self.close_position(reason, symbol=sym):
                    closed += 1
                else:
                    failed.append(f"{sym}: refused by the exchange")
            except Exception as e:
                failed.append(f"{sym}: {e}")
                log.exception("close_all: %s failed", sym)
        if failed:
            self.notify.send(Event.ERROR,
                             f"close_all ({reason}): {closed} closed, "
                             f"{len(failed)} FAILED\n" + "\n".join(failed)
                             + "\nThe failures still hold their stops.")
        else:
            self.notify.send(Event.DAILY_SUMMARY,
                             f"closed {closed} position(s): {reason}")
        return closed

    def close_position(self, reason: str, symbol: str | None = None) -> bool:
        """
        Flatten one position. Returns True only if it actually closed.

        close_all used to count every call as a success, because this caught
        BinanceError and returned rather than raising -- so a refused close
        still reported "closed 3 position(s)". The safety behaviour was right;
        the number reaching the operator was not. (QA S5)
        """
        symbol = symbol or (self.active.symbol if self.active else self.cfg.symbol)
        if self.cfg.dry_run:
            log.info("dry_run: would close %s (%s)", symbol, reason)
            self.notify.send(Event.DAILY_SUMMARY,
                             f"DRY RUN -- would close {symbol}: {reason}",
                             symbol=symbol)
            self.release(symbol)
            return True
        try:
            live = self.api.positions(symbol)
        except BinanceError as e:
            log.error("could not read position to close: %s", e)
            self.notify.send(Event.ERROR, f"Close failed reading position: {e}")
            return False

        pos = self.book.get(symbol)
        if pos is not None:
            pos.exit_reason = reason
        if not live:
            log.info("close requested but %s is already flat", symbol)
            # Flat does not mean nothing is resting. On 2026-09-13 a /close
            # found KAVAUSDT flat because its limit entry had never filled,
            # released tracking, and left that entry on the book: it filled
            # two hours later into an untracked 529.4 long with no stop, which
            # tripped the daily loss limit and held the margin every later
            # signal was refused for. Clear the symbol before letting go of it.
            try:
                self.api.cancel_all(symbol)
                log.info("cancelled anything still resting on %s", symbol)
            except BinanceError as e:
                log.error("%s is flat but its resting orders could not be "
                          "cancelled: %s", symbol, e)
                self.notify.send(Event.ERROR,
                                 f"{symbol} is flat but its resting orders could "
                                 f"not be cancelled: {e}\nCancel them on Binance "
                                 f"by hand -- an entry left there can still fill.",
                                 symbol=symbol)
            # Closed on Binance by hand before the next reconcile noticed:
            # releasing here without booking lost the trade's P&L entirely.
            booked = self._booked_line(pos, "exchange-side")
            self.notify.send(Event.DAILY_SUMMARY,
                             f"Close requested; {symbol} already flat.{booked}")
            self.release(symbol)
            return True

        amt = float(live[0]["positionAmt"])
        side = "SELL" if amt > 0 else "BUY"
        # The kill path runs here. It must not be able to crash on a missing
        # filter table -- the exchange already reported an exact position size,
        # so fall back to it verbatim rather than failing to close.
        if self.rules is not None:
            qty = self.rules.round_qty(abs(amt))
        else:
            qty = f"{abs(amt)}"
            log.warning("closing without symbol filters; using exchange qty %s", qty)
        # CLOSE FIRST, cancel second. Cancelling the protective orders before
        # the market order opens a window -- however brief -- where the
        # position is live with no stop, and if the close then fails the
        # account sits naked. reduceOnly can only shrink a position, so it
        # cannot conflict with a stop that fires concurrently. (QA R2)
        try:
            self._seq += 1
            resp = self.api.order(symbol=symbol, side=side, type="MARKET",
                                  quantity=qty, reduceOnly="true",
                                  newClientOrderId=client_order_id("x", self._seq))
            log.info("flattened %s %s (%s)", side, qty, reason)
        except BinanceError as e:
            log.error("close failed: %s", e)
            self.notify.send(Event.ERROR,
                             f"CLOSE FAILED: {e}\nPosition is still open and its "
                             f"protective orders have NOT been touched.")
            return False

        try:
            self.api.cancel_all(symbol)
        except BinanceError as e:
            log.error("close succeeded but cancelling leftovers failed: %s", e)
        # A close from Telegram or the dashboard released the position without
        # booking it: realized_today, /pnl and the daily target never saw the
        # AKEUSDT +3.09 of 2026-09-11. Book it from the exchange's fills.
        close_id = resp.get("orderId") if isinstance(resp, dict) else None
        booked = self._booked_line(pos, "manually", expect_order_id=close_id)
        self.notify.send(Event.DAILY_SUMMARY,
                         f"{symbol} closed: {side} {qty} at market.\n{reason}{booked}",
                         symbol=symbol)
        # release(symbol), NEVER `self.active = None`. The latter goes through
        # the property setter, which replaces the whole book -- so closing one
        # of twenty-five positions would drop tracking for the other
        # twenty-four while they were still open on the exchange.
        self.release(symbol)
        return True

    # ------------------------------------------------------------------ boot
    def startup(self) -> bool:
        log.info("mode=%s dry_run=%s realtime=%s symbol=%s strategy=%s",
                 self.cfg.mode, self.cfg.dry_run, self.cfg.realtime,
                 self.cfg.symbol, self.strategy.name)
        self.warn_if_foreground()
        log.info("alert channels: %s", ", ".join(self.notify.channels))
        if self.signals is not None and self.signals.enabled:
            log.info("signal channel ON -- entries broadcast to chat %s "
                     "(one-way, no account detail)", self.cfg.signal_chat_id)

        if self.cfg.aggressive.enabled:
            from .aggressive import PROFILES, apply as apply_aggressive
            profile = PROFILES.get(self.cfg.aggressive.profile)
            if profile is None:
                log.error("unknown aggressive profile %r; refusing to start",
                          self.cfg.aggressive.profile)
                return False
            apply_aggressive(self.cfg, profile)
            # config.yaml's max_leverage is a ceiling the profile cannot raise,
            # so the leverage actually in force may be lower than the one the
            # profile names. Report the effective figure: the banner, the
            # P(ruin) model and the dashboard all read this, and a banner
            # advertising 50x while the bot places 3x orders is the same class
            # of misreporting that hid the 2026-09-08 liquidations.
            if self.cfg.risk.max_leverage != profile.leverage:
                log.warning("aggressive %s asks for %dx; config.yaml caps "
                            "leverage at %dx, which is what will be used",
                            profile.name, profile.leverage,
                            self.cfg.risk.max_leverage)
                profile = replace(profile, leverage=self.cfg.risk.max_leverage)
            self.aggressive_profile = profile
            if not self.cfg.aggressive.keep_daily_loss_limit:
                self.cfg.risk.daily_loss_limit_pct = 100.0
                log.warning("aggressive: daily loss limit DISABLED by config")

        for problem in self.cfg.validate():
            log.warning("config: %s", problem)

        self.api.sync_clock()
        info = self.api.exchange_info()
        self.rules = SymbolRules.from_exchange_info(info, self.cfg.symbol)
        self.last_price = float(self.api.mark_price(self.cfg.symbol)["markPrice"])
        log.info(self.rules.describe(self.last_price))

        if not self.cfg.api_key:
            log.error("no API credentials for mode=%s. Copy .env.example to .env.", self.cfg.mode)
            self.notify.send(Event.HALT, f"Refused to start: no API credentials "
                                         f"for mode={self.cfg.mode}.")
            return False

        snap = reconcile(self.api, self.cfg.symbol)
        self.actual_equity = snap["equity"]
        self.equity = self.sizing_equity(snap["equity"])
        if self.equity != self.actual_equity:
            log.warning("equity capped at %.2f USDT for sizing "
                        "(account actually holds %.2f)",
                        self.equity, self.actual_equity)

        ok, note = self.strategy.feasible(self.equity, self.last_price, self.rules)
        log.info("feasibility: %s", note or "ok")
        if not ok:
            log.error("strategy %s cannot run on this account: %s", self.strategy.name, note)
            self.notify.send(Event.HALT, f"Refused to start: strategy "
                                         f"{self.strategy.name} is not viable here.\n{note}")
            return False

        if self.state.strategy_override and hasattr(self.strategy, "set_override"):
            try:
                log.info("restoring saved override: %s",
                         self.strategy.set_override(self.state.strategy_override))
            except ValueError as e:
                log.warning("saved override %r is no longer valid (%s); "
                            "reverting to automatic", self.state.strategy_override, e)
                self.state.strategy_override = ""

        if self.cfg.aggressive.enabled:
            from .aggressive import banner, short_warning
            for line in banner(self.equity, self.aggressive_profile).splitlines():
                log.warning("%s", line)
            self.notify.send(
                Event.HALT,
                banner(self.equity, self.aggressive_profile)
                + "\n\nSend /halt to stop opening new trades at any time.")
            log.warning("summary: %s",
                        short_warning(self.equity, self.aggressive_profile))

        self.state.roll_day_if_needed(self.equity)
        self.rebase_day_start_equity()
        self.schedule.start_date = self.state.schedule_start_date
        log.info("targets: %s", self.schedule.describe(self.equity))

        if self.state.halted:
            log.critical("halted from a previous run: %s", self.state.halt_reason)
            self.notify.send(Event.HALT, f"Refused to start -- still halted from a "
                                         f"previous run:\n{self.state.halt_reason}")
            return False

        # Ask the exchange what is open and resume managing it, rather than
        # telling the user to "close it by hand or restart flat" -- which is
        # what this did, for cfg.symbol only, while every scanner-opened
        # position was silently dropped.
        adopted = self.adopt_open_positions()
        if adopted:
            log.info("resumed %d position(s) from the exchange", adopted)
        if self.squeeze is not None:
            self.squeeze.restore()
            q = self.squeeze.squeeze_cfg
            log.info("squeeze mode ON%s: funding <= %.3f%%/8h, %d per round, up to %d "
                     "positions at %.0f%% of equity (min $%.2f), stop %.0f%%, closed after %gh",
                     " (PAPER)" if self.squeeze.paper else " (LIVE ORDERS)",
                     q.entry.funding_at_most_pct, q.entry.max_new_per_round,
                     q.entry.max_positions, q.entry.notional_pct_of_equity,
                     q.entry.min_notional_usdt, q.exit.stop_pct, q.exit.max_hold_hours)
        if self.gainer is not None:
            self.gainer.restore()
            g = self.gainer.cfg
            log.info("gainer mining ON%s: top %d every %ds, $%.2f notional, "
                     "target $%.2f, stop %.1f%%, up to %d positions",
                     " (PAPER)" if self.gainer.paper else " (LIVE ORDERS)",
                     g.board.top_n, g.board.poll_seconds, g.entry.notional_usdt,
                     g.exit.target_usd, g.exit.stop_pct, g.entry.max_positions)
            log.info("gainer swap guards: confirm %gmin, buy only if rising %s "
                     "(>= %g %%/min), rebuy cooldown %gmin, on new leader %s, "
                     "min hold %gmin",
                     g.entry.confirm_minutes, g.entry.buy_only_if_rising,
                     g.entry.min_rise_pct_per_min, g.entry.rebuy_cooldown_minutes,
                     g.exit.on_new_leader, g.exit.min_hold_minutes)

        if not self.cfg.dry_run and self.cfg.symbol not in self.book:
            # Skipped when the configured symbol is itself an adopted position:
            # Binance rejects a margin-type change while one is open.
            self.api.set_margin_type(self.cfg.symbol, "ISOLATED")
            self.api.set_leverage(self.cfg.symbol, self.cfg.risk.max_leverage)

        # Warm the bar history once over REST; the stream keeps it current.
        klines = self.api.klines(self.cfg.symbol, self.cfg.interval,
                                 limit=self.strategy.warmup + 50)
        self.bars = [Bar.from_kline(k) for k in klines[:-1]]
        log.info("warmed %d bars of %s history", len(self.bars), self.cfg.interval)

        if self.cfg.portfolio.enabled:
            from .scanner import ScanConfig, Scanner
            self.scanner = Scanner(self.api, ScanConfig(**(self.cfg.universe or {})))
            self.scanner.history_bars = self.strategy.warmup + 2
            log.info("portfolio mode ON: scanning up to %d symbols every %ds",
                     self.scanner.cfg.max_symbols, self.scanner.cfg.rescan_seconds)
            # Scan once now. Waiting for the first bar close meant /scan and the
            # dashboard reported nothing for up to a full interval after start,
            # which reads exactly like a broken scanner.
            try:
                self.scanner.scan(risk_budget_notional=self._scan_budget(),
                                  rules_for=self.rules_for)
            except Exception as e:
                log.warning("initial scan failed (%s); the loop will retry", e)

        if self.cfg.telegram.control and self.cfg.telegram_token and self.cfg.telegram_chat_id:
            self.telegram = TelegramControl(self.cfg.telegram_token,
                                            self.cfg.telegram_chat_id)
            self.telegram.start()
            self.telegram.send(
                "Bot starting.\n"
                f"{self.cfg.symbol} · {self.cfg.mode}"
                + (" · dry run" if self.cfg.dry_run else "")
                + "\n\nSend /help for commands.")
            log.info("telegram control enabled for chat %s", self.cfg.telegram_chat_id)
        elif self.cfg.telegram_token and not self.cfg.telegram.control:
            # A warning, not info: alerts arriving while commands are ignored
            # looks like a broken bot rather than a config choice, and the one
            # channel that could explain it is the one that is switched off.
            log.warning("TELEGRAM COMMANDS ARE OFF. Alerts will arrive, but "
                        "/status, /close and /strategy will be IGNORED.")
            log.warning("  to enable, in %s:", self.cfg.config_path or "config.yaml")
            log.warning("      telegram:")
            log.warning("        control: true")
            log.warning("  then: sudo systemctl restart trading-bot")

        if self.cfg.dashboard.enabled:
            token = self.cfg.dashboard_token or generate_token()
            if not self.cfg.dashboard_token:
                log.warning("DASHBOARD_TOKEN not set in .env -- generated a temporary "
                            "one that changes on every restart")
            self.dashboard = Dashboard(token, self.cfg.dashboard.host,
                                       self.cfg.dashboard.port)
            url = self.dashboard.start()
            log.info("dashboard URL (contains the token, treat it as a password):")
            log.info("  %s", url)
            self.publish()

        if self.cfg.realtime:
            self.stream = MarketStream(self.cfg.symbol, self.cfg.interval,
                                       api=self.api if not self.cfg.dry_run else None,
                                       testnet=self.cfg.testnet)
            try:
                self.stream.start()
            except RuntimeError as e:
                # Missing websockets. Fail with the fix rather than a traceback,
                # and do NOT silently drop to polling -- a trading bot quietly
                # changing how it sees the market is a surprise you find later.
                self.stream = None
                log.error("%s", e)
                log.error("install it, then re-run:")
                log.error("    sudo apt-get install -y python3-websockets")
                log.error("  or, if that package is unavailable on this release:")
                log.error("    /usr/bin/python3 -m pip install --break-system-packages websockets")
                log.error("  or set `realtime: false` in config.yaml to use REST polling.")
                self.notify.send(Event.HALT,
                                 "Refused to start: the websockets package is missing.\n"
                                 "sudo apt-get install -y python3-websockets")
                return False
            # An adopted position needs its own ticks, or it is tracked but
            # never priced -- the same blind spot polling mode had.
            for sym in self.book:
                if sym.upper() != self.cfg.symbol.upper():
                    self.stream.add_symbol(sym)

        step = self.schedule.escalates_today()
        if step:
            self.notify.send(Event.TARGET_RAISED,
                             f"Day {self.schedule.day_number()}: target is now "
                             f"${step.usd_per_day:.2f}/day.\n"
                             f"{self.schedule.describe(self.equity)}",
                             dedupe_key=f"raise:{self.state.day}")

        if self.telegram is not None:
            commands = "Commands are ON -- send /help."
        elif self.cfg.telegram_token:
            commands = ("Commands are OFF (telegram.control: false in config.yaml). "
                        "This bot will send alerts but ignore /status and /close.")
        else:
            commands = ""

        self.notify.send(Event.STARTUP,
                         f"{self.cfg.symbol} {self.strategy.name} "
                         f"({self.cfg.mode}{', dry-run' if self.cfg.dry_run else ''})\n"
                         f"equity ${self.equity:,.2f}\n"
                         f"{self.schedule.describe(self.equity)}"
                         + (f"\n\n{commands}" if commands else ""))

        # startup() has just reconciled, so start the periodic clock now.
        # Leaving it at 0 made the first periodic() fire on the very next loop
        # iteration, duplicating that reconcile a second or two later -- wasted
        # request weight on signed endpoints, on every single start.
        self._last_reconcile = time.time()
        return True

    # ------------------------------------------------------------------ loop
    def run(self) -> int:
        """Returns a process exit code: 0 clean stop, 1 refused to start."""
        if not self.startup():
            # startup() may have already opened the dashboard port and the
            # Telegram poller before hitting the problem. Release them, or the
            # next attempt collides with a port that is still held.
            self.stop_controllers()
            return 1
        try:
            while not self._stopping:
                try:
                    if self.stream is not None:
                        ev = self.stream.get(timeout=1.0)
                        if ev is not None:
                            self.handle(ev)
                    else:
                        self.poll_once()
                        time.sleep(self.cfg.poll_seconds)
                    self.process_commands()
                    self.publish()
                    self.periodic()
                    if self.gainer is not None:
                        self.gainer.tick()
                    if self.squeeze is not None:
                        self.squeeze.tick()
                except BinanceError as e:
                    log.error("exchange error: %s", e)
                    if e.code in (-1021, -1022):
                        self.api.sync_clock()
                except Exception:
                    log.exception("unhandled error -- continuing")
        except KeyboardInterrupt:
            self.shutdown(reason="interrupted")
            return 0
        # Left the loop because a stop was requested. trigger_kill() has
        # already done the exchange work; a /stop or /restart has not, so it
        # still needs its resting orders cancelled.
        self.shutdown(reason=self._stop_reason or "stopped",
                      exchange_done=self._stop_exchange_done)
        return self._exit_code

    #: Exit code that means "bring me back". Any non-zero value works with
    #: Restart=on-failure; a distinct one makes the journal say why the process
    #: went away rather than looking like a crash.
    RESTART_EXIT_CODE = 75

    def request_stop(self, reason: str, exit_code: int) -> None:
        """
        Leave the run loop cleanly and tell systemd whether to come back.

        Used by /stop (exit 0, stays down) and /restart (exit 75, comes back
        after RestartSec). Open positions and their protective stops are left
        on the exchange either way -- only resting entry orders are cancelled,
        by the shutdown path, exactly as `systemctl stop` already does.
        """
        if self._stopping:
            return
        self._stopping = True
        self._stop_reason = reason
        self._exit_code = exit_code
        self._stop_exchange_done = False

    def trigger_kill(self, reason: str) -> None:
        """
        Act on the KILL file immediately and idempotently.

        `kill_action: flatten` closes the position at market FIRST, then
        cancels everything -- so the account is never left holding a position
        with its stop removed. `protect` leaves the position and its stop on
        the exchange untouched. Doing neither is the outcome to avoid. (QA R2)
        """
        if self._stopping:
            return
        self._stopping = True
        self._stop_reason = reason
        flatten = self.cfg.risk.kill_action == "flatten"
        log.critical("KILL: %s (action=%s)", reason, self.cfg.risk.kill_action)
        if not self.state.halted:
            self.state.halt(reason)

        self.notify.send(
            Event.HALT,
            f"KILL: {reason}\n\n"
            + ("Closing the position at market, then cancelling everything."
               if flatten else
               "Stopping. The position and its stop are LEFT ON THE EXCHANGE."),
            dedupe_key="kill")

        if self.cfg.dry_run:
            log.info("dry_run: kill sequence not sent to the exchange")
            return
        if flatten:
            self.close_all("kill switch")
        self.cancel_orders_safely(keep_protective=not flatten)

    @staticmethod
    def warn_if_foreground() -> bool:
        """
        Running from an interactive shell means the bot dies when the shell
        does -- closing an SSH session sends SIGHUP and the process goes with
        it. Easy to hit, and the symptom (a bot that was "running fine" and is
        now silent) points nowhere useful, so say it up front.
        """
        import os
        import sys

        if os.environ.get("INVOCATION_ID") or os.environ.get("JOURNAL_STREAM"):
            return False              # started by systemd; it survives logout
        if not sys.stdout.isatty():
            return False              # redirected or nohup'd; the user chose that
        log.warning("running in the foreground -- this process will STOP when "
                    "you close this shell or SSH session.")
        log.warning("  for anything longer than a quick look, install the service:")
        log.warning("      bash deploy/setup.sh && sudo systemctl start trading-bot")
        log.warning("  to keep this run alive after logout instead:")
        log.warning("      tmux new -s bot   (then Ctrl-b d to detach)")
        return True

    def stop_controllers(self) -> None:
        """Tear down anything startup() opened. Safe to call more than once."""
        for c in self.controllers:
            try:
                c.stop()
            except Exception as e:
                log.warning("failed to stop %s: %s", type(c).__name__, e)
        self.dashboard = None
        self.telegram = None
        if self.stream is not None:
            try:
                self.stream.stop()
            except Exception:
                pass
            self.stream = None

    def shutdown(self, reason: str = "", exchange_done: bool = False) -> None:
        """
        Exchange work happens FIRST, then the control surfaces are stopped.

        The old order stopped Telegram first, whose join could outlast
        systemd's TimeoutStopSec -- SIGKILL then landed before any order was
        cancelled, so `systemctl stop` silently left resting orders behind.
        (QA R3)
        """
        log.info("shutting down: %s", reason or "clean stop")
        if not self.cfg.dry_run and not exchange_done:
            self.cancel_orders_safely(keep_protective=True)
        for c in self.controllers:
            c.stop()
        if self.stream:
            self.stream.stop()
        self.state.save()
        self.notify.send(Event.STARTUP, f"bot stopped ({reason or 'clean stop'})")

    def cancel_orders_safely(self, keep_protective: bool = True) -> None:
        """
        Cancel across EVERY held symbol, not just the configured one.

        This read positions(cfg.symbol) only. In portfolio mode that symbol is
        usually flat, so it took the "flat -> cancel everything" branch, acted
        on one symbol and returned -- leaving resting entries on every
        scanner-opened symbol alive through `systemctl stop`. That is R3
        reappearing through a different door. (QA S4)
        """
        for symbol in sorted(set(self.book) | {self.cfg.symbol}):
            self._cancel_symbol(symbol, keep_protective)

    def _cancel_symbol(self, symbol: str, keep_protective: bool) -> None:
        """Never remove a stop from a position that is still open."""
        try:
            live = self.api.positions(symbol)
        except BinanceError as e:
            log.error("%s: could not read position before cancelling: %s", symbol, e)
            return

        if not live:
            try:
                self.api.cancel_all(symbol)
                log.info("%s flat: all open orders cancelled", symbol)
            except BinanceError as e:
                log.error("%s cancel failed: %s", symbol, e)
            return

        if not keep_protective:
            try:
                self.api.cancel_all(symbol)
                log.info("%s: all open orders cancelled", symbol)
            except BinanceError as e:
                log.error("%s cancel failed: %s", symbol, e)
            return

        pos = self.book.get(symbol)
        if pos is None:
            log.warning("%s open but untracked -- leaving all orders in place", symbol)
            return
        try:
            self.api.cancel_order(symbol, pos.entry_order_id)
            log.info("%s: pulled resting entry; protective orders left on the book",
                     symbol)
        except BinanceError as e:
            log.info("%s entry not cancellable (%s) -- likely filled or gone",
                     symbol, e)
        self.notify.send(Event.STOPPING,
                         f"Stopping with {symbol} still open.\n"
                         f"Its stop and take-profit are LEFT ON THE EXCHANGE so "
                         f"the position stays protected while the bot is down.")


    # -------------------------------------------------------------- handlers
    def handle(self, ev) -> None:
        if isinstance(ev, Tick):
            self.on_tick(ev)
        elif isinstance(ev, BarClosed):
            self.on_bar(ev)
        elif isinstance(ev, OrderUpdate):
            self.on_order(ev)
        elif isinstance(ev, StreamStale):
            self.notify.send(Event.ERROR,
                             f"Market data went silent for {ev.seconds_silent:.0f}s. "
                             f"Reconnecting. No new trades while blind.",
                             dedupe_key=f"stale:{int(time.time() // 300)}")
        elif isinstance(ev, Disconnected):
            log.warning("stream disconnected: %s", ev.reason)

    def on_tick(self, tick: Tick) -> None:
        if self.last_prices is None:
            self.last_prices = {}
        self.last_prices[tick.symbol] = tick.mark_price
        # `last_price` is the CONFIGURED symbol's price: it is what /status and
        # the heartbeat print next to that symbol's name. Letting any held coin
        # write to it published "BTCUSDT ... price 0.1946". (QA R9)
        if tick.symbol.upper() == self.cfg.symbol.upper():
            self.last_price = tick.mark_price
        self._tick_guard()
        if self.cfg.dry_run:
            self.simulate_entry(tick.mark_price, tick.symbol)

        # Route to the position for THIS symbol; a tick for a symbol we do not
        # hold is still useful for the price cache and nothing else.
        pos = self.book.get(tick.symbol)
        if pos is None:
            return
        threshold = self.cfg.alerts.approach_pct / 100.0
        price = tick.mark_price

        # An entry still resting as a limit order is not a position. Peak
        # tracking, the supervisor and the proximity alerts all measure from a
        # fill that has not happened, so they wait for one: reconcile_position
        # sets `filled` the moment the exchange reports a size. Without this
        # gate KAVAUSDT was trailed, split and alerted on for 34 minutes on
        # 2026-09-13 against an order that never filled.
        if not pos.filled:
            return

        # Mirrors a TRAILING_STOP_MARKET's own math locally; a no-op for any
        # position without one (trailing_pct == 0). Must run before the
        # progress checks below so "% of the way to the stop" reflects where
        # the stop actually is right now, not where it was at entry.
        pos.update_trailing_stop(price)
        # Maximum favourable excursion, which every supervisor rule is gated
        # on. Tracked whether or not an exchange-side trail exists.
        pos.track_peak(price)
        self.supervise_position(pos, price)

        to_tp = pos.progress_to_tp(price)
        if to_tp >= threshold:
            self.notify.send(
                Event.APPROACH_TP,
                f"{to_tp*100:.0f}% of the way to take-profit.\n{pos.status_line(price)}",
                dedupe_key=f"tp:{pos.tag}", symbol=pos.symbol)

        to_sl = pos.progress_to_stop(price)
        if to_sl >= threshold:
            self.notify.send(
                Event.APPROACH_SL,
                f"{to_sl*100:.0f}% of the way to the stop.\n{pos.status_line(price)}",
                dedupe_key=f"sl:{pos.tag}", symbol=pos.symbol)

        if self.cfg.dry_run:
            self.simulate_exit(price, tick.symbol)

    # ----------------------------------------------------------- supervision
    #: How stale the held symbol's bars may get before they are refetched. ATR
    #: and the efficiency ratio are computed from 15-minute bars and barely
    #: move inside one minute, so refreshing on every 20-second tick would be
    #: three requests to learn the same number.
    HELD_BARS_MAX_AGE = 60.0

    #: Do not cancel and replace a protective order for a move smaller than
    #: this fraction of price. A trail recomputed every tick would otherwise
    #: churn two API calls a tick for a stop moving by a tick size.
    MIN_STOP_MOVE_PCT = 0.10

    def interval_seconds(self) -> float:
        """cfg.interval ("15m", "1h", "4h") as seconds."""
        raw = str(self.cfg.interval).strip().lower()
        unit = raw[-1]
        try:
            n = float(raw[:-1])
        except ValueError:
            return 900.0
        return n * {"m": 60.0, "h": 3600.0, "d": 86400.0}.get(unit, 60.0)

    def held_bars(self, symbol: str) -> list:
        """
        Recent bars for a symbol we are HOLDING, cached and refreshed slowly.

        poll_once fetches klines for cfg.symbol only, and in portfolio mode
        that symbol is not the one being traded -- its bars exist to notice
        when a bar has closed. Repointing that request at the held symbol
        would move the bar-close clock around as positions open and close, so
        this is a second, cached one instead.
        """
        cache = getattr(self, "_held_bars", None)
        if cache is None:
            cache = self._held_bars = {}
        hit = cache.get(symbol)
        if hit and time.time() - hit[0] < self.HELD_BARS_MAX_AGE:
            return hit[1]
        try:
            raw = self.api.klines(symbol, self.cfg.interval,
                                  limit=self.strategy.warmup + 10)
        except BinanceError as e:
            log.debug("held bars for %s unavailable: %s", symbol, e)
            return hit[1] if hit else []
        bars = [Bar.from_kline(k) for k in raw[:-1]]
        cache[symbol] = (time.time(), bars)
        return bars

    #: How long a slower-chart trend reading is reused. A 4h bar closes six
    #: times a day; re-reading it every 20-second tick would be ~700 requests
    #: to learn the same number.
    HIGHER_TREND_MAX_AGE = 300.0

    def higher_trend(self, symbol: str) -> int:
        """
        The slower chart's trend for `symbol` (bot/context.py): +1 up, -1
        down, 0 flat -- and 0 when it cannot be read, so a failed request
        never blocks a trade or changes how one is supervised.
        """
        cache = getattr(self, "_higher_trend", None)
        if cache is None:
            cache = self._higher_trend = {}
        hit = cache.get(symbol)
        if hit and time.time() - hit[0] < self.HIGHER_TREND_MAX_AGE:
            return hit[1]
        tc = self.cfg.context.trend
        try:
            raw = self.api.klines(symbol, tc.interval,
                                  limit=tc.sma_bars + tc.slope_bars + 2)
            closes = closed_closes(raw, int(time.time() * 1000))
            trend = trend_direction(closes, tc.sma_bars, tc.slope_bars)
        except (BinanceError, AttributeError, KeyError, TypeError, ValueError,
                IndexError) as e:
            log.debug("%s %s trend unavailable: %s", symbol, tc.interval, e)
            return hit[1] if hit else 0
        cache[symbol] = (time.time(), trend)
        return trend

    def scale_out_qty(self, pos) -> float:
        """
        The quantity to leave on the take-profit when splitting the position,
        or 0.0 when this account cannot legally split it.

        BOTH halves have to clear the exchange minimum -- the half being banked
        and the half left running -- so this returns 0 until the position is
        worth at least twice the minimum notional. That is the whole enable
        switch for the runner rule: no flag to remember to turn on later, it
        starts working by itself once the account can afford it.
        """
        rules = self.rules_for(pos.symbol)
        if rules is None or pos.qty <= 0 or pos.entry <= 0:
            return 0.0
        try:
            floor = float(rules.min_notional)
        except (TypeError, ValueError):
            return 0.0
        half = pos.qty / 2.0
        try:
            half = float(rules.round_qty(half))
        except Exception:
            return 0.0
        if half <= 0:
            return 0.0
        # Both sides, priced at entry: the banked half and what remains.
        if half * pos.entry < floor or (pos.qty - half) * pos.entry < floor:
            return 0.0
        return half

    def supervise_position(self, pos, price: float) -> None:
        """Run bot/supervise.py against one open position and act on the plan."""
        cfg = getattr(self.cfg, "supervise", None)
        if cfg is None or not cfg.enabled or self.cfg.dry_run:
            return
        if not pos.filled:
            return          # a resting entry has nothing to supervise
        if getattr(pos, "strategy", "") in ("gainer", "squeeze"):
            return          # their own modules own their exits; the R rules do not apply
        bars = self.held_bars(pos.symbol)
        params = self.cfg.params or {}
        atr_period = int((params.get("trend") or {}).get("atr_period", 14))
        er_window = int((params.get("regime") or {}).get("window", 30))
        # -1 means "unknown", and the supervisor treats it as such. Passing
        # efficiency_ratio's 0.0-for-too-few-bars straight through would read
        # as a dead market and trip the horizon rule on a cold start.
        a = true_range(bars, atr_period) if len(bars) > atr_period else 0.0
        er = efficiency_ratio(bars, er_window) if len(bars) > er_window else -1.0
        # Signed, in market terms: the supervisor applies the position's own
        # direction. Measured to the LIVE price rather than the last closed
        # bar, so a turn inside the forming bar is not invisible for 15 minutes.
        w = int(cfg.horizon.drift_window_bars)
        drift = ((price - bars[-w].close) / w) if len(bars) >= w and w > 0 else 0.0
        age = (time.time() * 1000 - pos.opened_ms) / 1000.0 if pos.opened_ms else 0.0
        # Read only when patience can use it: one cached request per symbol.
        higher = self.higher_trend(pos.symbol) if cfg.patience.enabled else 0
        reading = Reading(price=price, atr=a, efficiency=er, age_seconds=age,
                          net_move_per_bar=drift,
                          bar_seconds=self.interval_seconds(),
                          higher_trend=higher)
        plan = supervise(pos, reading, cfg, scale_out_qty=self.scale_out_qty(pos))
        if plan:
            self.apply_plan(pos, plan, price)

    def apply_plan(self, pos, plan, price: float) -> None:
        """
        Execute a supervisor Plan. The only place in this module that spends
        money on the strength of one.
        """
        if plan.exit_now:
            log.info("%s supervisor exit: %s", pos.symbol, plan.why)
            self.close_position(f"supervisor -- {plan.why}", symbol=pos.symbol)
            self.notify.send(Event.DAILY_SUMMARY,
                             f"{pos.symbol} closed by the supervisor.\n{plan.why}",
                             symbol=pos.symbol)
            return

        if plan.stop is not None:
            move = abs(plan.stop - pos.stop) / price * 100 if price else 0.0
            if move >= self.MIN_STOP_MOVE_PCT:
                if self.replace_protective(pos, "stop", plan.stop):
                    log.info("%s stop -> %.8g: %s", pos.symbol, plan.stop, plan.why)
                    pos.stop = plan.stop

        if plan.target is not None or plan.target_qty is not None:
            level = plan.target if plan.target is not None else pos.take_profit
            qty = plan.target_qty if plan.target_qty is not None else pos.qty
            if self.replace_protective(pos, "tp", level, qty=qty):
                log.info("%s take-profit -> %.8g x %g: %s",
                         pos.symbol, level, qty, plan.why)
                pos.take_profit = level
                if plan.target_qty is not None:
                    pos.runner = True
                    self.notify.send(
                        Event.DAILY_SUMMARY,
                        f"{pos.symbol}: banking {qty:g} at {level:,.6g} and "
                        f"letting the rest run.\n{plan.why}", symbol=pos.symbol)

    def replace_protective(self, pos, leg: str, level: float,
                           qty: float | None = None) -> bool:
        """
        Move one protective order. Returns True only if the new one is live.

        PLACE FIRST, CANCEL SECOND, for the same reason close_position closes
        before it cancels. Cancelling first opens a window where the position
        has no protection, and if the replacement then fails the account sits
        naked. Both legs are reduceOnly, so a brief overlap is harmless: the
        one that triggers second can only close what is already gone, and
        Binance clamps it to nothing.
        """
        old_id = pos.stop_order_id if leg == "stop" else pos.tp_order_id
        exit_side = "SELL" if pos.is_long else "BUY"
        rules = self.rules_for(pos.symbol)
        price_s = rules.round_price(level) if rules else f"{level}"
        qty_s = rules.round_qty(qty if qty is not None else pos.qty) if rules \
            else f"{qty if qty is not None else pos.qty}"
        self._seq += 1
        new_id = client_order_id("s" if leg == "stop" else "t", self._seq)
        kind = "STOP_MARKET" if leg == "stop" else "TAKE_PROFIT_MARKET"
        try:
            self.api.algo_order(symbol=pos.symbol, side=exit_side, type=kind,
                                triggerPrice=price_s, quantity=qty_s,
                                reduceOnly="true", workingType="MARK_PRICE",
                                clientAlgoId=new_id)
        except BinanceError as e:
            # The old order is still on the book. Nothing is unprotected.
            log.warning("%s: could not move the %s to %s (%s); leaving it where "
                        "it is", pos.symbol, leg, price_s, e)
            return False
        if old_id:
            try:
                self.api.cancel_algo_order(old_id)
            except BinanceError as e:
                log.error("%s: new %s %s is live but cancelling the old one (%s) "
                          "failed: %s. Both are reduceOnly, so the tighter one "
                          "wins and the other closes nothing.",
                          pos.symbol, leg, new_id, old_id, e)
        if leg == "stop":
            pos.stop_order_id = new_id
            self.state.stop_order_id = new_id
        else:
            pos.tp_order_id = new_id
        return True

    def simulate_entry(self, price: float, symbol: str | None = None) -> None:
        """
        Fill resting dry-run entries only when price reaches them, and expire
        them on the same clock the live path uses. (QA R4)

        Keyed by symbol so a portfolio of resting entries resolves
        independently -- one filling must not disturb the others.
        """
        if not self._dry_pending:
            return
        # ONLY the symbol that ticked. Iterating everything and falling back to
        # the caller's price meant a DOGEUSDT tick at 0.0860 was used as
        # COLLECTUSDT's price, filling a limit resting at 0.0890 against a
        # market it has nothing to do with.
        symbols = [symbol] if symbol else []
        minutes = self.cfg.risk.entry_expiry_minutes

        for sym in symbols:
            pending = self._dry_pending.get(sym)
            if pending is None:
                continue

            if minutes > 0 and self._entry_placed_at:
                age = (time.time() - self._entry_placed_at) / 60.0
                if age >= minutes:
                    del self._dry_pending[sym]
                    log.info("dry_run: %s entry expired unfilled after %.1f min",
                             sym, age)
                    self.notify.send(Event.DAILY_SUMMARY,
                                     f"DRY RUN -- {sym} entry expired unfilled "
                                     f"after {age:.0f} min. No trade.", symbol=sym)
                    continue

            px = (self.last_prices or {}).get(sym)
            if not px:
                continue        # no tick for THIS symbol yet -- never guess
            reached = px <= pending.entry if pending.is_long else px >= pending.entry
            if not reached:
                continue

            del self._dry_pending[sym]
            # The simulated fill is this path's fill confirmation: without it
            # on_tick would stand the position down as an unfilled entry and
            # dry-run mode would never manage or close anything.
            pending.filled = True
            self.book[sym] = pending
            self.risk.record_fill()
            log.info("dry_run: %s entry filled at %.6f", sym, px)
            self.notify.send(Event.TRADE_OPEN,
                             f"DRY RUN -- {sym} entry filled at {px:,.4f}\n"
                             f"{pending.status_line(px)}", symbol=sym)

    def simulate_exit(self, price: float, symbol: str | None = None) -> None:
        """
        Resolve a dry-run position against real tick prices, so stops, targets,
        P&L accounting and the daily-target logic all run end to end with
        nothing sent to the exchange. (QA F8)
        """
        pos = self.book.get(symbol) if symbol else self.active
        if pos is None:
            return
        hit_stop = price <= pos.stop if pos.is_long else price >= pos.stop
        hit_tp = bool(pos.take_profit) and (
            price >= pos.take_profit if pos.is_long else price <= pos.take_profit)
        if not (hit_stop or hit_tp):
            return

        exit_px = pos.stop if hit_stop else pos.take_profit
        gross = (exit_px - pos.entry) * pos.qty
        if not pos.is_long:
            gross = -gross
        fees = (pos.entry * pos.qty * 0.0002) + (exit_px * pos.qty * 0.0005)
        pnl = gross - fees

        self.state.realized_today += pnl
        self.note_realized(pnl)
        self.risk.record_fill()
        self.equity += pnl
        event = Event.TP_HIT if pnl >= 0 else Event.SL_HIT
        prog = self.progress()
        self.notify.send(event,
                         f"DRY RUN -- simulated close at {exit_px:,.4f} "
                         f"for {pnl:+.2f} USDT\n{prog}", symbol=pos.symbol)
        self.release(pos.symbol)
        self._entry_placed_at = 0.0
        self.check_target_reached()

    def _tick_guard(self) -> bool:
        """Cheap safety checks that must not wait for a bar close. (QA F3)"""
        now = time.time()
        if now - self._last_guard < 2.0:
            return False
        self._last_guard = now
        return self.emergency_check()      # may set the stopping flag

    def on_bar(self, bar: BarClosed) -> None:
        # Every held symbol streams its own klines on the same socket. Taking
        # them all meant one series blended several markets -- so the regime
        # router and the single-symbol path read a chart that does not exist --
        # and decide() ran once per subscribed symbol, which is how the same
        # entry was placed three times inside one second. (QA R9)
        if bar.symbol and bar.symbol.upper() != self.cfg.symbol.upper():
            return
        self.bars.append(Bar(bar.open_time, bar.open, bar.high, bar.low, bar.close, bar.volume))
        self.bars = self.bars[-(self.strategy.warmup + 200):]
        self.decide()

    def on_order(self, upd: OrderUpdate) -> None:
        # Look the position up by symbol. Filtering on cfg.symbol dropped every
        # fill on a scanner-opened symbol -- so realized_today never moved, the
        # daily target could never fire, and slots were never freed. (QA S2)
        pos = self.position_for(upd.symbol)
        if pos is None:
            return
        log.info("order update %s %s %s rp=%.4f",
                 upd.client_order_id, upd.order_type, upd.status, upd.realized_pnl)

        # A partially filled entry means the real position is smaller than the
        # size we asked for. Track it rather than dropping the event. (QA F10)
        if upd.status == "PARTIALLY_FILLED":
            if upd.client_order_id == pos.entry_order_id:
                pos.qty = upd.cumulative_qty or pos.qty
                if upd.avg_price:
                    pos.entry = upd.avg_price
                log.info("%s entry partially filled: %s at %s",
                         upd.symbol, upd.cumulative_qty, upd.avg_price)
            return

        if upd.status != "FILLED":
            return

        # A stop or take-profit filling means the position is closed.
        closing = (upd.order_type in ("STOP_MARKET", "TAKE_PROFIT_MARKET",
                                       "TRAILING_STOP_MARKET")
                   or upd.client_order_id == pos.stop_order_id)

        if closing:
            pnl = upd.realized_pnl
            self.state.realized_today += pnl
            self.note_realized(pnl)
            self.state.save()
            self.sweep_gainer_profit(pos, pnl)
            event = Event.TP_HIT if pnl >= 0 else Event.SL_HIT
            if self.signals is not None and pos.entry:
                move = (upd.avg_price - pos.entry) / pos.entry * 100
                self.signals.closed(
                    upd.symbol, upd.avg_price,
                    move if pos.is_long else -move,
                    "take-profit" if pnl >= 0 else "stop-loss",
                    mode=self.cfg.mode, dry_run=self.cfg.dry_run)
            prog = self.progress()
            self.notify.send(
                event,
                f"{upd.symbol} closed at {upd.avg_price:,.4f} for "
                f"{pnl:+.2f} USDT\n{prog}\nequity ${self.equity:,.2f}",
                symbol=upd.symbol)
            self.release(upd.symbol)
            self.check_target_reached()

        elif upd.client_order_id == pos.entry_order_id:
            # Adopt the ACTUAL fill. Everything downstream -- unrealised P&L,
            # both progress bars, the 80% proximity thresholds -- was being
            # computed against the limit price we asked for rather than the
            # price we got. (QA F9)
            #
            # Guarded because reconcile_position reaches the same handler off
            # the polling path, and whichever of the two observes the fill
            # first must be the only one to count it: record_fill increments
            # total_trades, so a race between them would book the trade twice.
            if not pos.filled:
                pos.filled = True
                self.on_entry_filled(pos, upd.cumulative_qty, upd.avg_price)

    # -------------------------------------------------------------- periodic
    def periodic(self) -> None:
        now = time.time()
        if now - self._last_reconcile < RECONCILE_SECONDS:
            return
        self._last_reconcile = now

        self.emergency_check()
        self.resync_clock_if_due()

        snap = reconcile(self.api, self.cfg.symbol)
        self.actual_equity = snap["equity"]
        self.equity = self.sizing_equity(snap["equity"])

        self.rebase_day_start_equity()
        if self.state.roll_day_if_needed(self.equity):
            self.schedule.start_date = self.state.schedule_start_date
            step = self.schedule.escalates_today()
            if step and self.schedule.stop_when_reached:
                self.notify.send(Event.TARGET_RAISED,
                                 f"Day {self.schedule.day_number()}: target raised to "
                                 f"${step.usd_per_day:.2f}/day.\n"
                                 f"{self.schedule.describe(self.equity)}")
            self.notify.send(Event.DAILY_SUMMARY,
                             f"new day. equity ${self.equity:,.2f}\n"
                             f"{self.schedule.describe(self.equity)}")

        self.position_amt = snap["position_amt"]
        self.reconcile_position(snap)
        # Even with an empty book: an empty book is exactly when a position the
        # bot lost track of goes unnoticed (see reconcile_book).
        if (self.cfg.portfolio.enabled or self.gainer is not None
                or self.cfg.supervise.protect.watch.enabled):
            self.reconcile_book()
        try:
            self.monitor_positions(now)
        except Exception:
            log.exception("position monitor failed -- continuing")

        hb =self.cfg.alerts.heartbeat_minutes
        if hb and now - self._last_heartbeat > hb * 60:
            self._last_heartbeat = now
            prog = self.progress()
            self.notify.send(Event.DAILY_SUMMARY,
                             f"{prog}\nequity ${self.equity:,.2f}  "
                             f"price {self.last_price:,.4f}\n"
                             f"position: {'yes' if self.active else 'flat'}  "
                             f"trades today {self.state.trades_today}")

    def on_entry_filled(self, pos, qty: float, entry_price: float = 0.0) -> None:
        """
        A resting entry has become a real position. Correct the book to what
        was actually bought and tell the user once, here, rather than when the
        order was merely placed.

        With realtime false there is no user-data stream, so this is reached
        from reconcile_position -- the only thing on that path that ever sees
        a fill. Before it existed `pos.entry` kept the LIMIT price the bot
        asked for for the life of the trade, and every reading measured
        against it was off by the slippage: UAIUSDT logged "the trade is not
        in profit" on 2026-09-12 and then booked +0.0319.
        """
        asked = pos.entry
        if entry_price > 0:
            pos.entry = entry_price
        if qty > 0:
            pos.qty = qty
        self.risk.record_fill()
        slip = (pos.entry - asked) if entry_price > 0 else 0.0
        log.info("%s entry filled: %g @ %.8g (asked %.8g, slippage %+.8g)",
                 pos.symbol, pos.qty, pos.entry, asked, slip)
        self.notify.send(
            Event.TRADE_OPEN,
            f"{pos.symbol} entry filled: {pos.side} {pos.qty:g} @ "
            f"{pos.entry:,.6g}\n"
            f"asked {asked:,.6g}, slippage {slip:+.6g}\n"
            f"SL {pos.stop:,.6g}   TP {pos.take_profit:,.6g}",
            symbol=pos.symbol)

    def reconcile_position(self, snap: dict, symbol: str | None = None) -> None:
        """
        Decide whether ONE tracked position is really gone.

        Symbol-scoped throughout. It previously ended each branch with
        `self.active = None`, which routes through the property setter and
        replaces the whole book -- so reconciling the configured symbol dropped
        tracking for every scanner-opened position while they were still open
        on the exchange. Exactly the lesson close_position already carried, not
        applied here. (QA S3)
        """
        symbol = symbol or self.cfg.symbol
        pos = self.book.get(symbol)
        if pos is None or self.cfg.dry_run:
            return                      # dry-run positions are simulated locally

        if snap["position_amt"] != 0.0:
            # The exchange reporting a size IS the fill confirmation on the
            # polling path, where there is no user-data stream to deliver one.
            # Everything gated on `filled` starts here.
            if not pos.filled:
                pos.filled = True
                self.on_entry_filled(pos, abs(float(snap["position_amt"])),
                                     float(snap.get("entry_price") or 0.0))
            self._entry_placed_at = self._entry_placed_at or time.time()
            self._flat_reconciles = 0
            return

        ours = {pos.entry_order_id, pos.stop_order_id, pos.tp_order_id}
        still_open = ours & snap.get("open_order_ids", set())

        # A resting ENTRY is a live trade waiting to happen -- keep tracking it,
        # subject to its own expiry.
        if pos.entry_order_id in still_open:
            self.expire_stale_entry(snap, symbol)
            return

        # Flat with the entry gone is ambiguous until the fill is confirmed.
        # reconcile_book reads positions BEFORE open orders, so an entry that
        # fills between the two reads looks exactly like a finished trade:
        # no size, no entry, a stop still listed. On 2026-09-14 that cancelled
        # LITUSDT's stop and take-profit one second after its entry filled and
        # left a live 3.7 long unprotected and untracked. Ask again, for this
        # symbol alone, before letting go of anything.
        if not pos.filled:
            try:
                rows = self.api.positions(symbol)
            except BinanceError as e:
                log.error("%s reads flat with its entry gone and the position "
                          "could not be re-checked (%s); keeping it for the "
                          "next reconcile", symbol, e)
                return
            row = next((r for r in rows or []
                        if float(r.get("positionAmt") or 0.0) != 0.0), None)
            if row is not None:
                log.warning("%s entry filled between reconcile reads; keeping "
                            "its protective orders", symbol)
                self.reconcile_position(
                    {"position_amt": float(row["positionAmt"]),
                     "entry_price": float(row.get("entryPrice") or 0.0),
                     "open_order_ids": snap.get("open_order_ids", set())},
                    symbol=symbol)
                return

        # Anything else still listed is a leftover STOP or TAKE_PROFIT, which
        # carry closePosition:true -- with the account flat the trade is over
        # and the order is stale. Holding it here used to park the bot forever.
        # (QA R5)
        if still_open:
            log.warning("%s flat but protective order(s) %s still listed; "
                        "cancelling and releasing", symbol, sorted(still_open))
            try:
                self.api.cancel_all(symbol)
            except BinanceError as e:
                log.error("could not cancel stale protective orders: %s", e)
            self.notify.send(
                Event.DAILY_SUMMARY,
                f"{symbol} is flat but {len(still_open)} protective order(s) "
                f"were still listed. Cancelled them and released tracking.",
                symbol=symbol)
            self.book_exchange_close(pos)
            self.release(symbol)
            self._entry_placed_at = 0.0
            return

        log.info("%s closed exchange-side and no orders remain; clearing", symbol)
        self.book_exchange_close(pos)
        self.release(symbol)
        self._entry_placed_at = 0.0

    def _scan_budget(self) -> float:
        """
        The largest order the scanner should treat as fundable.

        Normally this is the risk-derived size: a symbol whose minimum order
        costs more than that cannot be traded at the configured risk, so it is
        not a candidate and the scanner drops it.

        take_minimum_order (aggressive mode) changes that -- the bot rounds UP
        to a symbol's minimum rather than skipping it -- so the real bound
        becomes the leverage cap, the same one risk.size_position and
        portfolio.allocate already enforce. Leaving the risk-derived figure
        here rejects EVERY symbol on a small account before sizing is ever
        reached: at $2.45, 2% over a 7% stop is a $0.70 budget, under every $5
        minimum on the venue, and the scan reports "no candidate passed the
        filters" with no hint that the budget was the reason.
        """
        budget = (self.equity * self.cfg.risk.risk_per_trade_pct / 100
                  / self.cfg.portfolio.stop_distance)
        if self.cfg.risk.take_minimum_order:
            ceiling = (self.equity * self.cfg.risk.max_leverage
                       * self.cfg.risk.max_position_pct / 100.0)
            budget = max(budget, ceiling)
        return budget

    def reconcile_book(self) -> dict:
        """
        Reconcile EVERY held symbol in two REST calls, as the plan specified.

        positions() and open_orders() with no symbol each return everything,
        so this costs the same two calls whether one position is open or forty
        -- and it is what makes "you closed it on Binance yourself" actually
        get noticed for a scanner symbol.
        """
        try:
            live = {r["symbol"]: r for r in self.api.positions()
                    if not self.is_manual(r["symbol"])}
            # Stops are algo orders now and are absent from open_orders(), so
            # both lists are needed -- on the first alone every protected
            # position looks like it lost its stop. (Binance algo migration)
            orders = list(self.api.open_orders()) + list(self.api.open_algo_orders())
        except BinanceError as e:
            log.error("book reconcile failed: %s", e)
            return {}

        by_symbol: dict[str, set] = {}
        for o in orders:
            by_symbol.setdefault(o["symbol"], set()).add(o["clientOrderId"])

        for symbol in list(self.book):
            row = live.get(symbol)
            self.reconcile_position(
                {"position_amt": float(row["positionAmt"]) if row else 0.0,
                 # The average price actually paid. On the polling path this is
                 # the only place the real fill price is ever seen.
                 "entry_price": float(row.get("entryPrice") or 0.0) if row else 0.0,
                 "open_order_ids": by_symbol.get(symbol, set())},
                symbol=symbol)
        self.protect_positions(live, orders)
        self.warn_untracked(live)
        return live

    def protect_positions(self, live: dict, orders: list) -> None:
        """
        The protection watchdog. Every open position gets a stop-loss and a
        take-profit on the exchange; any that is missing one is repaired here,
        and one the bot is not tracking at all is adopted first.

        Runs on every reconcile, halted or not: a halt stops NEW trades, and
        the STGUSDT long of 2026-09-19 sat naked for four hours precisely
        because the halt was the only thing that happened. See bot/protect.py
        for how the levels are chosen.
        """
        pcfg = self.cfg.supervise.protect
        if not pcfg.watch.enabled or self.cfg.dry_run:
            return
        by_symbol: dict[str, list] = {}
        for o in orders:
            by_symbol.setdefault(o.get("symbol", ""), []).append(o)
        for symbol, row in live.items():
            try:
                amt = float(row.get("positionAmt") or 0.0)
            except (TypeError, ValueError):
                continue
            if amt == 0.0:
                continue
            if symbol not in self.book:
                if not pcfg.watch.adopt_untracked:
                    continue            # warn_untracked reports it
                pos = self.adopt_row({**row, "symbol": symbol},
                                     by_symbol.get(symbol, []))
                self.notify.send(
                    Event.ERROR,
                    f"{symbol}: found {amt:g} open (entry {pos.entry:,.6g}) "
                    f"that the bot was not tracking. It is tracked now and "
                    f"will be protected and supervised.", symbol=symbol)
            try:
                self.ensure_protected(symbol, by_symbol.get(symbol, []))
            except Exception:
                # One symbol's surprise must not stop the others being checked.
                log.exception("%s: protection check failed", symbol)

    def ensure_protected(self, symbol: str, orders: list) -> str:
        """
        Put back whatever protection one tracked position is missing.

        Returns "ok" (both orders were there), "protected" (repaired),
        "closed" (closed at market instead), "failed" (still unprotected) or
        "skipped" (not a filled position, or nothing could be read).
        """
        pos = self.book.get(symbol)
        if pos is None or not pos.filled:
            return "skipped"
        failures = getattr(self, "_protect_failures", None)
        if failures is None:
            failures = self._protect_failures = {}
        stop_o, tp_o = self.protective_legs(orders)
        # A position run with no take-profit on purpose (gainer ladder) is
        # complete with its stop alone.
        wants_tp = not pos.no_target
        if stop_o and (tp_o or not wants_tp):
            failures.pop(symbol, None)
            return "ok"

        # Something looks missing. Read again, for this symbol alone, before
        # acting: reconcile reads positions BEFORE orders, so a stop that
        # triggered in between reads as "open with no stop", and a new stop on
        # a position that no longer exists is the last thing wanted.
        try:
            rows = self.api.positions(symbol)
            fresh = (list(self.api.open_orders(symbol))
                     + list(self.api.open_algo_orders(symbol)))
            mark = float(self.api.mark_price(symbol)["markPrice"])
        except (BinanceError, AttributeError, KeyError, TypeError, ValueError) as e:
            log.error("%s looks unprotected but could not be re-read (%s); "
                      "retrying next reconcile", symbol, e)
            return "skipped"
        row = next((r for r in rows or []
                    if float(r.get("positionAmt") or 0.0) != 0.0), None)
        if row is None:
            return "skipped"            # closed meanwhile; reconcile books it
        stop_o, tp_o = self.protective_legs(fresh)
        if stop_o and (tp_o or not wants_tp):
            failures.pop(symbol, None)
            return "ok"
        pos.qty = abs(float(row["positionAmt"]))

        a, er = self.market_reading(symbol)
        plan = plan_protection(
            long=pos.is_long, mark=mark, atr=a, efficiency=er,
            has_stop=stop_o is not None,
            has_target=tp_o is not None or not wants_tp,
            planned_stop=pos.stop, planned_target=pos.take_profit,
            cfg=self.cfg.supervise.protect)
        missing = " and ".join(n for n, o in (("stop-loss", stop_o),
                                               ("take-profit", tp_o or not wants_tp))
                               if not o)
        log.critical("%s is open with no %s: %s", symbol, missing, plan.why)

        if plan.close_now:
            closed = self.close_position(f"protection watchdog -- {plan.why}",
                                         symbol=symbol)
            self.notify.send(
                Event.ERROR,
                f"{symbol} had no {missing}, and the market is already past "
                f"its planned stop. " + ("Closed at market." if closed else
                "Closing it FAILED -- close it on Binance."), symbol=symbol)
            failures.pop(symbol, None)
            return "closed" if closed else "failed"

        placed = []
        stop_ok = True
        if plan.stop is not None:
            # The recorded id names an order that is gone; cancelling it after
            # the replacement lands would only log a spurious failure.
            pos.stop_order_id = ""
            stop_ok = self.replace_protective(pos, "stop", plan.stop)
            if stop_ok:
                pos.stop = plan.stop
                if pos.initial_risk <= 0:
                    # An adopted position whose 1R was unknown: the stop just
                    # placed IS the risk being carried now, so the supervisor
                    # measures from it rather than standing down.
                    pos.initial_stop = plan.stop
                    pos.initial_risk = abs(mark - plan.stop)
                placed.append(f"SL {plan.stop:,.6g}")
        if plan.target is not None:
            pos.tp_order_id = ""
            if self.replace_protective(pos, "tp", plan.target):
                pos.take_profit = plan.target
                if not pos.initial_target:
                    pos.initial_target = plan.target
                placed.append(f"TP {plan.target:,.6g}")

        if stop_ok and not placed:
            # Only a take-profit was missing and it was refused. The stop is
            # on the book, so the position is protected; say so once, retry.
            failures.pop(symbol, None)
            self.notify.send(
                Event.ERROR,
                f"{symbol} has no take-profit and placing one failed. Its "
                f"stop-loss is in place. Retrying every minute.",
                dedupe_key=f"protect-tp:{symbol}", symbol=symbol)
            return "failed"
        if stop_ok:
            failures.pop(symbol, None)
            self.notify.send(
                Event.ERROR,
                f"{symbol} was open with no {missing}. The watchdog placed "
                f"{', '.join(placed) or 'nothing'} (mark {mark:,.6g}).\n"
                f"{plan.why}", symbol=symbol)
            return "protected"

        n = failures[symbol] = failures.get(symbol, 0) + 1
        limit = int(self.cfg.supervise.protect.failure.close_after_attempts)
        if limit and n >= limit:
            closed = self.close_position(
                f"protection watchdog -- no stop could be placed after {n} "
                f"attempts", symbol=symbol)
            self.notify.send(
                Event.ERROR,
                f"{symbol}: no stop could be placed after {n} attempts. "
                + ("Closed at market." if closed else
                   "Closing it FAILED too -- close it on Binance."),
                symbol=symbol)
            if closed:
                failures.pop(symbol, None)
            return "closed" if closed else "failed"
        self.notify.send(
            Event.ERROR,
            f"{symbol} has no stop-loss and placing one failed "
            f"(attempt {n}" + (f" of {limit}" if limit else "") + "). "
            "Retrying next minute" + ("; it is closed at market if that "
            "keeps failing." if limit else "."),
            dedupe_key=f"protect:{symbol}:{n}", symbol=symbol)
        return "failed"

    def market_reading(self, symbol: str) -> tuple[float, float]:
        """(ATR in price units, efficiency ratio) of a symbol's recent bars,
        with 0.0 / -1.0 standing for unknown -- the same reading the
        supervisor takes."""
        try:
            bars = self.held_bars(symbol)
        except Exception as e:          # no strategy warmup, no bars: unknown
            log.debug("%s: no bars for a market reading (%s)", symbol, e)
            bars = []
        params = self.cfg.params or {}
        atr_period = int((params.get("trend") or {}).get("atr_period", 14))
        er_window = int((params.get("regime") or {}).get("window", 30))
        a = true_range(bars, atr_period) if len(bars) > atr_period else 0.0
        er = efficiency_ratio(bars, er_window) if len(bars) > er_window else -1.0
        return a, er

    def warn_untracked(self, live: dict) -> None:
        """
        Say so, loudly, when the exchange holds a position the book does not.

        Nothing else would. The per-minute "reconciled:" line only ever read
        cfg.symbol, so on 2026-09-13 it logged "position=0.0" for four hours
        while an untracked KAVAUSDT long sat open with no stop, holding the
        margin that every new signal was then refused for. Report only; the
        bot does not trade a position it did not size.
        """
        for symbol, row in live.items():
            try:
                amt = float(row.get("positionAmt") or 0.0)
            except (TypeError, ValueError):
                continue
            if amt == 0.0 or symbol in self.book:
                continue
            log.warning("%s: exchange holds %s that the bot is NOT tracking "
                        "(entry %s, unrealised %s); no stop is managed for it",
                        symbol, amt, row.get("entryPrice"),
                        row.get("unRealizedProfit"))
            self.notify.send(
                Event.ERROR,
                f"{symbol}: the exchange holds {amt:g} (entry "
                f"{row.get('entryPrice')}) that the bot is NOT tracking. It has "
                f"no managed stop and is using margin. Set a stop-loss on "
                f"Binance or close it there, or turn on "
                f"supervise.protect.watch.adopt_untracked to have the bot take "
                f"it over and protect it.",
                dedupe_key=f"untracked:{symbol}:{amt}", symbol=symbol)

    def expire_stale_entry(self, snap: dict, symbol: str | None = None) -> None:
        """
        An entry that never fills would otherwise hold a slot forever and keep
        the bot out of the market. Cancel it after entry_expiry_minutes.
        """
        symbol = symbol or self.cfg.symbol
        pos = self.book.get(symbol)
        if pos is None or not self._entry_placed_at:
            return
        if pos.entry_order_id not in snap.get("open_order_ids", set()):
            return
        minutes = self.cfg.risk.entry_expiry_minutes
        if minutes <= 0:
            return
        age = (time.time() - self._entry_placed_at) / 60.0
        if age < minutes:
            return
        log.info("%s entry %s unfilled after %.1f min -- cancelling",
                 symbol, pos.entry_order_id, age)
        if not self.cfg.dry_run:
            try:
                self.api.cancel_all(symbol)
            except BinanceError as e:
                log.error("could not cancel stale entry: %s", e)
                return
        self.notify.send(Event.DAILY_SUMMARY,
                         f"{symbol} entry expired unfilled after {age:.0f} min; "
                         f"cancelled.")
        self.release(symbol)
        self._entry_placed_at = 0.0

    def emergency_check(self) -> bool:
        """
        Checked off the bar-close path, every tick and every reconcile. (QA F3)

        Returns True when NO NEW TRADES should open. It does not stop the
        process: halting and shutting down are different things.

        They used to be the same thing, and the consequence was severe --
        pressing Halt raised KeyboardInterrupt, which reached shutdown(), which
        cancelled every order including the protective stop, and exited. The
        button a worried user reaches for was the one that stripped their
        protection. Halting now keeps the loop alive so the position stays
        monitored and its stop stays on the book. (QA R1)

        Only the KILL file stops the process, and it does so through kill(),
        which never leaves a naked position. (QA R2)
        """
        if KILL_FILE.exists():
            self.trigger_kill(f"kill file present at {KILL_FILE.resolve()}")
            return True
        if self.state.halted:
            self.notify.send(Event.HALT,
                             f"{self.state.halt_reason}\n\n"
                             f"No new trades. Any open position and its stop are "
                             f"untouched and still monitored.",
                             dedupe_key=f"halt:{self.state.halt_reason[:40]}")
            return True
        return False

    def resync_clock_if_due(self) -> None:
        """
        Re-measure the clock offset periodically.

        It was measured once at startup and then only after a -1021 rejection,
        i.e. after requests had already begun failing. A process that runs for
        weeks drifts, so measure before it bites rather than after.
        """
        # Defensive throughout: this runs inside periodic(), which is the
        # reconciliation path. A clock check must never be the reason the bot
        # stops noticing that a position closed.
        sync = getattr(self.api, "sync_clock", None)
        if not callable(sync):
            return
        if time.time() - (getattr(self.api, "last_sync", 0) or 0) < CLOCK_RESYNC_SECONDS:
            return
        before = getattr(self.api, "_offset_ms", 0)
        try:
            after = sync()
        except Exception as e:
            log.warning("clock resync failed: %s", e)
            return
        if after is None:
            return
        warn_at = getattr(self.api, "DRIFT_WARN_MS", 500)
        if abs(after) > warn_at:
            self.notify.send(
                Event.ERROR,
                f"Clock offset is {after} ms against a {5000} ms window.\n"
                f"Signed requests fail once this grows. Check chrony on the host.",
                dedupe_key=f"drift:{abs(after) // 200}")
        if abs(after - before) > 200:
            log.info("clock offset moved %+d ms since the last check",
                     after - before)

    def poll_prices(self) -> None:
        """
        Refresh the price cache over REST, for the configured symbol and every
        symbol actually held or resting.

        Polling mode never populated `last_prices` at all: on_tick is its only
        writer and on_tick only runs off the websocket. So with realtime false
        -- the supported configuration on this host -- every price-derived
        reading was dead. Unrealised P&L, and distance to TP and SL, sat at
        0.00 because _position_book found no price for the symbol; /status
        showed the configured symbol's mark price fetched once at startup and
        never updated again; and approach alerts could not fire.

        Routed through on_tick so the polling path and the stream path share
        one set of consequences, rather than growing a second, quieter copy.
        """
        symbols = {self.cfg.symbol.upper()}
        symbols.update(s.upper() for s in self.book)
        symbols.update(s.upper() for s in (self._dry_pending or {}))
        try:
            prices = self.api.mark_prices(sorted(symbols))
        except BinanceError as e:
            log.error("price poll failed: %s", e)
            return
        now_ms = int(time.time() * 1000)
        for sym, px in prices.items():
            self.on_tick(Tick(symbol=sym, mark_price=px, event_time=now_ms))
        self._last_price_poll = time.time()

    def poll_once(self) -> None:
        """Fallback path when realtime is disabled."""
        self.poll_prices()
        klines = self.api.klines(self.cfg.symbol, self.cfg.interval,
                                 limit=self.strategy.warmup + 10)
        bars = [Bar.from_kline(k) for k in klines[:-1]]
        if bars and bars[-1].open_time != self.state.last_bar_open_ms:
            self.state.last_bar_open_ms = bars[-1].open_time
            self.bars = bars
            self.decide()

    # -------------------------------------------------------------- decision
    def progress(self):
        """Today's progress as every alert prints it: against the dollar
        target when targets.stop_when_reached is on, against the day's
        opening equity when it is off, plus the net since the last restart."""
        equity = self.state.day_start_equity or self.equity
        return self.schedule.progress(self.state.realized_today, equity=equity,
                                      since_restart=self.session_realized)

    def note_realized(self, pnl: float) -> None:
        """Every booked close passes through here, on every path."""
        self.session_realized += pnl

    def after_close(self, pos: ActivePosition, how: str, pnl: float) -> None:
        """Journal a booked close, and queue a supervisor exit for review."""
        self.sweep_gainer_profit(pos, pnl)
        if self.journal is not None:
            self.journal.record(pos, pnl, closed_by=how, mode=self.cfg.mode)
        reason = pos.exit_reason or ""
        if (self.review is not None and reason.startswith("supervisor")
                and self.cfg.supervise.monitor.review_exits):
            self.review.add(pos, pnl, reason)

    def sweep_gainer_profit(self, pos: ActivePosition, pnl: float) -> None:
        """gainer.sweep: bank part of a winning gainer trade, then check the
        principal rule. Never raises."""
        owner = {"gainer": self.gainer, "squeeze": self.squeeze}.get(
            getattr(pos, "strategy", ""))
        if owner is None:
            return
        try:
            owner.note_close(pnl)
            owner.sweep_profit(pos.symbol, pnl)
            owner.check_principal()
        except Exception:
            log.exception("gainer sweep after %s failed", pos.symbol)

    def sizing_equity(self, actual: float) -> float:
        """effective_equity, less money set aside for the Funding wallet: a
        transfer that failed must not be traded and lost meanwhile."""
        reserved = sum(m.reserved_usdt for m in (self.gainer, self.squeeze) if m is not None)
        return max(0.0, self.effective_equity(actual) - reserved)

    def monitor_positions(self, now: float | None = None) -> None:
        """
        The supervisor's report card, run from periodic():
          - resolve supervisor-exit reviews (every 15 minutes)
          - the open-positions report (every monitor.report_minutes)
        """
        now = time.time() if now is None else now
        mcfg = self.cfg.supervise.monitor
        if self.review is not None and self.review.pending \
                and now - self._last_review_check >= 900:
            self._last_review_check = now

            def bars(symbol):
                return [Bar.from_kline(k)
                        for k in self.api.klines(symbol, "15m", limit=120)]
            for r in self.review.resolve(bars, expire_hours=mcfg.review_hours):
                text = describe_review(r, self.review.totals)
                log.info("%s", text.replace("\n", " "))
                self.notify.send(Event.DAILY_SUMMARY, text, symbol=r.symbol)

        if (mcfg.report_minutes > 0 and self.book
                and now - self._last_position_report >= mcfg.report_minutes * 60):
            self._last_position_report = now
            rows = [(p, (self.last_prices or {}).get(sym, 0.0),
                     bool(p.stop_order_id) and bool(p.tp_order_id or not p.take_profit))
                    for sym, p in self.book.items() if p.filled]
            text = position_report(rows)
            if text:
                self.notify.send(Event.DAILY_SUMMARY,
                                 f"{text}\n{self.progress()}")

    def check_target_reached(self) -> bool:
        prog = self.progress()
        if prog.reached and not self.state.target_reached_today:
            self.state.target_reached_today = True
            self.state.save()
            if not prog.enforced:
                # The target decides nothing when it is off; announcing it
                # "banked" made a $2 figure look like a rule being followed.
                return False
            self.notify.send(
                Event.TARGET_REACHED,
                f"Day {prog.day} target of ${prog.target:.2f} banked "
                f"(${prog.realized:+.2f}).\n"
                + ("Closing every open position and standing down for the day."
                   if prog.stop_trading else "Continuing to trade."))
            # Standing down is not enough once several positions are open: the
            # day's gain can still evaporate while they run. Flatten. (D3)
            if prog.stop_trading and self.book:
                self.close_all(f"daily target of ${prog.target:.2f} reached")
        return prog.stop_trading

    # ---------------------------------------------------------- portfolio
    def portfolio_cycle(self) -> int:
        """
        Scan, allocate, and fill whatever slots are free.

        Allocation is recomputed from the number of coins that qualified, so a
        day with one candidate sizes differently from a day with fifty. Every
        candidate then goes through the SAME per-trade sizing and portfolio
        gate as a single-symbol trade -- this layer decides how many and how
        big, never whether a position gets a stop.
        """
        pf = self.cfg.portfolio
        if not pf.enabled or self.scanner is None:
            return 0

        # stale(): a bar closed after the cached scan, so its bars would price
        # the signal off a market that has moved on. (AKEUSDT, 2026-09-11)
        if self.scanner.due() or self.scanner.last is None or self.scanner.stale():
            self.scanner.scan(risk_budget_notional=self._scan_budget(),
                              rules_for=self.rules_for)

        result = self.scanner.last
        if result is None or not result.ranked:
            return 0

        alloc = allocate(self.equity, len(result.ranked),
                         portfolio_risk_pct=pf.portfolio_risk_pct,
                         single_position_cap_pct=pf.single_position_cap_pct,
                         max_leverage=self.cfg.risk.max_leverage,
                         stop_distance=pf.stop_distance,
                         hard_cap=pf.hard_cap,
                         min_upsize=self.cfg.risk.take_minimum_order)
        pf.resolved_slots = alloc.slots
        pf.resolved_risk_pct = alloc.per_position_risk_pct
        if not alloc.slots:
            log.info("portfolio: %s", alloc)
            return 0

        # A resting dry-run entry occupies a slot exactly as a filled one does.
        # Counting only `book` let the next cycle re-enter the same symbol --
        # duplicate "limit entry resting" alerts, the older entry silently
        # overwritten, and the slot and leverage caps measured against a book
        # that under-reported what was committed. (QA R9)
        pending = self._dry_pending or {}
        committed = {**self.book, **pending}

        free = alloc.slots - len(committed)
        if free <= 0:
            return 0
        log.info("portfolio: %s | %d held, %d resting, %d free",
                 alloc, len(self.book), len(pending), free)

        opened = 0
        for cand in result.ranked:
            if opened >= free:
                break
            if cand.symbol in committed:
                continue
            signal = self.strategy.on_bars(cand.bars, 0.0)
            if signal is None:
                continue

            sized = self.risk.size_position(
                self.equity, signal.entry, signal.stop,
                self.rules_for(cand.symbol),
                risk_pct_override=alloc.per_position_risk_pct)
            if not sized:
                log.info("portfolio: %s rejected by risk -- %s",
                         cand.symbol, sized.reason)
                continue

            gate = self.risk.check_portfolio(committed, self.equity,
                                             sized.qty_notional, cand.symbol, pf)
            if not gate:
                log.info("portfolio: %s refused -- %s", cand.symbol, gate.reason)
                continue

            self.place(signal, sized.qty_notional, sized.reason,
                      symbol=cand.symbol, atr_pct=cand.atr_pct)
            # Subscribe for a RESTING entry too, not only a filled position --
            # in dry run the entry sits in _dry_pending and would otherwise
            # never receive a tick of its own.
            placed = (self.book.get(cand.symbol)
                      or (self._dry_pending or {}).get(cand.symbol))
            if placed is not None:
                committed[cand.symbol] = placed
            if placed is not None and self.stream is not None:
                self.stream.add_symbol(cand.symbol)
            opened += 1

        if opened:
            log.info("portfolio: placed %d entry order(s), %d tracked",
                     opened, len(self.book))
        return opened

    def decide(self) -> None:
        if not self.bars:
            return
        gate = self.risk.preflight(self.equity)
        if not gate:
            log.info("no trading: %s", gate.reason)
            return

        if self.check_target_reached():
            log.info("daily target already met; standing down until tomorrow")
            return

        if self.cfg.portfolio.enabled:
            self.portfolio_cycle()
            return

        if self.active is not None:
            return

        signal = self.strategy.on_bars(self.bars, self.position_amt)
        if signal is None:
            log.info("bar close %.4f equity %.2f -- no signal",
                     self.bars[-1].close, self.equity)
            return

        # Checked against the position the EXCHANGE reports, not local tracking,
        # so the averaging-down block is enforced in production and not only in
        # its unit test. (QA F7)
        adds = self.risk.check_add_to_position(self.position_amt, signal.side)
        if not adds:
            log.info("signal ignored: %s", adds.reason)
            return

        sized = self.risk.size_position(self.equity, signal.entry, signal.stop, self.rules)
        if not sized:
            log.warning("signal rejected by risk: %s", sized.reason)
            return

        self.place(signal, sized.qty_notional, sized.reason,
                  atr_pct=realised_vol_pct(self.bars, 14))

    # ---------------------------------------------------------------- orders
    def protective_levels_crossed(self, symbol: str, side: str,
                                  stop: float, tp: float,
                                  entry: float = 0.0) -> str:
        """
        Why this trade's stop or take-profit is already on the wrong side of
        the market, or "" when both are placeable.

        Binance rejects a trigger the mark price has already passed (-2021),
        and place() halts on any protective-order failure -- correctly, since
        it cannot tell a transient refusal from a real one. A signal priced
        off stale bars is not a fault to halt over, it is a trade that no
        longer exists, so it is caught here, before anything is sent.

        An unreadable mark price returns "" and leaves the halt as the
        backstop, rather than skipping a trade on a guess.

        With `entry`, it also refuses a stop that is merely TOO CLOSE. A long
        limit priced above the market fills at the market, so the stop ends up
        nearer than planned: STGUSDT's 0.1566 buy filled at 0.1523 on
        2026-09-19 with its stop at 0.1513, 0.66% away, and the mark was
        through it a second later. See protect.stop_room.
        """
        try:
            mark = float(self.api.mark_price(symbol)["markPrice"])
        except (BinanceError, AttributeError, KeyError, TypeError, ValueError) as e:
            log.warning("%s: no mark price to check the stop against (%s)", symbol, e)
            return ""
        if mark <= 0:
            return ""
        long = side == "BUY"
        if stop and (mark <= stop if long else mark >= stop):
            return f"mark {mark} is already through the stop {stop}"
        if tp and (mark >= tp if long else mark <= tp):
            return f"mark {mark} is already through the take-profit {tp}"
        ecfg = self.cfg.supervise.protect.entry
        need = ecfg.min_stop_room_frac
        if ecfg.enabled and entry > 0 and stop and need > 0:
            room = stop_room(long=long, entry=entry, stop=stop, mark=mark)
            if room < need:
                return (f"price moved from {entry} to mark {mark} since the "
                        f"signal: only {room:.0%} of the planned distance to "
                        f"the stop {stop} is left (need {need:.0%})")
        return ""

    def recover_failed_protection(self, signal, symbol: str, leg: str,
                                  err: BinanceError, entry_id: str,
                                  stop: float, tp: float) -> None:
        """
        A stop or take-profit was refused right after the entry was sent.

        This used to cancel everything, halt, and announce "Nothing is open"
        without looking. cancel_all() cancels ORDERS: an entry that had already
        filled -- a limit priced above the market fills at once -- stays open,
        and on 2026-09-19 that left 71 STGUSDT long with no stop for hours
        while the halt blocked everything else.

        Now the position is read back after the cancel:

          flat, refusal was -2021   the market simply moved; the trade no
                                    longer exists. Skip it; no halt.
          flat, any other refusal   halt, as before -- it may not be
                                    transient. "Nothing is open" is now true.
          filled                    track it and hand it to the protection
                                    watchdog at once. If it cannot be
                                    protected, close it; halt only if even
                                    that fails.
          unreadable                halt, and say it is unknown.
        """
        try:
            self.api.cancel_all(symbol)
        except BinanceError as ce:
            log.error("%s: cancelling after the failed %s also failed: %s",
                      symbol, leg, ce)
        try:
            rows = self.api.positions(symbol)
            row = next((r for r in rows or []
                        if float(r.get("positionAmt") or 0.0) != 0.0), None)
        except (BinanceError, TypeError, ValueError) as re:
            self.state.halt(f"could not place protective {leg} on {symbol}: "
                            f"{err}; and whether the entry filled is unknown ({re})")
            self.notify.send(Event.HALT,
                             f"Could not place the {leg} on {symbol}: {err}\n"
                             f"Entry cancelled, but the position could not be "
                             f"read back. Check Binance for an open {symbol} "
                             f"position.", symbol=symbol)
            return

        if row is None:
            if err.code == -2021:
                log.warning("%s: the %s would have triggered at once; the entry "
                            "was cancelled before it filled. Trade skipped.",
                            symbol, leg)
                self.notify.send(
                    Event.DAILY_SUMMARY,
                    f"{symbol}: trade skipped. The market moved past the {leg} "
                    f"({err}) before it could be placed. The entry was "
                    f"cancelled before filling; nothing is open.", symbol=symbol)
                return
            self.state.halt(f"could not place protective {leg} on {symbol}: {err}")
            self.notify.send(Event.HALT, f"Could not place the {leg}: {err}\n"
                                         "Entry cancelled, bot halted. Nothing is open.")
            return

        # The entry filled. Track it with the levels it was planned with; the
        # watchdog restores those if the market still allows, rebuilds them
        # from the market if not, and closes it if the planned stop is gone.
        amt = float(row["positionAmt"])
        fill = float(row.get("entryPrice") or 0.0) or float(signal.entry)
        pos = ActivePosition(
            symbol=symbol, side=signal.side, entry=fill, stop=stop,
            take_profit=tp, qty=abs(amt), entry_order_id=entry_id, tag=entry_id,
            opened_ms=int(time.time() * 1000),
            initial_stop=stop, initial_target=tp,
            initial_risk=abs(fill - stop),
            ref_level=float(getattr(signal, "ref_level", 0.0) or 0.0),
            filled=True)
        self.book[symbol] = pos
        self.risk.record_attempt()
        self.risk.record_fill()
        log.critical("%s: the entry had already FILLED (%g @ %.8g); handing it "
                     "to the protection watchdog", symbol, abs(amt), fill)
        outcome = self.ensure_protected(symbol, [])
        if outcome in ("protected", "ok", "closed"):
            if outcome != "closed":
                self._entry_placed_at = time.time()
            return
        if symbol in self.book and self.close_position(
                f"entry filled but no stop could be placed ({err})", symbol=symbol):
            self.notify.send(Event.ERROR,
                             f"{symbol}: the entry filled but no stop could be "
                             f"placed, so it was closed at market.", symbol=symbol)
            return
        self.state.halt(f"{symbol} filled with no stop, and closing it failed "
                        f"({err})")
        self.notify.send(Event.HALT,
                         f"{symbol} is OPEN WITH NO STOP: the {leg} was refused "
                         f"({err}) and closing it failed. Close it on Binance.",
                         symbol=symbol)

    def place(self, signal, notional: float, risk_note: str,
              symbol: str | None = None, atr_pct: float = 0.0) -> None:
        symbol = symbol or self.cfg.symbol
        left = self.cooling_down(symbol)
        if left > 0:
            log.info("%s %s skipped: closed %.0f min ago, cooldown has %.0f "
                     "min left (context.entry.coin_cooldown_minutes)", symbol,
                     signal.side, self.cfg.context.entry.coin_cooldown_minutes - left,
                     left)
            return
        if self.cfg.context.entry.block_against_trend:
            trend = self.higher_trend(symbol)
            side = 1 if signal.side == "BUY" else -1
            if trend == -side:
                log.info("%s %s skipped: the %s trend is %s (context.entry."
                         "block_against_trend)", symbol, signal.side,
                         self.cfg.context.trend.interval,
                         "down" if trend < 0 else "up")
                return
        rules = self.rules if symbol == self.cfg.symbol else self.rules_for(symbol)
        sized = rules.size_for_notional(notional, signal.entry)
        if sized is None:
            log.warning("order failed filter checks at $%.2f notional", notional)
            return
        qty, price = sized
        stop_price = rules.round_price(signal.stop)
        tp_price = rules.round_price(signal.take_profit) if signal.take_profit else "0"
        exit_side = "SELL" if signal.side == "BUY" else "BUY"

        # A trailing stop needs a callbackRate in whatever range Binance
        # accepts; a signal with no volatility reading (atr_pct == 0, e.g. the
        # scanner not being involved) or the safe profile (trailing_atr_mult
        # == 0) falls straight back to the fixed stop below.
        #
        # The callback can never sit CLOSER to entry than the stop the strategy
        # asked for. This order replaces the fixed stop rather than joining it,
        # and Binance trails from the best price since the order lands -- which
        # on a position that never goes into profit is the entry itself. So a
        # callbackRate under the stop distance is not a tighter trail, it is a
        # narrower stop: both JUPUSDT trades on 2026-09-08 were cut at 0.68%
        # and 0.93% adverse against a planned 1.72% stop, well inside the noise
        # the ATR-derived stop was sized to sit outside of.
        callback_pct = 0.0
        if self.cfg.risk.trailing_atr_mult > 0 and atr_pct > 0:
            stop_pct = 0.0
            if float(price) > 0:
                stop_pct = abs(float(price) - float(stop_price)) / float(price) * 100
            wanted = max(self.cfg.risk.trailing_atr_mult * atr_pct, stop_pct, 0.1)
            # Round UP, so rounding to Binance's one decimal can only ever
            # widen the stop, never shave it back inside stop_pct.
            callback_pct = math.ceil(wanted * 10) / 10
            if callback_pct > 5.0:
                # Binance caps callbackRate at 5%. A stop wider than that
                # cannot be expressed as a trailing stop at all, so keep the
                # fixed STOP_MARKET instead of silently tightening the exit.
                log.info("%s: %.2f%% stop is wider than the 5%% trailing cap; "
                         "using a fixed stop", symbol, stop_pct)
                callback_pct = 0.0

        log.info("SIGNAL %s %s %s @ %s stop %s tp %s | %s | %s",
                 signal.side, qty, symbol, price, stop_price, tp_price,
                 risk_note, signal.reason)

        if self.cfg.dry_run:
            # Track the position locally anyway. Returning early here meant
            # `active` stayed None, so proximity alerts never fired, the
            # dashboard panel never populated and the close button stayed
            # disabled -- i.e. dry run could not validate the things it exists
            # to validate. Nothing is sent to the exchange. (QA F8)
            self._seq += 1
            tag = f"dry-{self._seq}"
            # The entry RESTS until a tick trades through it, exactly as the
            # backtester was taught in F11. Booking an instant fill at the
            # asked price is the same optimism, in the mode the README tells
            # you to live in for days -- and on a breakout strategy the entries
            # that actually fill are disproportionately the reversals. (QA R4)
            self._dry_pending = self._dry_pending or {}
            self._dry_pending[symbol] = ActivePosition(
                symbol=symbol, side=signal.side, entry=float(price),
                stop=float(stop_price), take_profit=float(tp_price),
                qty=float(qty), entry_order_id=tag, tag=tag,
                trailing_pct=callback_pct)
            self._entry_placed_at = time.time()
            self.risk.record_attempt()
            log.info("dry_run: entry resting at %s; waiting for the market to "
                     "trade through it", price)
            self.notify.send(Event.TRADE_OPEN,
                             f"DRY RUN -- limit entry resting (not filled):\n"
                             f"{signal.side} {qty} {symbol} @ {price}\n"
                             f"SL {stop_price}  TP {tp_price}\n"
                             f"{risk_note}", symbol=symbol)
            return

        crossed = self.protective_levels_crossed(symbol, signal.side,
                                                 float(stop_price), float(tp_price),
                                                 entry=float(price))
        if crossed:
            log.warning("%s signal skipped: %s", symbol, crossed)
            return

        if not self.prepare_symbol(symbol):
            return          # never trade a symbol on the account's defaults

        self._seq += 1
        entry_id = client_order_id("e", self._seq)
        stop_id = client_order_id("s", self._seq)
        tp_id = client_order_id("t", self._seq)

        entry = self.api.order(symbol=symbol, side=signal.side, type="LIMIT",
                               timeInForce="GTC", quantity=qty, price=price,
                               newClientOrderId=entry_id)
        log.info("entry placed %s status=%s", entry_id, entry.get("status"))

        leg = "stop"
        try:
            # Conditional orders live on the algo endpoint since 2025-12-09;
            # the classic one answers -4120. stopPrice is triggerPrice here and
            # newClientOrderId is clientAlgoId.
            #
            # closePosition="true" is NOT usable any more: the algo endpoint
            # gives it a GTE time-in-force, which Binance rejects with -4509
            # unless a position is ALREADY open. The stop is placed while the
            # entry is still a resting limit order, so there never is one yet.
            # quantity + reduceOnly is the equivalent that works from flat, and
            # it cannot over-close -- Binance clamps a reduceOnly order to the
            # position that actually exists when it triggers.
            if callback_pct > 0:
                # activationPrice is left unset on purpose: Binance then
                # trails from the price prevailing when the order lands,
                # which is effectively the entry price, so the worst case is
                # unchanged from the fixed stop it replaces -- it only ever
                # improves from there as the market moves in our favour.
                self.api.algo_order(symbol=symbol, side=exit_side,
                                    type="TRAILING_STOP_MARKET",
                                    callbackRate=f"{callback_pct:.1f}",
                                    quantity=qty, reduceOnly="true",
                                    workingType="MARK_PRICE", clientAlgoId=stop_id)
            else:
                self.api.algo_order(symbol=symbol, side=exit_side, type="STOP_MARKET",
                                    triggerPrice=stop_price, quantity=qty,
                                    reduceOnly="true", workingType="MARK_PRICE",
                                    clientAlgoId=stop_id)
            if signal.take_profit:
                leg = "take-profit"
                self.api.algo_order(symbol=symbol, side=exit_side,
                                    type="TAKE_PROFIT_MARKET", triggerPrice=tp_price,
                                    quantity=qty, reduceOnly="true",
                                    workingType="MARK_PRICE", clientAlgoId=tp_id)
        except BinanceError as e:
            # Name the leg. Both used to be reported as "protective stop", so
            # the AKEUSDT halt of 2026-09-11 -- a take-profit already crossed
            # -- read as a stop failure and sent the diagnosis the wrong way.
            log.critical("PROTECTIVE ORDER FAILED on the %s (%s) -- cancelling entry",
                         leg, e)
            self.recover_failed_protection(signal, symbol, leg, e, entry_id,
                                           float(stop_price), float(tp_price))
            return

        self.book[symbol] = ActivePosition(
            symbol=symbol, side=signal.side, entry=float(price),
            stop=float(stop_price), take_profit=float(tp_price), qty=float(qty),
            entry_order_id=entry_id, stop_order_id=stop_id, tp_order_id=tp_id,
            tag=entry_id, opened_ms=int(time.time() * 1000),
            trailing_pct=callback_pct,
            # The supervisor measures 1R against these for the life of the
            # trade. `stop` and `take_profit` above are the LIVE levels and
            # start moving the moment it takes over.
            initial_stop=float(stop_price),
            initial_target=float(tp_price) if signal.take_profit else 0.0,
            # 1R straight from the sizing decision, so it survives every later
            # move of `stop` without having to be inferred back out of it.
            initial_risk=abs(float(price) - float(stop_price)),
            ref_level=float(getattr(signal, "ref_level", 0.0) or 0.0))
        self.state.entry_order_id = entry_id
        self.state.stop_order_id = stop_id
        self.risk.record_attempt()
        self._entry_placed_at = time.time()

        if self.signals is not None:
            self.signals.entry(symbol, signal.side, float(price),
                               float(stop_price), float(tp_price),
                               mode=self.cfg.mode, dry_run=self.cfg.dry_run,
                               reason=signal.reason)

        prog = self.progress()
        # "resting", not "opened". The entry is a GTC limit and may never fill
        # -- saying it had opened was how a phantom KAVAUSDT position came to
        # be reported, supervised and alerted on for 34 minutes on 2026-09-13.
        # on_entry_filled sends TRADE_OPEN when the exchange confirms a size.
        self.notify.send(
            Event.DAILY_SUMMARY,
            f"entry resting (not filled yet):\n"
            f"{signal.side} {qty} {symbol} @ {price}\n"
            f"SL {stop_price}   TP {tp_price}\n{risk_note}\n"
            f"{signal.reason}\n{prog}", symbol=symbol)
