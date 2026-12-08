"""
Replay the gainer strategy on stored 5-minute candles and write a report.

Change a setting, run it, read the report:

    python3 -m tools.backtest_gainer run
    python3 -m tools.backtest_gainer run --set gainer.filters.max_rsi_1h=85
    python3 -m tools.backtest_gainer run --grid my-grid.yaml
    python3 -m tools.backtest_gainer search          # tools/backtest_space.yaml
    python3 -m tools.backtest_gainer merge out1/results.json out2/results.json --out merged

Each run writes report.md (tables written to be read by a person or an AI),
results.csv (one row per run) and results.json (every number, month by
month) under <data>/reports/.

`search` covers every setting in tools/backtest_space.yaml in two rounds:
round 1 changes one setting at a time over each listed value; round 2 runs
every combination of the round-1 values that beat live in both years.

Every run starts from config.yaml (or --config), the file the bot itself
reads, and the settings are built into the bot's own GainerConfig and
RiskConfig, so a bad key fails here exactly as it would at boot. The live
settings are always replayed as well, as the baseline every run is compared
with.

A grid file names the settings to vary; every combination is run:

    vary:
      gainer.filters.max_rsi_1h: [0, 80, 85]
      gainer.exit.ladder_step_pct: [5, 10]
    set:                        # optional: applied to every run
      gainer.exit.target_pct: 95
    runs:                       # optional: named sets, each crossed with vary
      - name: listed 3d + BTC guard
        set: {gainer.filters.min_listing_age_days: 3,
              gainer.filters.btc_min_change_24h_pct: -2}
    deposits: {start: 50, monthly: 50}

For `run`, --shard K/N runs every Nth combination, so N machines with the same data
can split one grid; `merge` joins their results.json files into one report.

What is replayed, per 5-minute step over every coin in the data (delisted
coins included, so there is no survivorship bias): the gainers board
(board.*), the leader checks and confirmation (leader_check_minutes,
confirm_minutes), the new-leader filters (filters.*), the entry guards
(rebuy cooldown, buy_only_if_rising) with the bot's retry while the coin
stays #1, sizing (entry.*, sizing.*), limits (limits.*), the engine's
leverage ceiling, equity floor and daily caps (risk.*), exits (stop, ATR
stop, take-profit, partial take-profit, ladder lock/trail, unarmed time
limit, on_new_leader close_if_losing), and the Funding sweep and principal
recovery (sweep.*) with deposits of $start + $monthly every 30 days.
Settings the replay cannot reproduce are listed in the report.

Nothing here talks to Binance or touches the running bot.
"""

from __future__ import annotations

import argparse
import bisect
import copy
import datetime as dt
import hashlib
import itertools
import json
import math
import os
import pickle
import sys
import time
from dataclasses import asdict
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bot.config import RiskConfig                                    # noqa: E402
from bot.squeeze import SqueezeConfig                                # noqa: E402
from bot.gainer import (EXCLUDE_BASES, GainerConfig, atr_pct,       # noqa: E402
                        ladder_stop, rsi)

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DATA = Path(os.environ.get("BACKTEST_DATA", Path.home() / "backtest-data"))
VERSION = 2                     # bump when a change alters replay results
FEATS_VERSION = 4               # bump when the measurements at a leader change

#: Ideas the bot does not have yet, tried in the replay only (set as test.*).
#:   when_full: what a new leader does when every slot is taken.
#:     refuse          the bot's behaviour: it is not bought
#:     replace_oldest  sell the position held longest, buy the new leader
#:     replace_worst   sell the position doing worst right now, buy it
#:     replace_losing  as replace_worst, but only if that position is losing
#:     replace_stale   as replace_worst, but only a GAINER position that never
#:                     armed its ladder (price under exit.ladder_first_pct)
#:   replace_min_hold_hours: a position younger than this is never sold for room.
#:   Pump-and-dump checks on a new leader (skip it when the check fails; 0 = off):
#:   max_volume_surge_x       24h volume over its normal day (avg of the 7 days before)
#:   min_volume_surge_x       ... the opposite: a real move needs real volume
#:   min_prior_volume_usdt    normal daily volume before today (thin coins are pumped)
#:   max_rise_share_1h / 4h   share of the 24h rise made in the last 1h / 4h (vertical)
#:   max_upper_wick           last hour's upper wick, 0-1 of its range (sellers)
#:   min_volume_trend         last hour's volume over the 6 hours before (exhaustion)
#:   max_below_high_pct       already this far under its 24h high (dump started)
#:   max_funding_pct          funding per 8h, % (crowded longs)
#:   max_prior_pump_pct       biggest 24h rise in the 30 days before (repeat pumps)
TEST_DEFAULTS = {"when_full": "refuse", "replace_min_hold_hours": 0.0,
                 "max_volume_surge_x": 0.0, "min_volume_surge_x": 0.0,
                 "min_prior_volume_usdt": 0.0, "max_rise_share_1h": 0.0,
                 "max_rise_share_4h": 0.0, "max_upper_wick": 0.0,
                 "min_volume_trend": 0.0, "max_below_high_pct": 0.0,
                 "max_funding_pct": 0.0, "max_prior_pump_pct": 0.0,
                 # rush orders (data.binance.vision: trades and taker-buy volume)
                 "min_buy_share_1h": 0.0, "max_buy_share_1h": 0.0,
                 "min_trades_surge_x": 0.0, "max_trades_surge_x": 0.0,
                 "min_trade_size_x": 0.0, "max_trade_size_x": 0.0,
                 # a classifier's score per leader (tools/backtest_ml.py)
                 "ml_scores": "", "min_ml_score": 0.0,
                 # early detection: which coin is "the leader" (replay only)
                 #   leader    the bot: the 24h #1 (or board.rank_by climb)
                 #   accum     volume before price: last hour's volume at least
                 #             accum_surge_x times its normal hour (6 days before
                 #             today), while that hour's price change is within
                 #             accum_min_pct..accum_max_pct; biggest surge leads
                 #   rankjump  outside the top rank_from rank_window_min ago, now
                 #             inside the top rank_into; biggest 24h change leads
                 "signal": "leader", "accum_surge_x": 5.0, "accum_min_pct": 3.0,
                 "accum_max_pct": 10.0, "rank_from": 30, "rank_into": 5,
                 "rank_window_min": 60,
                 #   topn      every coin that ENTERS the top top_n gainers is a
                 #             new leader (hold many at once: set max_positions)
                 "top_n": 20,
                 # spot-led vs futures-led (data.binance.vision spot candles)
                 #   require_spot           1: skip coins with no Binance spot market
                 #   min/max_spot_share_*   spot volume / (spot + futures volume)
                 #   min_spot_buy_share_1h  spot taker-buy / spot volume, last hour
                 #   min/max_spot_lead      spot buy share minus futures buy share
                 #   min_spot_surge_x       spot 24h volume over its normal day
                 "require_spot": 0, "min_spot_share_1h": 0.0, "max_spot_share_1h": 0.0,
                 "min_spot_share_24h": 0.0, "min_spot_buy_share_1h": 0.0,
                 "min_spot_lead": 0.0, "max_spot_lead": 0.0, "min_spot_surge_x": 0.0,
                 #   futures_only           1: skip coins that DO have a spot market
                 #   max_spot_share_24h     spot volume share over 24h at most this
                 "futures_only": 0, "max_spot_share_24h": 0.0,
                 #   events    buy each (t, symbol) in events_file, events_delay_min
                 #             after t, at the next check (news: listings ...)
                 "events_file": "", "events_delay_min": 5,
                 #   sector    when a coin becomes the 24h #1, buy a peer from its
                 #             sectors (sectors_file: symbol -> [sectors]) whose
                 #             24h change is within sector_min_pct..sector_max_pct;
                 #             sector_pick climb1h (fastest last hour) | strongest
                 "sectors_file": "", "sector_min_pct": 0.0, "sector_max_pct": 15.0,
                 "sector_pick": "climb1h", "sector_skip": "",
                 # dynamic exits sized by the coin's 12h ATR % (0 = off)
                 #   atr_tp_mult       take-profit at mult x ATR % (5..300%)
                 #   atr_ladder_mult   ladder first step and step at mult x ATR % (3..50%)
                 "atr_tp_mult": 0.0, "atr_ladder_mult": 0.0,
                 # with_squeeze      1: also run squeeze mode (config squeeze.*) on the
                 #                   same account, as the bot would with both enabled
                 # include_funding   1: book funding payments on every position
                 "with_squeeze": 0, "include_funding": 0,
                 # with_losers       1: a second front SHORTING each new 24h #1 loser,
                 #                   with the gainer's exits mirrored (stop above,
                 #                   ladder moving down, take-profit losers_target_pct
                 #                   below), on the same account
                 # losers_mode       always | gainers_losing (only while the last
                 #                   losers_switch_n gainer trades lost money together)
                 #                   | btc_down (only while BTC 24h < losers_btc_below %)
                 "with_losers": 0, "losers_max_positions": 1, "losers_target_pct": 50.0,
                 "losers_mode": "always", "losers_switch_n": 5, "losers_btc_below": -2.0,
                 "losers_min_price": 0.001,
                 # dd_counts_banked  1: limits.drawdown_pause_pct measures the balance
                 #                   PLUS everything moved to Funding, so banking
                 #                   profit (or the principal) is not a "drawdown"
                 "dd_counts_banked": 0,
                 # max_notional_usdt  cap every trade (gainer, squeeze, shorts) at this
                 #                    many USDT, so a compounding account does not
                 #                    place orders the thin coins could not fill. 0 = off
                 "max_notional_usdt": 0.0,
                 # realism, calibrated on the live trades of 2026-09-25..10-07:
                 #   ladder_peak    high (old) | close: the ladder steps on 5-minute
                 #                  closes, not on one-tick wicks the bot never sees
                 #   stop_slip_pct  extra slippage on stop exits (fast drops fill worse)
                 "ladder_peak": "high", "stop_slip_pct": 0.0,
                 # drawdown sizing: while the balance is more than dd_size_cut_pct
                 # below its high, every new trade is dd_size_factor of its size
                 "dd_size_cut_pct": 0.0, "dd_size_factor": 0.5,
                 # slots that grow with the balance: one more gainer slot per
                 # slots_per_usdt of balance (at least the configured max_positions,
                 # at most slots_max). slots_mode split: the exposure cap stays and is
                 # shared by the slots; add: each trade keeps its size and the cap
                 # grows with the slots
                 "slots_per_usdt": 0.0, "slots_max": 10, "slots_mode": "split",
                 # overflow: a new #1 that arrives while the gainer's slots or cap are
                 # full is still bought, at overflow_pct of the balance (0 = the
                 # minimum order, entry.min_notional_usdt), up to overflow_max at once
                 "overflow": 0, "overflow_pct": 0.0, "overflow_max": 50,
                 # armed_free  1: a gainer position whose price is at least
                 #             exit.ladder_first_pct above entry (its stop is at or
                 #             past entry) no longer takes a slot or counts against
                 #             limits.max_exposure_pct; max_leverage still counts it
                 # dd_rebase_days  after this many days refused by the drawdown pause,
                 #                 the high it measures from resets to the balance now
                 "armed_free": 0, "dd_rebase_days": 0.0,
                 # retry_full_hours  a leader refused because the slots or the cap
                 #                   were full is tried again at the first check
                 #                   after any position closes, while it is still #1
                 #                   and within this many hours (0 = off, the bot)
                 # retry_max_rise_pct  ... but not when it has risen more than this
                 #                   since it was refused (0 = no limit)
                 "retry_full_hours": 0.0, "retry_max_rise_pct": 0.0,
                 # accounting fixes (2026-10-09 audit), all off = the old replay:
                 #   marked_equity   1: equity (sizing, caps, drawdown pause, month
                 #                   ends) includes open positions at their mark,
                 #                   as the live bot's marginBalance does
                 #   hard_cutoff     1: positions still open at a period's end are
                 #                   booked at their mark then, not at their later exit
                 #   funding_scaled  1: each funding payment is on the position's value
                 #                   at that settlement (price / entry), not on entry
                 "marked_equity": 0, "hard_cutoff": 0, "funding_scaled": 0,
                 # event_stops  1 (with signal events): the events file's stop_pct
                 #              column is each trade's stop, instead of exit.stop_pct
                 # risk_pct     with event_stops: a trade is at most risk_pct of
                 #              equity / its stop distance (still capped by the
                 #              usual % per trade and floored at the minimum order)
                 "event_stops": 0, "risk_pct": 0.0,
                 # no_gainer  1: the gainer never buys (squeeze or shorts alone)
                 "no_gainer": 0,
                 # sq_rank  how squeeze orders the eligible coins of a round before
                 #          taking max_new_per_round of them:
                 #   funding  most negative funding first (the bot)
                 #   ret1h    strongest 1h price return before the check first
                 #   absorb   coins with net taker SELLING over that hour (flow
                 #            data) while price held (return >= 0) first, by
                 #            return; the rest in funding order
                 "sq_rank": "funding",
                 # tp_spot_only  1: the gainer's take-profit (exit.target_pct) is
                 #               used only on coins whose Binance spot market
                 #               traded in the 24h before entry; futures-only
                 #               coins get no take-profit (ladder and stops only)
                 "tp_spot_only": 0,
                 # squeeze ladder: lock ladder on squeeze positions (first step,
                 # then step size, in %; 0 = none, the bot). The squeeze's
                 # max_hold_hours still closes every position, armed or not
                 "sq_ladder_first": 0.0, "sq_ladder_step": 0.0,
                 # sq_ladder_on  which squeeze coins get that ladder: all | spot
                 #               (spot market traded in the 24h before entry) |
                 #               futures_only
                 "sq_ladder_on": "all",
                 # giant override: a "giant" squeeze signal = funding per 8h <=
                 # giant_funding_pct AND hourly funding interval AND OI quantity up
                 # >= giant_oi_pct over 24h (snapshot >= 15 min old; metrics_all).
                 # It may open up to giant_extra squeeze positions beyond
                 # squeeze max_positions (normal squeeze size, leverage ceiling
                 # still applies). giant_hourly 1: checked at every hourly
                 # settlement, 0: only at the squeeze's 00/08/16 rounds
                 "giant_extra": 0, "giant_funding_pct": -3.0, "giant_oi_pct": 50.0,
                 "giant_hourly": 0,
                 # skip_days  no new GAINER entries on these weekdays ("6" = Sunday,
                 #            "5,6" = weekend; 0 = Monday), in local time
                 #            UTC + skip_tz_hours (5.5 = Sri Lanka)
                 "skip_days": "", "skip_tz_hours": 0.0,
                 # skip_hourly_neg_funding  1: no gainer entry when the coin's last
                 #     funding settlement before entry was negative AND came 1h
                 #     after the one before (Binance had moved it to hourly funding)
                 "skip_hourly_neg_funding": 0,
                 # pyramiding: add pyramid_frac of the first size when the trade is
                 # up pyramid_at percent (e.g. "20,40"); every part shares the
                 # ladder stop. Returns stay relative to the first size.
                 "pyramid_at": "", "pyramid_frac": 0.5,
                 # re-entry: after the ladder sells in profit, buy again when the
                 # coin breaks that trade's high within reentry_hours (up to
                 # reentry_max times). The slot stays taken while it waits.
                 "reentry_hours": 0.0, "reentry_max": 1}
#: test setting -> (feature, skip when the feature is ABOVE the limit?)
PUMP_CHECKS = [("max_volume_surge_x", "vol_surge", True),
               ("min_volume_surge_x", "vol_surge", False),
               ("min_prior_volume_usdt", "prior_vol", False),
               ("max_rise_share_1h", "share_1h", True),
               ("max_rise_share_4h", "share_4h", True),
               ("max_upper_wick", "upper_wick", True),
               ("min_volume_trend", "vol_trend", False),
               ("max_below_high_pct", "below_high", True),
               ("max_funding_pct", "funding", True),
               ("max_prior_pump_pct", "prior_pump", True),
               ("min_buy_share_1h", "buy_share_1h", False),
               ("max_buy_share_1h", "buy_share_1h", True),
               ("min_trades_surge_x", "trades_surge", False),
               ("max_trades_surge_x", "trades_surge", True),
               ("min_trade_size_x", "trade_size_x", False),
               ("max_trade_size_x", "trade_size_x", True),
               ("require_spot", "has_spot", False),
               ("min_spot_share_1h", "spot_share_1h", False),
               ("max_spot_share_1h", "spot_share_1h", True),
               ("min_spot_share_24h", "spot_share_24h", False),
               ("max_spot_share_24h", "spot_share_24h", True),
               ("min_spot_buy_share_1h", "spot_buy_1h", False),
               ("max_spot_lead", "spot_lead", True),
               ("min_spot_surge_x", "spot_surge", False)]
WHEN_FULL = ("refuse", "replace_oldest", "replace_worst", "replace_losing", "replace_stale")

B = 300_000                     # one 5-minute bar, ms
DAY_BARS = 288
H = 3_600_000
D = 86_400_000
MONTH = 30 * D
MIN_ORDER_USDT = 5.0            # Binance's minimum notional

#: Settings the replay does not reproduce. A run that changes one of these
#: is flagged in the report.
NOT_REPLAYED = {
    "gainer.enabled": "the replay always trades the gainer",
    "gainer.dry_run": "no effect on a replay",
    "gainer.board.poll_seconds": "the data is 5-minute candles; every check is on a 5-minute close",
    "gainer.board.top_n": "display only",
    "gainer.entry.trade_on_start": "the first leader in the data is a baseline",
    "gainer.entry.reentry_on_new_high": "re-entry above the 24h high is not replayed",
    "gainer.exit.target_usd": "replayed only through target_pct; a dollar target is not",
    "gainer.sweep.deposits_since": "deposits come from the replay's deposit schedule",
    "gainer.sweep.deposits_override_usdt": "deposits come from the replay's deposit schedule",
}
IGNORED_PREFIXES = ("gainer.alerts.", "gainer.forecast.history_minutes",
                    "gainer.forecast.predict_minutes", "gainer.forecast.trend_eps")


# ================================================================ settings
def parse_value(text: str):
    """--set values are YAML: 85, 0.5, null, true, lock, [1, 2]."""
    return yaml.safe_load(text)


def set_path(raw: dict, key: str, value) -> None:
    node = raw
    parts = key.split(".")
    for p in parts[:-1]:
        if not isinstance(node.get(p), dict):
            node[p] = {}
        node = node[p]
    node[parts[-1]] = value


def flatten(obj, prefix: str = "") -> dict:
    out = {}
    for k, v in obj.items():
        key = f"{prefix}{k}"
        if isinstance(v, dict):
            out.update(flatten(v, key + "."))
        else:
            out[key] = v
    return out


class Settings:
    """One run's settings, built by the bot's own config classes."""

    def __init__(self, base_raw: dict, overrides: dict):
        raw = copy.deepcopy(base_raw)
        self.test = dict(TEST_DEFAULTS)
        for k, v in overrides.items():
            if k.startswith("test."):
                name = k[5:]
                if name not in TEST_DEFAULTS:
                    raise SystemExit(f"unknown test setting {k}; known: "
                                     + ", ".join("test." + n for n in TEST_DEFAULTS))
                self.test[name] = v
                continue
            if not k.startswith(("gainer.", "risk.", "squeeze.")):
                raise SystemExit(f"--set {k}: only gainer.*, risk.*, squeeze.* and test.* "
                                 f"settings are replayed")
            set_path(raw, k, v)
        if self.test["signal"] not in ("leader", "accum", "rankjump", "topn", "events", "sector"):
            raise SystemExit("test.signal must be leader, accum, rankjump, topn, events or sector")
        if self.test["when_full"] not in WHEN_FULL:
            raise SystemExit(f"test.when_full must be one of {', '.join(WHEN_FULL)}")
        try:
            self.g = GainerConfig(**copy.deepcopy(raw.get("gainer") or {}))
            self.risk = RiskConfig(**copy.deepcopy(raw.get("risk") or {}))
            self.sq = SqueezeConfig(**copy.deepcopy(raw.get("squeeze") or {}))
        except (TypeError, ValueError) as e:
            raise SystemExit(f"bad setting: {e}") from None
        self.overrides = dict(overrides)
        self.flat = {**flatten(asdict(self.g), "gainer."),
                     **flatten(asdict(self.risk), "risk."),
                     **{f"test.{k}": v for k, v in self.test.items()},
                     **(flatten(asdict(self.sq), "squeeze.") if self.test["with_squeeze"]
                        or any(k.startswith("squeeze.") for k in overrides) else {})}
        for k in overrides:
            if k not in self.flat:
                raise SystemExit(f"unknown setting {k}")

    # keys for the caches: only what each stage depends on
    def squeeze_exit_key(self, cost: float) -> tuple:
        """Squeeze exits in the gainer outcome format: stop, no target, a ladder
        that never arms, so its time limit is exit.max_hold_hours."""
        x = self.sq.exit
        first, step = float(self.test["sq_ladder_first"] or 0), float(self.test["sq_ladder_step"] or 0)
        if first > 0 and step > 0:
            on = str(self.test["sq_ladder_on"])
            pre = ("sqspot", on) if on != "all" else ()
            return pre + ("hardtime", round(cost, 8), float(x.stop_pct), 0.0, True, first, step, "lock",
                    float(x.max_hold_hours), "fixed", 3.0, 10.0, 40.0, 0.0, 0.5, "keep") + self.realism()
        return (round(cost, 8), float(x.stop_pct), 0.0, True, 1e9, 1e9, "lock",
                float(x.max_hold_hours), "fixed", 3.0, 10.0, 40.0, 0.0, 0.5, "keep") + self.realism()

    def losers_exit_key(self, cost: float) -> tuple:
        """The gainer's exits, mirrored for a short."""
        x = self.g.exit
        return (round(cost, 8), float(x.stop_pct), float(self.test["losers_target_pct"]),
                x.ladder_enabled, float(x.ladder_first_pct), float(x.ladder_step_pct),
                "lock", float(x.unarmed_max_hours), "fixed", 3.0, 10.0, 40.0, 0.0, 0.5,
                "keep") + self.realism() + ("short",)

    def board_key(self) -> tuple:
        b = self.g.board
        tst = self.test
        if tst["signal"] == "accum":
            return ("accum", float(b.min_quote_volume), float(tst["accum_surge_x"]),
                    float(tst["accum_min_pct"]), float(tst["accum_max_pct"]))
        if tst["signal"] == "sector":
            return ("sector", float(b.min_quote_volume), str(tst["sectors_file"]),
                    float(tst["sector_min_pct"]), float(tst["sector_max_pct"]),
                    str(tst["sector_pick"]), str(tst["sector_skip"]))
        if tst["signal"] == "events":
            return ("events", str(tst["events_file"]), float(tst["events_delay_min"]))
        if tst["signal"] == "topn":
            return ("topn", float(b.min_quote_volume), int(tst["top_n"]))
        if tst["signal"] == "rankjump":
            return ("rankjump", float(b.min_quote_volume), int(tst["rank_from"]),
                    int(tst["rank_into"]), max(1, bars_for(tst["rank_window_min"])))
        if b.rank_by == "climb":
            return ("climb", float(b.min_quote_volume), bars_for(b.climb_minutes),
                    float(b.climb_volume_surge_x))
        return ("change_24h", float(b.min_quote_volume))

    def check_ms(self) -> int:
        return max(1, bars_for(self.g.board.leader_check_minutes)) * B

    def stream_key(self) -> tuple:
        return self.board_key() + (self.check_ms(), float(self.g.entry.confirm_minutes))

    def exit_key(self, cost: float) -> tuple:
        ex = self.g.exit
        k = (round(cost, 8), float(ex.stop_pct), float(ex.target_pct), ex.ladder_enabled,
             float(ex.ladder_first_pct), float(ex.ladder_step_pct), ex.ladder_mode,
             float(ex.unarmed_max_hours), ex.stop_mode, float(ex.atr_stop_mult),
             float(ex.atr_stop_min_pct), float(ex.atr_stop_max_pct),
             float(ex.partial_take_pct), float(ex.partial_fraction), ex.on_new_leader)
        if ex.on_new_leader == "close_if_losing":
            k += (float(ex.min_hold_minutes), float(ex.fee_pct)) + self.stream_key()
        tp_m, lad_m = float(self.test["atr_tp_mult"]), float(self.test["atr_ladder_mult"])
        pyr = tuple(float(x) for x in str(self.test["pyramid_at"] or "").split(",") if x.strip())
        if pyr or float(self.test["reentry_hours"] or 0):
            k += ("pyr", pyr, float(self.test["pyramid_frac"]),
                  float(self.test["reentry_hours"] or 0), int(self.test["reentry_max"]))
        if tp_m or lad_m:
            k += ("atr_dyn", tp_m, lad_m)
        if self.test["event_stops"]:
            k = ("evstop", str(self.test["events_file"])) + k
        if self.test["tp_spot_only"]:
            k = ("tpspot",) + k
        return k + self.realism()

    def realism(self) -> tuple:
        peak, slip = str(self.test["ladder_peak"]), float(self.test["stop_slip_pct"] or 0)
        return ("real", peak, slip) if (peak != "high" or slip) else ()


def bars_for(minutes: float) -> int:
    return max(0, int(math.ceil(float(minutes) / 5.0 - 1e-9)))


def notes_for(s: Settings) -> list[str]:
    """What this run changes that the replay cannot reproduce."""
    notes = []
    for k in s.overrides:
        if k in NOT_REPLAYED:
            notes.append(f"{k}: {NOT_REPLAYED[k]}")
        elif k.startswith(IGNORED_PREFIXES):
            notes.append(f"{k}: alerts and forecast display are not replayed")
    g = s.g
    if g.exit.target_pct <= 0 and g.exit.target_usd > 0:
        notes.append("exit.target_usd is set with target_pct 0: the replay uses NO take-profit")
    if g.entry.reentry_on_new_high:
        notes.append("entry.reentry_on_new_high is on: re-entries are not replayed")
    m = g.board.leader_check_minutes
    if m % 5:
        notes.append(f"board.leader_check_minutes {m:g} is replayed as "
                     f"{max(1, bars_for(m)) * 5} (5-minute data)")
    if g.entry.confirm_minutes % 5:
        notes.append(f"entry.confirm_minutes {g.entry.confirm_minutes:g} is replayed at "
                     f"5-minute resolution")
    return notes


# ==================================================================== data
class Market:
    """The candle files, and the boards and leader streams built from them."""

    def __init__(self, data_dir: Path, log):
        self.dir = data_dir / "5m"
        self.cache = data_dir / "cache"
        self.cache.mkdir(parents=True, exist_ok=True)
        self.log = log
        files = sorted(p for p in self.dir.glob("*.pkl"))
        if not files:
            raise SystemExit(f"no candle files in {self.dir}")
        self.symbols = [p.stem for p in files
                        if p.stem.endswith("USDT") and p.stem[:-4] not in EXCLUDE_BASES]
        fp = hashlib.sha1(json.dumps([(p.name, p.stat().st_size) for p in files]).encode())
        self.fingerprint = fp.hexdigest()[:12]
        self._boards: dict = {}
        self._streams: dict = {}
        self._btc = None
        self.index = self._index()

    def load(self, sym: str):
        with open(self.dir / f"{sym}.pkl", "rb") as f:
            return pickle.load(f)

    def _cache_path(self, kind: str, key) -> Path:
        h = hashlib.sha1(repr((VERSION, self.fingerprint, key)).encode()).hexdigest()[:16]
        return self.cache / f"{kind}-{h}.pkl"

    def _index(self) -> dict:
        """First and last bar of every coin, and the replay's time span."""
        path = self._cache_path("index", "index")
        if path.exists():
            with open(path, "rb") as f:
                return pickle.load(f)
        self.log(f"indexing {len(self.symbols)} coins (once) ...")
        first, last = {}, {}
        for sym in self.symbols:
            T = self.load(sym)[0]
            if len(T):
                first[sym], last[sym] = T[0], T[-1]
        start = min(first.values())
        idx = dict(first=first, last=last, data_start=start,
                   t_lo=(start // B) * B + DAY_BARS * B + B,
                   t_hi=max(last.values()) + B)
        with open(path, "wb") as f:
            pickle.dump(idx, f)
        return idx

    @property
    def t_lo(self) -> int:
        return self.index["t_lo"]

    @property
    def t_hi(self) -> int:
        return self.index["t_hi"]

    def flow(self, sym):
        """(times, trades, taker-buy quote volume) per 5-minute bar, or None."""
        p = self.dir.parent / "flow" / f"{sym}.pkl"
        if not p.exists():
            return None
        with open(p, "rb") as f:
            return pickle.load(f)

    def spot(self, sym):
        """(spot symbol, times, quote volume, taker-buy quote) or None (no spot market)."""
        p = self.dir.parent / "spot5m" / f"{sym}.pkl"
        if not p.exists():
            return "missing"
        with open(p, "rb") as f:
            return pickle.load(f)

    def loser_events(self, min_qv, period, confirm) -> list:
        """New 24h #1 LOSERS at the bot's check times."""
        return self._leader_events(self.board(("change_24h_down", float(min_qv)))[0],
                                   period, confirm)

    def funding_paid(self, sym, t0, t1) -> float:
        """What a long received in funding between t0 and t1, as a fraction of
        notional (negative when it paid)."""
        fu = self.funding(sym)
        if not fu:
            return 0.0
        T, R = fu
        a, b = bisect.bisect_right(T, t0), bisect.bisect_right(T, t1)
        total = 0.0
        for k in range(a, b):
            gap = (T[k] - T[k - 1]) / H if k else 8.0
            gap = min(8.0, max(1.0, round(gap))) if gap > 0 else 8.0
            total -= R[k] / 100 * gap / 8.0          # R is % per 8h; one payment covers gap
        return total

    def squeeze_events(self, sq, rank: str = "funding") -> list:
        """Squeeze mode's buys: after each 00/08/16 UTC settlement, the most
        negative per-8h rates at or below funding_at_most_pct with enough 24h
        volume, at most max_new_per_round. [(t, symbol, end)]"""
        key = ("squeeze", float(sq.entry.funding_at_most_pct), int(sq.entry.max_new_per_round),
               float(sq.board.min_quote_volume), float(sq.board.check_minutes_after_funding))
        if rank != "funding":
            key += ("rank", rank)
        path = self._cache_path("stream", key)
        if path.exists():
            with open(path, "rb") as f:
                return pickle.load(f)
        self.log("finding squeeze candidates at every funding settlement (once) ...")
        rounds: dict = {}
        p8 = 8 * H
        for sym in self.symbols:
            fu = self.funding(sym)
            if not fu:
                continue
            for t, r in zip(*fu):
                st = round(t / p8) * p8
                if abs(t - st) < 5 * 60_000 and self.t_lo <= st < self.t_hi \
                        and r <= sq.entry.funding_at_most_pct:
                    rounds.setdefault(st, []).append((r, sym))
        out = []
        need: dict = {}
        for st, rows in rounds.items():
            for r, sym in rows:
                need.setdefault(sym, []).append(st)
        vol: dict = {}
        hour: dict = {}                    # (sym, st) -> (1h return, 1h taker imbalance)
        span = DAY_BARS * B
        wait = int(sq.board.check_minutes_after_funding * 60_000)
        for sym, sts in need.items():
            if sym not in self.index["first"]:
                continue
            T, _O, _H, _L, C, Q = self.load(sym)
            fl = self.flow(sym) if rank == "absorb" else None
            for st in sts:
                i = bisect.bisect_left(T, st) - 1
                if i >= DAY_BARS and T[i] + B == st and T[i] - T[i - DAY_BARS] == span:
                    vol[(sym, st)] = sum(Q[i - DAY_BARS + 1:i + 1])
                if rank == "funding":
                    continue
                t = ((st + wait + B - 1) // B) * B             # the check: bars closed by t
                k = bisect.bisect_left(T, t) - 1
                if k < 12 or T[k] + B != t or T[k] - T[k - 12] != 12 * B or C[k - 12] <= 0:
                    continue
                ret = C[k] / C[k - 12] - 1
                imb = None
                if fl:
                    FT, _N, TB = fl
                    a, b = bisect.bisect_left(FT, T[k - 11]), bisect.bisect_right(FT, T[k])
                    q = sum(Q[k - 11:k + 1])
                    if b - a == 12 and q > 0:
                        imb = (2 * sum(TB[a:b]) - q) / q
                hour[(sym, st)] = (ret, imb)

        def order(st, rows):
            by_fund = sorted(rows)
            if rank == "ret1h":
                return sorted(by_fund, key=lambda x: -hour[(x[1], st)][0]
                              if (x[1], st) in hour else float("inf"))
            if rank == "absorb":
                def held_up(x):
                    h = hour.get((x[1], st))
                    return h is not None and h[1] is not None and h[1] < 0 and h[0] >= 0
                first = sorted((x for x in by_fund if held_up(x)),
                               key=lambda x: -hour[(x[1], st)][0])
                return first + [x for x in by_fund if not held_up(x)]
            return by_fund

        for st, rows in sorted(rounds.items()):
            ok = order(st, [(r, sym) for r, sym in rows
                            if vol.get((sym, st), 0.0) >= sq.board.min_quote_volume])
            t = ((st + wait + B - 1) // B) * B                 # the next 5-minute close
            for r, sym in ok[:max(0, sq.entry.max_new_per_round)]:
                out.append((t, sym, t + B))
        with open(path, "wb") as f:
            pickle.dump(out, f)
        return out

    def giant_events(self, sq, fund_max, oi_min, hourly) -> list:
        """Giant squeeze signals [(t, symbol)]: funding per 8h <= fund_max at an
        hourly settlement, OI quantity up >= oi_min % over 24h, 24h volume >=
        the squeeze minimum; t = the squeeze's check after that settlement."""
        key = ("giant", float(fund_max), float(oi_min), int(hourly),
               float(sq.board.min_quote_volume), float(sq.board.check_minutes_after_funding))
        path = self._cache_path("stream", key)
        if path.exists():
            with open(path, "rb") as f:
                return pickle.load(f)
        self.log("finding giant squeeze signals (once) ...")
        p8, wait, out = 8 * H, int(sq.board.check_minutes_after_funding * 60_000), []
        for sym in self.symbols:
            fu = self.funding(sym)
            if not fu or sym not in self.index["first"]:
                continue
            FT, FR = fu
            cand = [k for k in range(1, len(FT)) if FR[k] <= fund_max
                    and round((FT[k] - FT[k - 1]) / H) == 1 and self.t_lo <= FT[k] < self.t_hi
                    and (hourly or abs(FT[k] - round(FT[k] / p8) * p8) < 5 * 60_000)]
            if not cand:
                continue
            mp = self.dir.parent / "metrics_all" / f"{sym}.pkl"
            if not mp.exists():
                continue
            rows = pickle.load(open(mp, "rb"))["rows"]
            OT = sorted(k for k, v in rows.items() if v and v[0])
            T, _O, _H, _L, _C, Q = self.load(sym)

            def oi(ts):
                i = bisect.bisect_right(OT, ts) - 1
                return rows[OT[i]][0] if i >= 0 and ts - OT[i] <= 2 * H else None
            for k in cand:
                st = FT[k]
                t = ((st + wait + B - 1) // B) * B
                a, b = oi(t - 15 * 60_000), oi(t - 15 * 60_000 - 24 * H)
                if not a or not b or (a / b - 1) * 100 < oi_min:
                    continue
                i = bisect.bisect_left(T, t) - 1
                if i < DAY_BARS or sum(Q[i - DAY_BARS + 1:i + 1]) < sq.board.min_quote_volume:
                    continue
                out.append((t, sym))
        out.sort()
        with open(path, "wb") as f:
            pickle.dump(out, f)
        return out

    def funding(self, sym):
        """(times, % per 8h) of the coin's funding settlements, or None."""
        if not hasattr(self, "_funding"):
            p = self.dir.parent / "funding.pkl"
            self._funding = pickle.load(open(p, "rb")) if p.exists() else {}
        return self._funding.get(sym)

    def btc(self):
        if self._btc is None:
            self._btc = self.load("BTCUSDT")
        return self._btc

    # ------------------------------------------------------------ the board
    def board(self, key: tuple):
        """
        The #1 coin at every 5-minute close: (symbol index, bar index) arrays
        over steps t_lo, t_lo + 5 min, ... A step with no eligible coin is -1.
        """
        if key in self._boards:
            return self._boards[key]
        path = self._cache_path("board", key)
        if path.exists():
            with open(path, "rb") as f:
                self._boards[key] = pickle.load(f)
            return self._boards[key]
        if key[0] == "accum":
            out = self._board_accum(key)
        elif key[0] == "rankjump":
            out = self._board_rankjump(key)
        else:
            out = self._board_change(key)
        with open(path, "wb") as f:
            pickle.dump(out, f)
        self._boards[key] = out
        return out

    def _steps(self):
        import array
        n = (self.t_hi - self.t_lo) // B + 1
        return (n, array.array("d", [-1e18]) * n, array.array("i", [-1]) * n,
                array.array("i", [0]) * n)

    def _board_accum(self, key):
        """Volume before price: see TEST_DEFAULTS 'accum'."""
        _, min_qv, surge, lo, hi = key
        n, best, bsym, bidx = self._steps()
        t_lo = self.t_lo
        week = 7 * DAY_BARS
        self.log(f"building the board {key} (once; a few minutes) ...")
        started = time.time()
        for si, sym in enumerate(self.symbols):
            T, _O, _H, _L, C, Q = self.load(sym)
            acc = acc1 = acc7 = 0.0
            for i in range(len(T)):
                q = Q[i]
                acc += q
                acc1 += q
                acc7 += q
                if i >= DAY_BARS:
                    acc -= Q[i - DAY_BARS]
                if i >= 12:
                    acc1 -= Q[i - 12]
                if i >= week:
                    acc7 -= Q[i - week]
                if i < week or acc < min_qv or T[i] - T[i - week] != week * B:
                    continue
                normal = (acc7 - acc) / (6 * 24)          # an hour, in the 6 days before today
                if normal <= 0:
                    continue
                ratio = acc1 / normal
                if ratio < surge:
                    continue
                p1 = (C[i] / C[i - 12] - 1) * 100
                if p1 < lo or p1 > hi:
                    continue
                k = (T[i] + B - t_lo) // B
                if 0 <= k < n and ratio > best[k]:
                    best[k], bsym[k], bidx[k] = ratio, si, i
            if si % 100 == 0:
                self.log(f"  board {si}/{len(self.symbols)} coins, {time.time() - started:.0f}s")
        return (bsym, bidx)

    def _rank_thresholds(self, min_qv):
        """Per step, the 24h change at ranks 1..50 among eligible coins."""
        key = ("rank_thresholds", min_qv)
        path = self._cache_path("ranks", key)
        if path.exists():
            with open(path, "rb") as f:
                return pickle.load(f)
        import array, heapq
        n = (self.t_hi - self.t_lo) // B + 1
        heaps = [[] for _ in range(n)]
        t_lo, span = self.t_lo, DAY_BARS * B
        self.log("ranking every coin at every 5 minutes (once; several minutes) ...")
        started = time.time()
        for si, sym in enumerate(self.symbols):
            T, _O, _H, _L, C, Q = self.load(sym)
            acc = 0.0
            for i in range(len(T)):
                acc += Q[i]
                if i >= DAY_BARS:
                    acc -= Q[i - DAY_BARS]
                if i < DAY_BARS or acc < min_qv or T[i] - T[i - DAY_BARS] != span:
                    continue
                k = (T[i] + B - t_lo) // B
                if not 0 <= k < n:
                    continue
                ch = C[i] / C[i - DAY_BARS]
                h = heaps[k]
                if len(h) < 50:
                    heapq.heappush(h, ch)
                elif ch > h[0]:
                    heapq.heapreplace(h, ch)
            if si % 100 == 0:
                self.log(f"  ranks {si}/{len(self.symbols)} coins, {time.time() - started:.0f}s")
        ranks = (3, 5, 10, 20, 30, 50)
        thr = {r: array.array("d", [0.0]) * n for r in ranks}   # 0: everyone is inside
        for k, h in enumerate(heaps):
            h.sort(reverse=True)
            for r in ranks:
                if len(h) >= r:
                    thr[r][k] = h[r - 1]
            heaps[k] = None
        with open(path, "wb") as f:
            pickle.dump(thr, f)
        return thr

    def _board_rankjump(self, key):
        """Rank jump: see TEST_DEFAULTS 'rankjump'."""
        _, min_qv, r_from, r_into, w = key
        thr = self._rank_thresholds(min_qv)
        if r_from not in thr or r_into not in thr:
            raise SystemExit("test.rank_from / rank_into must be one of 3, 5, 10, 20, 30, 50")
        top_now, top_then = thr[r_into], thr[r_from]
        n, best, bsym, bidx = self._steps()
        t_lo, span = self.t_lo, DAY_BARS * B
        self.log(f"building the board {key} (once; a few minutes) ...")
        started = time.time()
        for si, sym in enumerate(self.symbols):
            T, _O, _H, _L, C, Q = self.load(sym)
            acc = 0.0
            for i in range(len(T)):
                acc += Q[i]
                if i >= DAY_BARS:
                    acc -= Q[i - DAY_BARS]
                if i < DAY_BARS + w or acc < min_qv or T[i] - T[i - DAY_BARS - w] != (DAY_BARS + w) * B:
                    continue
                k = (T[i] + B - t_lo) // B
                if not w <= k < n:
                    continue
                ch = C[i] / C[i - DAY_BARS]
                if ch < top_now[k]:
                    continue                    # not inside the top r_into now
                then = C[i - w] / C[i - w - DAY_BARS]
                if then >= top_then[k - w]:
                    continue                    # was already inside the top r_from
                if ch > best[k]:
                    best[k], bsym[k], bidx[k] = ch, si, i
            if si % 100 == 0:
                self.log(f"  board {si}/{len(self.symbols)} coins, {time.time() - started:.0f}s")
        return (bsym, bidx)

    def _stream_topn(self, key, period):
        """Every coin entering the top N at a check: [(t, symbol, end)], end =
        the first later check it is outside the top N again."""
        path = self._cache_path("stream", key + (period,))
        if path.exists():
            with open(path, "rb") as f:
                return pickle.load(f)
        _, min_qv, top_n = key
        thr = self._rank_thresholds(min_qv)
        if top_n not in thr:
            raise SystemExit("test.top_n must be one of 3, 5, 10, 20, 30, 50")
        bar = thr[top_n]
        t_lo, span = self.t_lo, DAY_BARS * B
        n = len(bar)
        self.log(f"finding every entry into the top {top_n} (once; a few minutes) ...")
        started = time.time()
        events = []
        for si, sym in enumerate(self.symbols):
            T, _O, _H, _L, C, Q = self.load(sym)
            acc = 0.0
            inside = False
            for i in range(len(T)):
                acc += Q[i]
                if i >= DAY_BARS:
                    acc -= Q[i - DAY_BARS]
                t = T[i] + B
                if t % period:
                    continue                            # not a check time
                k = (t - t_lo) // B
                now = (i >= DAY_BARS and acc >= min_qv and T[i] - T[i - DAY_BARS] == span
                       and 0 <= k < n and C[i] / C[i - DAY_BARS] >= bar[k])
                if now and not inside:
                    events.append([t, sym, None])
                elif inside and not now:
                    events[-1][2] = t
                inside = now
            if inside:
                events[-1][2] = self.t_hi
            if si % 100 == 0:
                self.log(f"  top {top_n}: {si}/{len(self.symbols)} coins, "
                         f"{time.time() - started:.0f}s")
        out = sorted((tuple(e) for e in events if t_lo <= e[0]), key=lambda e: (e[0], e[1]))
        with open(path, "wb") as f:
            pickle.dump(out, f)
        return out

    def _board_change(self, key):
        import array
        t_lo, t_hi = self.t_lo, self.t_hi
        n = (t_hi - t_lo) // B + 1
        best = array.array("d", [-1e18]) * n
        bsym = array.array("i", [-1]) * n
        bidx = array.array("i", [0]) * n
        climb = key[0] == "climb"
        down = key[0] == "change_24h_down"
        min_qv = key[1]
        w = key[2] if climb else DAY_BARS
        surge = key[3] if climb else 0.0
        self.log(f"building the board {key} over {len(self.symbols)} coins (once; "
                 f"about 5-15 minutes) ...")
        started = time.time()
        span = DAY_BARS * B
        wspan = w * B
        for si, sym in enumerate(self.symbols):
            T, _O, _H, _L, C, Q = self.load(sym)
            acc = 0.0
            accw = 0.0
            for i in range(len(T)):
                q = Q[i]
                acc += q
                accw += q
                if i >= DAY_BARS:
                    acc -= Q[i - DAY_BARS]
                if i >= w:
                    accw -= Q[i - w]
                if i < DAY_BARS or acc < min_qv or T[i] - T[i - DAY_BARS] != span:
                    continue
                if climb:
                    if T[i] - T[i - w] != wspan:
                        continue
                    if surge > 0 and accw < surge * acc * w / DAY_BARS:
                        continue
                    score = C[i] / C[i - w]
                elif down:
                    score = C[i - DAY_BARS] / C[i]          # the biggest 24h fall
                else:
                    score = C[i] / C[i - DAY_BARS]
                k = (T[i] + B - t_lo) // B
                if 0 <= k < n and score > best[k]:
                    best[k] = score
                    bsym[k] = si
                    bidx[k] = i
            if si % 100 == 0:
                self.log(f"  board {si}/{len(self.symbols)} coins, {time.time() - started:.0f}s")
        return (bsym, bidx)

    def stream(self, s: Settings):
        """
        Confirmed new leaders at the bot's check times, as the bot's
        check_leader decides them: [(t, symbol, end)], where end is the
        first later check at which another coin tops the board (the bot
        retries a waiting entry only until then).
        """
        key = s.stream_key()
        if key in self._streams:
            return self._streams[key]
        if key[0] == "events":
            import csv
            _, path, delay = s.board_key()
            period = s.check_ms()
            out = []
            for r in csv.DictReader(open(path)):
                t = int(r["t"]) + int(delay * 60_000)
                t = ((t + period - 1) // period) * period          # the next check
                if self.t_lo <= t < self.t_hi and r["symbol"] in self.index["first"]:
                    out.append((t, float(r.get("rank") or 0), r["symbol"], t + period))
            out.sort()                                  # same check: best rank first
            out = [(t, sym, end) for t, _rk, sym, end in out]
            self._streams[key] = out
            return out
        if key[0] == "topn":
            out = self._stream_topn(s.board_key(), s.check_ms())
            self._streams[key] = out
            return out
        if key[0] == "sector":
            out = self._stream_sector(s.board_key(), s.check_ms(),
                                      s.g.entry.confirm_minutes * 60_000)
            self._streams[key] = out
            return out
        out = self._leader_events(self.board(s.board_key())[0], s.check_ms(),
                                  s.g.entry.confirm_minutes * 60_000)
        self._streams[key] = out
        return out

    def _leader_events(self, bsym, period, confirm):
        """The bot's check_leader over a board: new confirmed leaders."""
        t_lo = self.t_lo
        first = ((t_lo + period - 1) // period) * period
        leader = cand = None
        since = 0
        events = []
        for t in range(first, self.t_hi + 1, period):
            k = (t - t_lo) // B
            si = bsym[k]
            if si < 0:
                continue
            sym = self.symbols[si]
            if events and events[-1][2] is None and events[-1][1] != sym:
                events[-1][2] = t                           # streak over
            if leader is None:
                leader = sym                                # the baseline leader
                continue
            if sym == leader:
                cand = None
                continue
            if sym != cand:
                cand, since = sym, t
            if t - since < confirm:
                continue
            leader, cand = sym, None
            events.append([t, sym, None])
        for e in events:
            if e[2] is None:
                e[2] = self.t_hi
        return [tuple(e) for e in events]

    def _stream_sector(self, key, period, confirm):
        """Sector contagion: at each new 24h leader, one peer that has not run yet."""
        path = self._cache_path("stream", key + (period, confirm))
        if path.exists():
            with open(path, "rb") as f:
                return pickle.load(f)
        _, min_qv, sfile, lo, hi, pick, skip = key
        sectors = json.load(open(sfile))
        skip_set = set(x for x in skip.split(",") if x)
        members: dict = {}
        for sym, cats in sectors.items():
            for c in cats:
                if c not in skip_set:
                    members.setdefault(c, set()).add(sym)
        leaders = self._leader_events(self.board(("change_24h", min_qv))[0], period, confirm)
        wanted: dict = {}                          # peer -> [(event index, t)]
        for n, (t, lead, _end) in enumerate(leaders):
            peers = set()
            for c in sectors.get(lead, []):
                peers |= members.get(c, set())
            peers.discard(lead)
            for p in peers:
                wanted.setdefault(p, []).append((n, t))
        self.log(f"sector peers for {len(leaders)} leaders across {len(wanted)} coins ...")
        cand: dict = {}                            # event index -> (score, peer)
        span = DAY_BARS * B
        for p, evs in wanted.items():
            if p not in self.index["first"]:
                continue
            T, _O, _H, _L, C, Q = self.load(p)
            for n, t in evs:
                i = bisect.bisect_left(T, t - B)
                if i >= len(T) or T[i] + B != t or i < DAY_BARS or T[i] - T[i - DAY_BARS] != span:
                    continue
                if sum(Q[i - DAY_BARS + 1:i + 1]) < min_qv:
                    continue
                ch = (C[i] / C[i - DAY_BARS] - 1) * 100
                if ch < lo or ch > hi:
                    continue
                score = (C[i] / C[i - 12] - 1) if pick == "climb1h" else ch
                if n not in cand or score > cand[n][0]:
                    cand[n] = (score, p)
        out = sorted((leaders[n][0], p, leaders[n][0] + period) for n, (_sc, p) in cand.items())
        with open(path, "wb") as f:
            pickle.dump(out, f)
        return out


# ================================================================== oracle
class Oracle:
    """
    Per-coin facts the account replay asks for: features at a time, the
    outcome of a trade opened at a time, the first check a waiting leader
    is rising. Unknown answers are recorded as misses, computed in bulk
    (each coin loaded once) and cached on disk.
    """

    def __init__(self, market: Market, log):
        self.m = market
        self.log = log
        self.feats: dict = {}
        self.outs: dict = {}              # exit key -> {(sym, t): outcome}
        self.rising: dict = {}
        self.marks: dict = {}             # (sym, t_entry, t) -> price at t / entry
        self.misses: dict = {}            # sym -> set of requests
        self._dirty = set()
        self._load("feats", self.feats, f"all-{FEATS_VERSION}")
        self._load("rising", self.rising)
        self._load("marks", self.marks)

    # -------------------------------------------------------------- cache
    def _load(self, kind, into, key="all"):
        p = self.m._cache_path(kind, key)
        if p.exists():
            with open(p, "rb") as f:
                into.update(pickle.load(f))

    def _outs_for(self, ek):
        if ek not in self.outs:
            self.outs[ek] = {}
            self._load("outs", self.outs[ek], ek)
        return self.outs[ek]

    def save(self):
        for kind in self._dirty:
            if kind == "feats":
                obj, key = self.feats, f"all-{FEATS_VERSION}"
            elif kind == "marks":
                obj, key = self.marks, "all"
            elif kind == "rising":
                obj, key = self.rising, "all"
            else:
                obj, key = self.outs[kind[1]], kind[1]
                kind = "outs"
            p = self.m._cache_path(kind, key)
            with open(str(p) + ".tmp", "wb") as f:
                pickle.dump(obj, f)
            os.replace(str(p) + ".tmp", p)
        self._dirty.clear()

    # ----------------------------------------------------------- requests
    def _miss(self, sym, req):
        self.misses.setdefault(sym, set()).add(req)

    def feature(self, sym, t):
        v = self.feats.get((sym, t))
        if v is None:
            self._miss(sym, ("f", t))
        return v

    def outcome(self, ek, sym, t):
        """(return, exit time, reason); False when the coin has no data then; None = miss."""
        memo = self._outs_for(ek)
        if (sym, t) not in memo:
            self._miss(sym, ("o", t, ek))
            return None
        return memo[(sym, t)] or False

    def mark(self, sym, t_entry, t):
        """Price at the close at t over the entry (the open of the bar at t_entry)."""
        key = (sym, t_entry, t)
        if key not in self.marks:
            self._miss(sym, ("m", t_entry, t))
            return None
        return self.marks[key]

    def first_rising(self, sym, a, b, period, minutes, min_rise):
        key = (sym, a, b, period, minutes, min_rise)
        if key in self.rising:
            return self.rising[key]
        self._miss(sym, ("r", a, b, period, minutes, min_rise))
        return "miss"

    # ------------------------------------------------------------ compute
    def fill(self, context) -> int:
        """Compute every recorded miss. Returns how many there were."""
        misses, self.misses = self.misses, {}
        total = sum(len(v) for v in misses.values())
        if not total:
            return 0
        self.log(f"  computing {total:,} trade facts on {len(misses)} coins ...")
        started = time.time()
        for n, (sym, reqs) in enumerate(sorted(misses.items())):
            d = self.m.load(sym)
            for req in reqs:
                if req[0] == "f":
                    self.feats[(sym, req[1])] = self._features(sym, d, req[1])
                    self._dirty.add("feats")
                elif req[0] == "o":
                    ek = req[2]
                    f = self.feats.get((sym, req[1])) or self._features(sym, d, req[1])
                    self._outs_for(ek)[(sym, req[1])] = self._outcome(
                        sym, d, req[1], ek, f, context)
                    self._dirty.add(("outs", ek))
                elif req[0] == "m":
                    T, O, _H, _L, C, _Q = d
                    j = bisect.bisect_left(T, req[1])
                    k = bisect.bisect_right(T, req[2] - B) - 1     # last bar closed by t
                    ok = j < len(T) and 0 <= k and O[j] > 0
                    self.marks[(sym, req[1], req[2])] = C[max(k, j)] / O[j] if ok else 1.0
                    self._dirty.add("marks")
                else:
                    self.rising[(sym,) + req[1:]] = self._rising(d, *req[1:])
                    self._dirty.add("rising")
            if n % 100 == 99:
                self.log(f"    {n + 1}/{len(misses)} coins, {time.time() - started:.0f}s")
        self.save()
        return total

    def _features(self, sym, d, t) -> dict:
        T, O, Hh, L, C, Q = d
        j = bisect.bisect_left(T, t)                # the bar that opens at t
        i = j - 1                                   # the bar that closed at t
        if j >= len(T) or i < 0 or T[i] + B != t:
            return {"ok": False}
        out = {"ok": True, "price": C[i], "rsi": None, "atr": None, "age": None,
               "btc24": None, "btc1": None}
        if i >= 168:
            out["rsi"] = rsi([C[i - 12 * k] for k in range(14, -1, -1)])
        if i >= 12 * 13:
            bars = []
            for h in range(12, -1, -1):
                a, b = i - 12 * h - 11, i - 12 * h
                bars.append((O[a], max(Hh[a:b + 1]), min(L[a:b + 1]), C[b]))
            out["atr"] = atr_pct(bars)
        first = self.m.index["first"].get(sym, T[0])
        if first - self.m.index["data_start"] > 7 * D:   # listed after the data starts
            out["age"] = (t - first) / D
        out.update(self._pump_features(sym, d, i, t))
        bT, _bO, _bH, _bL, bC, _bQ = self.m.btc()
        k = bisect.bisect_left(bT, t) - 1
        if k >= DAY_BARS and bT[k] + B == t:
            out["btc24"] = (bC[k] / bC[k - DAY_BARS] - 1) * 100
            out["btc1"] = (bC[k] / bC[k - 12] - 1) * 100
        return out

    def _pump_features(self, sym, d, i, t) -> dict:
        """The pump-and-dump measurements behind the test.max_* / min_* checks."""
        T, O, Hh, L, C, Q = d
        f = {}
        if i >= 8 * DAY_BARS:
            q24 = sum(Q[i - DAY_BARS + 1:i + 1])
            normal = sum(Q[i - 8 * DAY_BARS + 1:i - DAY_BARS + 1]) / 7
            f["prior_vol"] = normal
            f["vol_surge"] = q24 / normal if normal > 0 else None
        if i >= DAY_BARS and C[i - DAY_BARS] > 0:
            g24 = C[i] / C[i - DAY_BARS]
            if g24 > 1.0:
                f["share_1h"] = math.log(C[i] / C[i - 12]) / math.log(g24)
                f["share_4h"] = math.log(C[i] / C[i - 48]) / math.log(g24)
            f["below_high"] = (1 - C[i] / max(Hh[i - DAY_BARS + 1:i + 1])) * 100
        if i >= 84:
            hi, lo = max(Hh[i - 11:i + 1]), min(L[i - 11:i + 1])
            f["upper_wick"] = (hi - C[i]) / (hi - lo) if hi > lo else 0.0
            before = sum(Q[i - 83:i - 11]) / 6
            f["vol_trend"] = sum(Q[i - 11:i + 1]) / before if before > 0 else None
        if i >= 32 * DAY_BARS:
            f["prior_pump"] = max((C[j] / C[j - DAY_BARS] - 1) * 100
                                  for j in range(i - 31 * DAY_BARS, i - 2 * DAY_BARS, 12))
        fl = self.m.flow(sym)
        if fl and i >= 8 * DAY_BARS:
            fT, fN, fB = fl
            k = bisect.bisect_left(fT, T[i])
            if k < len(fT) and fT[k] == T[i] and k >= 8 * DAY_BARS:
                q1 = sum(Q[i - 11:i + 1])
                if q1 > 0:
                    f["buy_share_1h"] = sum(fB[k - 11:k + 1]) / q1
                n1 = sum(fN[k - 11:k + 1])
                n7 = sum(fN[k - 8 * DAY_BARS + 1:k - DAY_BARS + 1])
                q7 = sum(Q[i - 8 * DAY_BARS + 1:i - DAY_BARS + 1])
                if n7 > 0:
                    f["trades_surge"] = n1 / (n7 / (7 * 24))
                if n1 > 0 and n7 > 0 and q7 > 0:
                    f["trade_size_x"] = (q1 / n1) / (q7 / n7)
        sp = self.m.spot(sym)
        if sp != "missing" and i >= 8 * DAY_BARS:
            sq1 = sq24 = sb1 = sq7 = 0.0
            if sp is not None:
                _n, sT, sQ, sB = sp
                k = bisect.bisect_left(sT, T[i])
                if k < len(sT) and sT[k] == T[i]:
                    sq1 = sum(sQ[max(0, k - 11):k + 1])
                    sb1 = sum(sB[max(0, k - 11):k + 1])
                    sq24 = sum(sQ[max(0, k - DAY_BARS + 1):k + 1])
                    if k >= 8 * DAY_BARS:
                        sq7 = sum(sQ[k - 8 * DAY_BARS + 1:k - DAY_BARS + 1]) / 7
            f["has_spot"] = 1.0 if sq24 > 0 else 0.0
            fq1 = sum(Q[i - 11:i + 1])
            fq24 = sum(Q[i - DAY_BARS + 1:i + 1])
            f["spot_share_1h"] = sq1 / (sq1 + fq1) if sq1 + fq1 > 0 else 0.0
            f["spot_share_24h"] = sq24 / (sq24 + fq24) if sq24 + fq24 > 0 else 0.0
            if sq1 > 0:
                f["spot_buy_1h"] = sb1 / sq1
                if f.get("buy_share_1h") is not None:
                    f["spot_lead"] = f["spot_buy_1h"] - f["buy_share_1h"]
            if sq7 > 0:
                f["spot_surge"] = sq24 / sq7
        fu = self.m.funding(sym)
        if fu:
            k = bisect.bisect_right(fu[0], t) - 1
            if k >= 0 and t - fu[0][k] < 9 * H:
                f["funding"] = fu[1][k]
        return f

    @staticmethod
    def _outcome_short(d, t, ek, feat, peak_on="high", slip=0.0):
        """(net return, exit time, reason) of a SHORT opened at the open of the bar at t:
        stop stop_pct above, take-profit target_pct below, and the ladder mirrored
        (stop to entry once the price is first_pct below it, then a step behind)."""
        cost, stop_pct, target_pct, ladder_on, first, step, _m, max_h = ek[:8]
        T, O, Hh, L, C, _Q = d
        j = bisect.bisect_left(T, t)
        if j >= len(T) or not feat.get("ok"):
            return False
        e = O[j]
        sl = e * (1 + stop_pct / 100)
        tp = e * (1 - min(target_pct, 95.0) / 100) if target_pct > 0 else 0.0
        trough, t0 = e, T[j]
        for k in range(j, len(T)):
            if Hh[k] >= sl:
                px = max(sl, O[k]) * (1 + slip / 100)
                why = "stop" if sl > e else ("ladder stop at entry" if sl == e
                                             else "ladder stop in profit")
                return 1 - px / e - cost, T[k] + B, why
            if tp and L[k] <= tp:
                return 1 - min(tp, O[k]) / e - cost, T[k] + B, "take-profit"
            close_t = T[k] + B
            if ladder_on and max_h > 0 and sl > e and close_t - t0 >= max_h * H:
                return 1 - C[k] / e - cost, close_t, "time limit"
            seen = L[k] if peak_on == "high" else C[k]
            if ladder_on and seen < trough:
                trough = seen
                gain = round((1 - trough / e) * 100, 9)
                if gain >= first:
                    level = e
                    steps = int(gain // step)
                    if steps >= 2:
                        level = min(level, e * (1 - (steps - 1) * step / 100))
                    if level < sl:
                        sl = level
        return 1 - C[-1] / e - cost, T[-1] + B, "end of data"

    @staticmethod
    def _rising(d, a, b, period, minutes, min_rise):
        """First check in [a, b) where the 24h % climbs >= min_rise per minute."""
        T, _O, _H, _L, C, _Q = d
        back = max(1, bars_for(minutes))
        t = ((a + period - 1) // period) * period
        while t < b:
            i = bisect.bisect_left(T, t - B)
            if i < len(T) and T[i] + B == t and i - back - DAY_BARS >= 0:
                now = C[i] / C[i - DAY_BARS]
                then = C[i - back] / C[i - back - DAY_BARS]
                if (now - then) * 100 / (back * 5) >= min_rise:
                    return t
            t += period
        return None

    def _outcome(self, sym, d, t, ek, feat, context):
        """(net return, exit time, reason) of a long opened at the open of the bar at t."""
        peak_on, slip = "high", 0.0
        if ek[-1] == "short":
            if "real" in ek:
                i = ek.index("real")
                peak_on, slip = ek[i + 1], ek[i + 2]
            return self._outcome_short(d, t, ek, feat, peak_on, slip)
        if "real" in ek:
            i = ek.index("real")
            peak_on, slip = ek[i + 1], ek[i + 2]
            ek = ek[:i] + ek[i + 3:]
        ladder_on_spot = None
        if ek and ek[0] == "sqspot":
            ladder_on_spot, ek = ek[1], ek[2:]
        hard_time = False
        if ek and ek[0] == "hardtime":
            hard_time, ek = True, ek[1:]
        tp_spot = False
        if ek and ek[0] == "tpspot":
            tp_spot, ek = True, ek[1:]
        ev_stop = None
        if ek and ek[0] == "evstop":
            ev_stop = load_event_stops(ek[1]).get((sym, t))
            ek = ek[2:]
        pyr, pyr_frac, re_h, re_max = (), 0.0, 0.0, 0
        if "pyr" in ek:
            i = ek.index("pyr")
            pyr, pyr_frac, re_h, re_max = ek[i + 1:i + 5]
            ek = ek[:i] + ek[i + 5:]
        (cost, stop_pct, target_pct, ladder_on, first, step, mode, max_h, stop_mode,
         atr_mult, atr_min, atr_max, part_pct, part_frac, on_new) = ek[:15]
        if "atr_dyn" in ek:
            _tag, tp_m, lad_m = ek[-3:]
            ek = ek[:-3]
            a = feat.get("atr")
            if a:
                if tp_m:
                    target_pct = min(300.0, max(5.0, tp_m * a))
                if lad_m:
                    first = step = min(50.0, max(3.0, lad_m * a))
        T, O, Hh, L, C, _Q = d
        j = bisect.bisect_left(T, t)
        if j >= len(T) or not feat.get("ok"):
            return False
        if stop_mode == "atr" and feat.get("atr"):
            stop_pct = min(atr_max, max(atr_min, atr_mult * feat["atr"]))
        if ev_stop:
            stop_pct = ev_stop
        if tp_spot and not self._has_spot(sym, t):
            target_pct = 0.0
        if hard_time:
            max_h = -max_h                       # _leg: the time limit applies even when armed
        if ladder_on_spot is not None and \
                self._has_spot(sym, t) != (ladder_on_spot == "spot"):
            first = step = 1e9                   # this coin keeps no ladder
        changes = ()
        if on_new == "close_if_losing":
            min_hold, fee = ek[15] * 60_000, ek[16]
            changes = context["changes"][ek[17:]]
        total, legs, k0, e = 0.0, 0, j, O[j]
        while True:
            r, t_out, why, k_out, top = self._leg(sym, d, k0, e, t, stop_pct, target_pct, ladder_on,
                                                  first, step, mode, max_h, part_pct, part_frac,
                                                  cost, peak_on, slip, pyr, pyr_frac, changes,
                                                  ek, on_new)
            total += r
            legs += 1
            if not (re_h and legs <= re_max and why == "ladder stop in profit"):
                return total, t_out, why if legs == 1 else f"{why} (after re-entry)"
            # wait for a break of the leg's high
            k = k_out + 1
            while k < len(T) and T[k] < t_out - B + re_h * H and Hh[k] <= top:
                k += 1
            if k >= len(T) or Hh[k] <= top:
                return total, t_out, why if legs == 1 else f"{why} (after re-entry)"
            k0, e = k, max(top, O[k]) * (1 + slip / 100)   # bought as it breaks out

    def _has_spot(self, sym, t) -> bool:
        """Did the coin's Binance spot market trade in the 24h before t?"""
        memo = self.__dict__.setdefault("_spot_memo", {})
        if sym not in memo:
            memo.clear()                         # fill() goes coin by coin
            memo[sym] = self.m.spot(sym)
        sp = memo[sym]
        if sp in ("missing", None):
            return False
        _n, sT, sQ, _sB = sp
        a, b = bisect.bisect_left(sT, t - DAY_BARS * B), bisect.bisect_left(sT, t)
        return any(q > 0 for q in sQ[a:b])

    @staticmethod
    def _leg(sym, d, j, e, t, stop_pct, target_pct, ladder_on, first, step, mode, max_h,
             part_pct, part_frac, cost, peak_on, slip, pyr, pyr_frac, changes, ek, on_new):
        """One trade from bar j at price e: (return per first size, exit time, reason,
        exit bar, highest price seen)."""
        T, O, Hh, L, C, _Q = d
        hard = max_h < 0
        max_h = abs(max_h)
        init = e * (1 - stop_pct / 100)
        sl = init
        tp = e * (1 + target_pct / 100) if target_pct > 0 else 0.0
        part = e * (1 + part_pct / 100) if part_pct > 0 else 0.0
        banked, left = 0.0, 1.0
        adds = [[e * (1 + a / 100), None] for a in pyr]     # [trigger, fill price]
        peak, top = e, e
        t0 = T[j]
        if changes:
            min_hold, fee = ek[15] * 60_000, ek[16]
            c = bisect.bisect_right(changes, (t, "\uffff"))

        def value(px):
            v = banked + left * (px / e - 1) - cost
            for trig, fill in adds:
                if fill:
                    v += pyr_frac * (px / fill - 1 - cost)
            return v
        for k in range(j, len(T)):
            top = max(top, Hh[k])
            if L[k] <= sl:
                px = min(sl, O[k]) * (1 - slip / 100)
                why = "stop" if sl < e else ("ladder stop at entry" if sl == e else "ladder stop in profit")
                return value(px), T[k] + B, why, k, top
            for a in adds:
                if a[1] is None and Hh[k] >= a[0]:
                    a[1] = max(a[0], O[k])
            if part and left == 1.0 and Hh[k] >= part:
                banked = part_frac * (max(part, O[k]) / e - 1)
                left = 1.0 - part_frac
            if tp and Hh[k] >= tp:
                return value(max(tp, O[k])), T[k] + B, "take-profit", k, top
            close_t = T[k] + B
            if ladder_on and max_h > 0 and (sl < e or hard) and close_t - t0 >= max_h * H:
                return value(C[k]), close_t, "time limit", k, top
            seen = Hh[k] if peak_on == "high" else C[k]
            if ladder_on and seen > peak:
                peak = seen
                lv = ladder_stop(e, peak, first, step, mode=mode, init_stop=init)
                if lv is not None and lv > sl:
                    sl = lv
            if changes:
                while c < len(changes) and changes[c][0] <= close_t:
                    ct, new = changes[c]
                    c += 1
                    if new != sym and ct - t0 >= min_hold and ct == close_t \
                            and C[k] <= e * (1 + fee / 100):
                        return value(C[k]), close_t, "new leader, not profitable", k, top
        return value(C[-1]), T[-1] + B, "end of data", len(T) - 1, top


# ================================================================= account
_SCORES: dict = {}
_EVSTOPS: dict = {}


def load_event_stops(path: str) -> dict:
    """{(symbol, check time): stop %} from an events file's stop_pct column, keyed
    by the check time the events stream buys at (delay 0, 5-minute checks)."""
    if path not in _EVSTOPS:
        import csv
        out = {}
        for r in csv.DictReader(open(path)):
            if r.get("stop_pct"):
                t = ((int(r["t"]) + B - 1) // B) * B
                out[(r["symbol"], t)] = float(r["stop_pct"])
        _EVSTOPS[path] = out
    return _EVSTOPS[path]


def load_scores(path: str) -> dict:
    """{(symbol, time): score} from a classifier's CSV (symbol,t,score)."""
    if path not in _SCORES:
        import csv
        with open(path) as f:
            _SCORES[path] = {(r["symbol"], int(r["t"])): float(r["score"])
                             for r in csv.DictReader(f)}
    return _SCORES[path]


def export_events(s: Settings, market: Market, oracle: Oracle, cost: float, out: Path,
                  log) -> int:
    """Every new leader with its measurements and the result of buying it alone
    with these exits: the training data for tools/backtest_ml.py."""
    import csv
    events = market.stream(s)
    ek = s.exit_key(cost)
    context = {"changes": {}}
    if s.g.exit.on_new_leader == "close_if_losing":
        context["changes"][s.stream_key()] = [(e[0], e[1]) for e in events]
    while True:
        missing = 0
        for t, sym, _ in events:
            if oracle.feature(sym, t) is None:
                missing += 1
            if oracle.outcome(ek, sym, t) is None:
                missing += 1
        if not missing:
            break
        oracle.fill(context)
    keys = ["price", "rsi", "atr", "age", "btc24", "btc1", "prior_vol", "vol_surge",
            "share_1h", "share_4h", "below_high", "upper_wick", "vol_trend", "prior_pump",
            "funding", "buy_share_1h", "trades_surge", "trade_size_x"]
    n = 0
    with open(out, "w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["symbol", "t", "change_24h"] + keys + ["ret", "exit_t", "why"])
        for t, sym, _ in events:
            f = oracle.feature(sym, t)
            o = oracle.outcome(ek, sym, t)
            if not f or not f.get("ok") or not o:
                continue
            w.writerow([sym, t, ""] + [("" if f.get(k) is None else f.get(k)) for k in keys]
                       + [o[0], o[1], o[2]])
            n += 1
    log(f"exported {n} leader events to {out}")
    return n


def utc_day(ms: int) -> int:
    return ms // D


class Account:
    """One replayed account, following the bot's open/close/sweep rules."""

    def __init__(self, s: Settings, oracle: Oracle, events, lo, hi, cost, deposits, context,
                 keep_trades: bool = False):
        self.s, self.o = s, oracle
        self.keep_trades = keep_trades
        self.events = [e for e in events if lo <= e[0] < hi]
        self.lo, self.hi = lo, hi
        self.cost = cost
        self.ek = s.exit_key(cost)
        self.start_dep, self.monthly_dep = deposits
        self.context = context
        self.complete = True
        self.ml = load_scores(s.test["ml_scores"]) if s.test["ml_scores"] else None
        self.sq_events = ([e for e in oracle.m.squeeze_events(s.sq, str(s.test["sq_rank"])) if lo <= e[0] < hi]
                          if s.test["with_squeeze"] else [])
        self.sq_ek = s.squeeze_exit_key(cost)
        self.giants = []
        if s.test["with_squeeze"] and int(s.test["giant_extra"] or 0) > 0:
            self.giants = [e for e in oracle.m.giant_events(
                s.sq, float(s.test["giant_funding_pct"]), float(s.test["giant_oi_pct"]),
                int(s.test["giant_hourly"])) if lo <= e[0] < hi]
        self.lo_events = ([e for e in oracle.m.loser_events(
            s.g.board.min_quote_volume, s.check_ms(), s.g.entry.confirm_minutes * 60_000)
            if lo <= e[0] < hi] if s.test["with_losers"] else [])
        self.lo_ek = s.losers_exit_key(cost)

    def _feat(self, sym, t):
        f = self.o.feature(sym, t)
        if f is None:
            self.complete = False
            self.o.outcome(self.ek, sym, t)     # likely needed next; saves a pass
        return f

    def run(self) -> dict:
        s, g, risk = self.s, self.s.g, self.s.risk
        en, ex, fl, sz, lm, sw = g.entry, g.exit, g.filters, g.sizing, g.limits, g.sweep
        period = s.check_ms()
        bal = dep = self.start_dep
        pending = withdrawn = income_month = income_total = 0.0
        swept = principal_out = 0.0
        held = {}
        closed_at = {}
        gainer_pnls, short_closed = [], {}
        day_opens, day_real, day_start = {}, {}, {}
        loss_streak, pause_until, peak = 0, 0, bal
        months, trades = [], []
        skips, exits = {}, {}
        next_month = self.lo + MONTH

        decisions = []
        dd_paused_since = {}

        last_skip = [""]
        FULL = ("max_positions full", "limit: max_exposure_pct", "risk: max_leverage ceiling")

        def skip(why):
            last_skip[0] = why
            skips[why] = skips.get(why, 0) + 1
            if self.keep_trades and self._evt and not why.startswith(("squeeze", "short")):
                decisions.append((self._evt[0], self._evt[1], why))

        tst = s.test
        marked = bool(tst["marked_equity"])
        clock = [self.lo]                         # the time equity is marked at

        def unrealised():
            """Open positions at their mark (test.marked_equity), as the live
            bot's marginBalance counts them. 0 in the old replay."""
            if not marked:
                return 0.0
            u, now = 0.0, clock[0]
            for k, p in held.items():
                if now <= p["t"]:
                    continue
                m = self.o.mark(k, p["t"], min(now, p["x"]))
                if m is None:
                    self.complete = False
                    continue
                u += p["n"] * ((1 - m) if p.get("s") == "short" else (m - 1))
            return u

        def equity():
            return bal - pending + unrealised()

        def fund(sym, t0, t1):
            """Funding a long received between t0 and t1, as a fraction of its
            entry notional (test.funding_scaled: on each settlement's value)."""
            if not tst["funding_scaled"]:
                return self.o.m.funding_paid(sym, t0, t1)
            fu = self.o.m.funding(sym)
            if not fu:
                return 0.0
            T, R = fu
            a, b = bisect.bisect_right(T, t0), bisect.bisect_right(T, t1)
            total = 0.0
            for k in range(a, b):
                gap = (T[k] - T[k - 1]) / H if k else 8.0
                gap = min(8.0, max(1.0, round(gap))) if gap > 0 else 8.0
                m = self.o.mark(sym, t0, T[k]) if T[k] > t0 else 1.0
                if m is None:
                    self.complete = False
                    m = 1.0
                total -= R[k] / 100 * gap / 8.0 * m
            return total

        # continuous drawdown, sampled at every decision and month end: profit
        # in dollars, and a time-weighted index that deposits do not move
        ddc = dict(W=None, dep=None, idx=1.0, idx_peak=1.0, mdd_pct=0.0,
                   P_peak=None, mdd_usd=0.0)

        curve, pause_log = [], []

        def sample():
            u = unrealised()
            W = bal + u + income_total + income_month
            if self.keep_trades:
                curve.append((clock[0], round(bal, 2), round(u, 2), dep, round(W, 2)))
            P = W - dep
            if ddc["P_peak"] is None or P > ddc["P_peak"]:
                ddc["P_peak"] = P
            ddc["mdd_usd"] = max(ddc["mdd_usd"], ddc["P_peak"] - P)
            if ddc["W"] and ddc["W"] > 0:
                ddc["idx"] *= max(0.0, W - (dep - ddc["dep"])) / ddc["W"]
            ddc["W"], ddc["dep"] = W, dep
            ddc["idx_peak"] = max(ddc["idx_peak"], ddc["idx"])
            ddc["mdd_pct"] = max(ddc["mdd_pct"], 1 - ddc["idx"] / ddc["idx_peak"])

        def dd_scale():
            cut, factor = float(s.test["dd_size_cut_pct"] or 0), float(s.test["dd_size_factor"])
            if not cut:                                   # the bot's own setting
                cut, factor = lm.drawdown_shrink_pct, lm.drawdown_shrink_factor
            if cut > 0 and peak > 0 and dd_equity() < peak * (1 - cut / 100):
                return factor
            return 1.0

        def dd_equity():
            """What the drawdown pause measures (see test.dd_counts_banked)."""
            return equity() + ((swept + principal_out) if s.test["dd_counts_banked"] else 0.0)

        def close(sym):
            nonlocal bal, pending, withdrawn, loss_streak, pause_until, swept, principal_out
            nonlocal income_month
            p = held.pop(sym)
            clock[0] = max(clock[0], p["x"])
            pnl = p["r"] * p["n"]
            bal += pnl
            if p.get("s") not in ("squeeze", "short"):
                closed_at[sym] = p["x"]           # the gainer's own rebuy cooldown
                gainer_pnls.append(pnl)
            elif p.get("s") == "short":
                short_closed[sym] = p["x"]
            day = utc_day(p["x"])
            day_real[day] = day_real.get(day, 0.0) + pnl
            exits[p["why"]] = exits.get(p["why"], 0) + 1
            trades.append(dict(sym=sym, t=p["t"], x=p["x"], n=round(p["n"], 2),
                               ret=round(p["r"] * 100, 2), pnl=round(pnl, 2), why=p["why"],
                               funding_pct=round(p.get("f", 0.0) * 100, 3),
                               kind=p.get("s") or "gainer"))
            if pnl < 0:
                loss_streak += 1
                if lm.pause_after_losses > 0 and loss_streak >= lm.pause_after_losses:
                    pause_until = p["x"] + lm.pause_hours * H
                    loss_streak = 0
            else:
                loss_streak = 0
            if not sw.enabled:
                return
            if pnl > 0 and not (sw.start_when_equity_usdt > 0 and equity() < sw.start_when_equity_usdt):
                pending += pnl * sw.pct / 100
                amount = int(pending * 100) / 100
                if amount >= sw.min_transfer_usdt:
                    bal -= amount
                    pending = round(pending - amount, 8)
                    income_month += amount
                    swept += amount
            if sw.principal_enabled:
                owed = int((dep - withdrawn) * 100) / 100
                if owed > 0 and bal >= sw.principal_trigger_x * dep:
                    bal -= owed
                    withdrawn += owed
                    income_month += owed
                    principal_out += owed

        def month_end(t):
            nonlocal next_month, bal, dep, income_month, income_total
            clock[0] = max(clock[0], t)
            income_total += income_month
            u = unrealised()
            months.append(dict(month=len(months) + 1, end=fmt(t), deposited=dep,
                               to_funding=round(income_month, 2),
                               funding_so_far=round(income_total, 2),
                               futures_balance=round(bal + u, 2),
                               profit_so_far=round(income_total + bal + u - dep, 2)))
            income_month = 0.0
            bal += self.monthly_dep
            dep += self.monthly_dep
            next_month += MONTH
            sample()

        def advance(u):
            while True:
                nxt = min((p["x"] for p in held.values()), default=None)
                if next_month <= u and (nxt is None or next_month < nxt):
                    month_end(next_month)
                elif nxt is not None and nxt <= u:
                    close(min(held, key=lambda k: held[k]["x"]))
                else:
                    return

        def notional_for(f):
            if en.notional_pct_of_equity <= 0:
                return en.notional_usdt
            share = gslots()[1]
            if sz.mode == "volatility" and f.get("atr"):
                share = min(sz.max_pct, max(sz.min_pct, share * sz.volatility_target_atr_pct / f["atr"]))
            elif sz.mode == "conviction":
                age = f["age"] if f.get("age") is not None else 1e9
                strong = ((f.get("rsi") is None or f["rsi"] <= sz.conviction_max_rsi_1h)
                          and age >= sz.conviction_min_listing_age_days
                          and (f.get("btc24") is None
                               or f["btc24"] >= sz.conviction_btc_min_change_24h_pct))
                share = sz.conviction_high_pct if strong else sz.conviction_low_pct
            pct = max(0.0, equity()) * share / 100
            n = max(pct * dd_scale(), en.min_notional_usdt) if pct > 0 else 0.0
            cap = float(s.test["max_notional_usdt"] or 0)
            return min(n, cap) if cap > 0 else n

        def filter_reason(f):
            if fl.min_price > 0 and f["price"] < fl.min_price:
                return "filter: min_price"
            if fl.min_listing_age_days > 0 and f.get("age") is not None \
                    and f["age"] < fl.min_listing_age_days:
                return "filter: min_listing_age_days"
            if fl.btc_min_change_24h_pct is not None and f.get("btc24") is not None \
                    and f["btc24"] < fl.btc_min_change_24h_pct:
                return "filter: btc_min_change_24h_pct"
            if fl.btc_max_drop_1h_pct > 0 and f.get("btc1") is not None \
                    and f["btc1"] < -fl.btc_max_drop_1h_pct:
                return "filter: btc_max_drop_1h_pct"
            if fl.max_rise_share_4h > 0 and f.get("share_4h") is not None \
                    and f["share_4h"] > fl.max_rise_share_4h:
                return "filter: max_rise_share_4h"
            if fl.max_rsi_1h > 0 and f.get("rsi") is not None and f["rsi"] > fl.max_rsi_1h:
                return "filter: max_rsi_1h"
            if self.ml is not None and float(s.test["min_ml_score"] or 0) > 0:
                sc = self.ml.get((self._sym, self._t))
                if sc is not None and sc < float(s.test["min_ml_score"]):
                    return "test: min_ml_score"
            if s.test["futures_only"] and f.get("has_spot") == 1.0:
                return "test: futures_only"
            ml = s.test["min_spot_lead"]
            if ml not in (0, 0.0, None, "") and f.get("spot_lead") is not None \
                    and f["spot_lead"] < float(ml):
                return "test: min_spot_lead"
            for name, feat, above in PUMP_CHECKS:
                limit = float(s.test[name] or 0)
                v = f.get(feat)
                if limit > 0 and v is not None and (v > limit if above else v < limit):
                    return f"test: {name}"
            return ""

        policy = s.test["when_full"]
        min_hold = float(s.test["replace_min_hold_hours"]) * H

        def gslots():
            """(max positions, % per trade, exposure cap %) for the balance now."""
            per = float(s.test["slots_per_usdt"] or 0)
            base_n, pct, cap = en.max_positions, en.notional_pct_of_equity, lm.max_exposure_pct
            if per <= 0 or cap <= 0 or pct <= 0:
                return base_n, pct, cap
            base_slots = max(1, int(round(cap / pct)))       # 2 at 20% / 40%
            n = min(int(s.test["slots_max"]), base_slots + int(max(0.0, equity()) // per))
            if s.test["slots_mode"] == "add":
                return max(base_n, n), pct, pct * n
            return max(base_n, n), cap / n, cap

        def gainer_held():
            """The gainer's MAIN positions (overflow ones do not take a slot, and
            with test.armed_free neither do armed ones)."""
            main = [(k, p) for k, p in held.items()
                    if p.get("s") not in ("squeeze", "short", "overflow")]
            if not (s.test["armed_free"] and self._evt):
                return [p for _, p in main]
            t, arm, out = self._evt[0], 1 + ex.ladder_first_pct / 100, []
            for k, p in main:
                m = self.o.mark(k, p["t"], t) if t > p["t"] else 1.0
                if m is None:
                    self.complete = False
                elif m >= arm:
                    continue
                out.append(p)
            return out

        def ov_open(sym, t, f, why_full):
            """test.overflow: buy the leader anyway, small, outside the slots."""
            if not s.test["overflow"]:
                return skip(why_full)
            if sum(1 for p in held.values() if p.get("s") == "overflow") >= int(s.test["overflow_max"]):
                return skip("overflow: max reached")
            eq = equity()
            pct = float(s.test["overflow_pct"] or 0)
            n = max(max(0.0, eq) * pct / 100 * dd_scale(), en.min_notional_usdt)
            cap = float(s.test["max_notional_usdt"] or 0)
            if cap > 0:
                n = min(n, cap)
            if lm.drawdown_pause_pct > 0 and dd_equity() < peak * (1 - lm.drawdown_pause_pct / 100):
                return skip("overflow: drawdown pause")
            if n < MIN_ORDER_USDT or eq < risk.min_equity_usdt:
                return skip("overflow: equity floor")
            if sum(p["n"] for p in held.values()) + n > eq * risk.max_leverage + 1e-9:
                return skip("overflow: max_leverage ceiling")
            out = self.o.outcome(self.ek, sym, t)
            if out is None:
                self.complete = False
                return
            if out is False:
                return skip("no candle data at entry")
            r, x, why = out
            if s.test["include_funding"]:
                r += fund(sym, t, x)
            held[sym] = dict(t=t, x=x, r=r, n=n, why="overflow " + why, s="overflow")

        def full(n):
            used = sum(p["n"] for p in gainer_held())
            eq = equity()
            return (len(gainer_held()) >= gslots()[0]
                    or (lm.max_exposure_pct > 0 and used + n > eq * gslots()[2] / 100 + 1e-9)
                    or sum(p["n"] for p in held.values()) + n > eq * risk.max_leverage + 1e-9)

        def victim(t):
            """test.when_full: the position to sell for room, None, or 'miss'."""
            pool = [k for k, p in held.items() if t - p["t"] >= min_hold]
            if not pool:
                return None
            if policy == "replace_oldest":
                return min(pool, key=lambda k: held[k]["t"])
            marks = {}
            for k in pool:
                m = self.o.mark(k, held[k]["t"], t)
                if m is None:
                    self.complete = False
                    return "miss"
                marks[k] = m
            if policy == "replace_stale":
                arm = 1 + ex.ladder_first_pct / 100
                pool = [k for k in pool if held[k].get("s") not in ("squeeze", "short", "overflow")
                        and marks[k] < arm]
                if not pool:
                    return None
            worst = min(pool, key=lambda k: marks[k])
            if policy == "replace_losing" and marks[worst] - 1 - self.cost >= 0:
                return None
            held[worst]["mark"] = marks[worst]
            return worst

        def make_room(t, f):
            """Sell positions until the new leader fits, as test.when_full says."""
            while held and full(notional_for(f)):
                v = victim(t)
                if v is None or v == "miss":
                    return v
                p = held[v]
                m = p.get("mark")
                if m is None:
                    m = self.o.mark(v, p["t"], t)
                    if m is None:
                        self.complete = False
                        return "miss"
                p.update(r=m - 1 - self.cost, x=t, why="replaced by a new leader")
                close(v)
            return "ok"

        skip_days = {int(x) for x in str(tst["skip_days"] or "").split(",") if x.strip()}

        def open_(sym, t):
            nonlocal peak
            clock[0] = max(clock[0], t)
            if tst["skip_hourly_neg_funding"]:
                fu = self.o.m.funding(sym)
                if fu:
                    k = bisect.bisect_right(fu[0], t) - 1
                    if k >= 1 and fu[1][k] < 0 and round((fu[0][k] - fu[0][k - 1]) / H) == 1:
                        return skip("test: hourly negative funding")
            if skip_days:
                wd = dt.datetime.fromtimestamp(t / 1000 + float(tst["skip_tz_hours"]) * 3600,
                                               dt.timezone.utc).weekday()
                if wd in skip_days:
                    return skip("test: skip_days")
            eq = equity()
            peak = max(peak, dd_equity())
            day = utc_day(t)
            day_start.setdefault(day, eq)
            if len(gainer_held()) >= gslots()[0] and policy == "refuse" \
                    and not s.test["overflow"]:
                return skip("max_positions full")
            f = self._feat(sym, t)
            if f is None:
                return
            if not f.get("ok"):
                return skip("no candle data at entry")
            if policy != "refuse" and make_room(t, f) == "miss":
                return
            if len(gainer_held()) >= gslots()[0]:
                return ov_open(sym, t, f, "max_positions full")
            eq = equity()
            n = notional_for(f)
            if lm.max_new_trades_per_day > 0 and day_opens.get(day, 0) >= lm.max_new_trades_per_day:
                return skip("limit: max_new_trades_per_day")
            if t < pause_until:
                return skip("limit: pause_after_losses")
            if lm.max_exposure_pct > 0 and sum(p["n"] for p in gainer_held()) + n \
                    > eq * gslots()[2] / 100 + 1e-9:
                return ov_open(sym, t, f, "limit: max_exposure_pct")
            if lm.daily_loss_limit_pct > 0 and day_real.get(day, 0.0) \
                    < -day_start[day] * lm.daily_loss_limit_pct / 100:
                return skip("limit: daily_loss_limit_pct")
            if lm.drawdown_pause_pct > 0 and dd_equity() < peak * (1 - lm.drawdown_pause_pct / 100):
                rebase = float(s.test["dd_rebase_days"] or 0)
                if 0 not in dd_paused_since:
                    pause_log.append((t, "pause on", round(peak, 2), round(dd_equity(), 2)))
                since = dd_paused_since.setdefault(0, t)
                if not rebase or t - since < rebase * 86_400_000:
                    return skip("limit: drawdown_pause_pct")
                pause_log.append((t, "reset", round(peak, 2), round(dd_equity(), 2)))
                peak = dd_equity()
            elif 0 in dd_paused_since:
                pause_log.append((t, "pause off", round(peak, 2), round(dd_equity(), 2)))
            dd_paused_since.clear()
            if n < MIN_ORDER_USDT:
                return skip("under the $5 exchange minimum")
            if eq < risk.min_equity_usdt:
                return skip("risk: below min_equity_usdt")
            if risk.daily_loss_limit_pct > 0 and day_start[day] > 0 and \
                    -day_real.get(day, 0.0) / day_start[day] * 100 >= risk.daily_loss_limit_pct:
                return skip("risk: daily_loss_limit_pct")
            if risk.max_trades_per_day > 0 and day_opens.get(day, 0) >= risk.max_trades_per_day:
                return skip("risk: max_trades_per_day")
            if sum(p["n"] for p in held.values()) + n > eq * risk.max_leverage + 1e-9:
                return skip("risk: max_leverage ceiling")
            out = self.o.outcome(self.ek, sym, t)
            if out is None:
                self.complete = False
                return
            if out is False:
                return skip("no candle data at entry")
            r, x, why = out
            fr = fund(sym, t, x) if s.test["include_funding"] else 0.0
            r += fr
            held[sym] = dict(t=t, x=x, r=r, n=n, why=why, f=fr)
            day_opens[day] = day_opens.get(day, 0) + 1

        sqe = s.sq.entry

        def sq_open(sym, t, giant=False):
            """Squeeze mode's buy, sharing the account with the gainer."""
            nonlocal peak
            clock[0] = max(clock[0], t)
            eq = equity()
            peak = max(peak, dd_equity())
            if sym in held:
                return skip("squeeze: already held")
            n_sq = sum(1 for p in held.values() if p.get("s") == "squeeze")
            n_extra = sum(1 for p in held.values() if p.get("s") == "squeeze" and p.get("giant_extra"))
            extra = False
            if n_sq >= sqe.max_positions:
                if not (giant and n_extra < int(tst["giant_extra"] or 0)):
                    return skip("squeeze: max_positions full")
                extra = True
            n = max(max(0.0, eq) * sqe.notional_pct_of_equity / 100 * dd_scale(),
                    sqe.min_notional_usdt)
            if float(tst["max_notional_usdt"] or 0) > 0:
                n = min(n, float(tst["max_notional_usdt"]))
            if n < MIN_ORDER_USDT or eq < risk.min_equity_usdt:
                return skip("squeeze: equity floor")
            if sum(p["n"] for p in held.values()) + n > eq * risk.max_leverage + 1e-9:
                return skip("squeeze: max_leverage ceiling")
            out = self.o.outcome(self.sq_ek, sym, t)
            if out is None:
                self.complete = False
                f = self.o.feature(sym, t)
                return
            if out is False:
                return skip("squeeze: no candle data")
            r, x, why = out
            fr = fund(sym, t, x) if s.test["include_funding"] else 0.0
            r += fr
            held[sym] = dict(t=t, x=x, r=r, n=n, why="squeeze " + why, s="squeeze", f=fr,
                             giant_extra=extra)
            if giant:
                skips["giant: opened" + (" as an extra slot" if extra else "")] = \
                    skips.get("giant: opened" + (" as an extra slot" if extra else ""), 0) + 1

        tst = s.test

        def lo_open(sym, t):
            """The second front: short a new 24h #1 loser."""
            nonlocal peak
            clock[0] = max(clock[0], t)
            eq = equity()
            peak = max(peak, dd_equity())
            mode = tst["losers_mode"]
            if mode == "gainers_losing":
                recent = gainer_pnls[-int(tst["losers_switch_n"]):]
                if len(recent) < int(tst["losers_switch_n"]) or sum(recent) >= 0:
                    return skip("short: gainers doing fine")
            if sym in held:
                return skip("short: already held")
            if t - short_closed.get(sym, -10 ** 15) < en.rebuy_cooldown_minutes * 60_000:
                return skip("short: cooldown")
            if sum(1 for p in held.values() if p.get("s") == "short") >= int(tst["losers_max_positions"]):
                return skip("short: max positions")
            f = self.o.feature(sym, t)
            if f is None:
                self.complete = False
                self.o.outcome(self.lo_ek, sym, t)
                return
            if not f.get("ok"):
                return skip("short: no candle data")
            if f["price"] < float(tst["losers_min_price"]):
                return skip("short: min price")
            if mode == "btc_down" and (f.get("btc24") is None
                                       or f["btc24"] >= float(tst["losers_btc_below"])):
                return skip("short: BTC not falling")
            n = max(max(0.0, eq) * en.notional_pct_of_equity / 100, en.min_notional_usdt)
            if float(tst["max_notional_usdt"] or 0) > 0:
                n = min(n, float(tst["max_notional_usdt"]))
            if n < MIN_ORDER_USDT or eq < risk.min_equity_usdt:
                return skip("short: equity floor")
            if sum(p["n"] for p in held.values()) + n > eq * risk.max_leverage + 1e-9:
                return skip("short: max_leverage ceiling")
            out = self.o.outcome(self.lo_ek, sym, t)
            if out is None:
                self.complete = False
                return
            if out is False:
                return skip("short: no candle data")
            r, x, why = out
            if tst["include_funding"]:
                r -= self.o.m.funding_paid(sym, t, x)      # a short pays what a long receives
            held[sym] = dict(t=t, x=x, r=r, n=n, why="short " + why, s="short")

        lo_queue = list(self.lo_events)

        def run_losers_until(t):
            while lo_queue and lo_queue[0][0] <= t:
                lt, lsym, _e = lo_queue.pop(0)
                advance(lt)
                lo_open(lsym, lt)

        giant_set = set(self.giants)
        # the squeeze's own order within a round (most negative funding first),
        # then giant signals
        sq_queue = sorted([(e[0], 0, n, e[1]) for n, e in enumerate(self.sq_events)]
                          + [(t, 1, n, sym) for n, (t, sym) in enumerate(self.giants)])

        def run_squeeze_until(t):
            while sq_queue and sq_queue[0][0] <= t:
                st, _kind, _n, ssym = sq_queue.pop(0)
                advance(st)
                sq_open(ssym, st, (st, ssym) in giant_set)

        def blocker(sym, t):
            closed = closed_at.get(sym)
            if en.rebuy_cooldown_minutes > 0 and closed is not None \
                    and t - closed < en.rebuy_cooldown_minutes * 60_000:
                return "cooldown"
            if en.buy_only_if_rising:
                r = self.o.first_rising(sym, t, t + 1, period, g.forecast.slope_minutes,
                                        en.min_rise_pct_per_min)
                if r == "miss":
                    self.complete = False
                    return "unknown"
                if r is None:
                    return "not rising"
            return ""

        def retry(sym, t, end, until):
            """The check at which a waiting leader is bought, or None."""
            a = t + period
            closed = closed_at.get(sym)
            if en.rebuy_cooldown_minutes > 0 and closed is not None:
                a = max(a, closed + int(en.rebuy_cooldown_minutes * 60_000))
            a = ((a + period - 1) // period) * period
            b = min(end, until)
            if a >= b:
                return None
            if not en.buy_only_if_rising:
                return a
            r = self.o.first_rising(sym, a, b, period, g.forecast.slope_minutes,
                                    en.min_rise_pct_per_min)
            if r == "miss":
                self.complete = False
                return None
            return r

        def retry_full(sym, t, until):
            """test.retry_full_hours: buy a leader refused for lack of room once
            a position closes, while it is still #1."""
            hours = float(tst["retry_full_hours"] or 0)
            if not hours or sym in held or last_skip[0] not in FULL:
                return
            limit = min(until, t + int(hours * H))
            rise = float(tst["retry_max_rise_pct"] or 0)
            while True:
                nxt = min((p["x"] for p in held.values()), default=None)
                if nxt is None:
                    return
                a = (nxt // period + 1) * period            # the first check after it
                if a >= limit:
                    return
                run_squeeze_until(a)
                run_losers_until(a)
                advance(a)
                if sym in held:
                    return
                if rise:
                    m = self.o.mark(sym, t, a)
                    if m is None:
                        self.complete = False
                        return
                    if m > 1 + rise / 100:
                        skip("retry: rose too far while waiting")
                        return
                self._evt = (a, sym)
                last_skip[0] = ""
                open_(sym, a)
                if sym in held:
                    skips["retry: bought after room freed"] = \
                        skips.get("retry: bought after room freed", 0) + 1
                    return
                if last_skip[0] not in FULL:
                    return

        evs = self.events
        self._evt = None
        for n_ev, (t, sym, end) in enumerate(evs):
            run_squeeze_until(t)
            run_losers_until(t)
            advance(t)
            clock[0] = max(clock[0], t)
            sample()
            if tst["no_gainer"]:
                continue
            self._evt = (t, sym)
            until = evs[n_ev + 1][0] if n_ev + 1 < len(evs) else self.hi
            if sym in held:
                skip("already holding it")
                continue
            f = self._feat(sym, t)
            if f is None:
                continue
            if not f.get("ok"):
                skip("no candle data at entry")
                continue
            self._sym, self._t = sym, t
            why = filter_reason(f)
            if why:
                skip(why)
                continue
            b = blocker(sym, t)
            if b == "unknown":
                continue
            if b:
                r = retry(sym, t, end, until)
                if r is None:
                    skip(f"entry guard: {b} while #1")
                    continue
                advance(r)
                if sym in held:
                    continue
                last_skip[0] = ""
                open_(sym, r)
                retry_full(sym, r, until)
            else:
                last_skip[0] = ""
                open_(sym, t)
                retry_full(sym, t, until)
        run_squeeze_until(self.hi - 1)
        run_losers_until(self.hi - 1)
        advance(self.hi)
        while next_month <= self.hi:
            month_end(next_month)
        clock[0] = max(clock[0], self.hi)
        if tst["hard_cutoff"]:
            for sym, p in held.items():         # still open: booked at the period's end
                if p["x"] <= self.hi:
                    continue
                m = self.o.mark(sym, p["t"], self.hi) if self.hi > p["t"] else 1.0
                if m is None:
                    self.complete = False
                    m = 1.0
                r = ((1 - m) if p.get("s") == "short" else (m - 1)) - self.cost
                fr = fund(sym, p["t"], self.hi) if tst["include_funding"] and p.get("s") != "short" else 0.0
                p.update(r=r + fr, x=self.hi, f=fr, why="open at period end (marked)")
        sample()
        for sym in sorted(held, key=lambda k: held[k]["x"]):
            close(sym)                          # still open: booked at their own exit
        income_total += income_month
        wins = [x for x in trades if x["pnl"] > 0]
        profits = [m["profit_so_far"] for m in months]
        top = sorted((x["pnl"] for x in trades), reverse=True)
        real = income_total + bal - dep
        return dict(
            max_drawdown_usd=round(ddc["mdd_usd"], 2),
            max_drawdown_pct=round(100 * ddc["mdd_pct"], 1),
            time_weighted_return_pct=round(100 * (ddc["idx"] - 1), 1),
            # simple subtraction of the best trades' P&L (ignores compounding)
            profit_without_top1=round(real - sum(top[:1]), 2),
            profit_without_top3=round(real - sum(top[:3]), 2),
            profit_without_top5=round(real - sum(top[:5]), 2),
            real_profit=round(income_total + bal - dep, 2),
            deposited=dep, to_funding_total=round(income_total, 2),
            of_which_profit_sweeps=round(swept, 2), of_which_principal=round(principal_out, 2),
            futures_balance_end=round(bal, 2),
            income_per_month=round(income_total / max(1, len(months)), 2),
            trades=len(trades), win_rate_pct=round(100 * len(wins) / max(1, len(trades)), 1),
            avg_return_per_trade_pct=round(sum(x["ret"] for x in trades) / max(1, len(trades)), 2),
            trading_pnl=round(sum(x["pnl"] for x in trades), 2),
            worst_profit_so_far=round(min(profits), 2) if profits else 0.0,
            months_behind_deposits=sum(1 for p in profits if p < 0),
            months=len(months), exit_reasons=exits, skipped=skips,
            best_trade=max(trades, key=lambda x: x["pnl"], default=None),
            worst_trade=min(trades, key=lambda x: x["pnl"], default=None),
            monthly=months, **({"trade_list": trades, "skipped_leaders": decisions,
                                "equity_curve": curve, "pause_log": pause_log}
                               if self.keep_trades else {}))


def fmt(ms: int) -> str:
    return dt.datetime.fromtimestamp(ms / 1000, dt.timezone.utc).strftime("%Y-%m-%d")


# ==================================================================== runs
#: --periods name=YYYY-MM-DD:YYYY-MM-DD,... : extra accounts replayed beside the
#: standard four (each starts empty with the same deposit schedule)
EXTRA_PERIODS: dict = {}


def periods(m: Market) -> dict:
    lo, hi = m.t_lo, m.t_hi
    mid = lo + 365 * D
    out = {"2y": (lo, hi), "year1": (lo, mid), "year2": (mid, hi),
           "last6m": (hi - 180 * D, hi)}
    for name, (a, b) in EXTRA_PERIODS.items():
        a, b = max(a, lo), min(b, hi)
        if a < b:
            out[name] = (a, b)
    return out


def parse_periods(text: str) -> dict:
    out = {}
    for part in filter(None, (x.strip() for x in text.split(","))):
        name, span = part.split("=", 1)
        a, b = span.split("~") if "~" in span else span.split(":")
        ms = lambda d: int(dt.datetime.strptime(
            d, "%Y-%m-%dT%H:%M" if "T" in d else "%Y-%m-%d").replace(
            tzinfo=dt.timezone.utc).timestamp() * 1000)
        out[name] = (ms(a), ms(b))
    return out


def replay(runs: list, market: Market, oracle: Oracle, cost: float, deposits, log,
           keep_trades: bool = False) -> list:
    """Replay every run over every period, filling the oracle until complete."""
    context = {"changes": {}}
    for r in runs:
        s = r["settings"]
        if s.g.exit.on_new_leader == "close_if_losing":
            k = s.stream_key()
            if k not in context["changes"]:
                context["changes"][k] = [(e[0], e[1]) for e in market.stream(s)]
    per = periods(market)
    todo = list(runs)
    started = time.time()
    for p in itertools.count(1):
        pending = []
        for i, r in enumerate(todo, 1):
            s = r["settings"]
            events = market.stream(s)
            r["results"] = {}
            done = True
            for name, (lo, hi) in per.items():
                acct = Account(s, oracle, events, lo, hi, cost, deposits, context,
                               keep_trades=keep_trades)
                r["results"][name] = acct.run()
                done = done and acct.complete
            if not done:
                pending.append(r)
            if i % 250 == 0:
                log(f"  pass {p}: {i}/{len(todo)} runs, {time.time() - started:.0f}s")
        n = oracle.fill(context)
        log(f"pass {p}: {len(todo)} runs replayed, {len(pending)} need more facts, "
            f"{n:,} facts computed")
        if not pending:
            return runs
        if not n:
            raise RuntimeError("replay could not complete: facts missing but none computed")
        todo = pending


def grid_specs(grid: dict | None, sets: dict) -> list:
    """A grid file (+ --set) as run specs: every combination of `vary`."""
    grid = grid or {}
    fixed = {**(grid.get("set") or {}), **sets}
    named = grid.get("runs") or [dict(name="", set={})]
    vary = grid.get("vary") or {}
    keys = list(vary)
    specs = []
    for spec in named:
        for combo in itertools.product(*(vary[k] if isinstance(vary[k], list) else [vary[k]]
                                         for k in keys)):
            ov = {**fixed, **(spec.get("set") or {}), **dict(zip(keys, combo))}
            if ov:
                specs.append(dict(name=spec.get("name") or "", overrides=ov))
    return specs


def build_runs(base_raw: dict, specs: list, shard=None, live: dict | None = None) -> list:
    """The live run first, then one run per distinct spec (same-as-live dropped)."""
    runs = [live or dict(name="LIVE (config.yaml as is)", overrides={})] + [dict(x) for x in specs]
    seen, out = set(), []
    for i, r in enumerate(runs):
        if i == 0 and "settings" in r:
            seen.add(r["id"])
            out.append(r)
            continue
        r["settings"] = Settings(base_raw, r["overrides"])
        changed = {k: v for k, v in r["settings"].flat.items()
                   if v != runs[0]["settings"].flat.get(k)} if i else {}
        r["changes"] = changed
        r.setdefault("round", 0 if i == 0 else 1)
        if i and not changed:
            continue                            # this combination is the live settings
        r["id"] = "live" if i == 0 else "r" + hashlib.sha1(
            json.dumps(changed, sort_keys=True, default=str).encode()).hexdigest()[:8]
        if r["id"] in seen:
            continue
        seen.add(r["id"])
        out.append(r)
    if shard:
        k, n = shard
        out = [out[0]] + [r for i, r in enumerate(out[1:]) if i % n == k - 1]
    return out


def round2_specs(runs1: list, cfg: dict, log, select: str = "both") -> tuple[list, dict]:
    """Every combination, across settings, of the round-1 values that beat live
    in both years (each setting may also stay at its live value)."""
    keep = int(cfg.get("keep_per_setting", 2))
    max_runs = int(cfg.get("max_runs", 3000))
    L = runs1[0]["results"]
    wins: dict = {}
    for r in runs1[1:]:
        x = r["results"]
        if select == "year1":
            # choose on year 1 alone, so year 2 stays an unseen test
            if x["year1"]["real_profit"] > L["year1"]["real_profit"]:
                wins.setdefault(r["group"], []).append((x["year1"]["real_profit"],
                                                        r["overrides"]))
        elif (x["year1"]["real_profit"] > L["year1"]["real_profit"]
                and x["year2"]["real_profit"] > L["year2"]["real_profit"]):
            wins.setdefault(r["group"], []).append((x["2y"]["real_profit"], r["overrides"]))
    for g in wins:
        wins[g].sort(key=lambda w: -w[0])
    groups = sorted(wins, key=lambda g: -wins[g][0][0])
    dropped = []

    def count(k):
        return math.prod(min(k, len(wins[g])) + 1 for g in groups)

    while groups and count(keep) > max_runs:
        if keep > 1:
            keep -= 1
        else:
            dropped.append(groups.pop())         # the weakest winner
    specs = []
    for combo in itertools.product(*[[None] + [ov for _, ov in wins[g][:keep]] for g in groups]):
        chosen = [ov for ov in combo if ov is not None]
        if len(chosen) < 2:
            continue                             # singles were round 1
        merged, clash = {}, False
        for ov in chosen:
            for k, v in ov.items():
                clash = clash or (k in merged and merged[k] != v)
                merged[k] = v
        if not clash:
            specs.append(dict(name="", overrides=merged, round=2, group="combo"))
    log(f"round 2: {len(groups)} settings beat live in both years alone "
        f"({', '.join(groups) or 'none'}); {len(specs)} combinations")
    return specs, dict(keep_per_setting=keep, groups=groups, dropped=dropped,
                       round2_runs=len(specs), select=select)


# ================================================================== report
def describe(r) -> str:
    if r["id"] == "live":
        return "(live settings)"
    text = ", ".join(f"{k.removeprefix('gainer.')}={json.dumps(v)}" for k, v in r["changes"].items())
    return (f"{r['name']}: " if r.get("name") else "") + (text or "(same as live)")


def write_report(doc: dict, out: Path) -> None:
    out.mkdir(parents=True, exist_ok=True)
    runs = doc["runs"]
    live = next(r for r in runs if r["id"] == "live")
    L = live["results"]

    def beats(r):
        return (r["results"]["year1"]["real_profit"] > L["year1"]["real_profit"]
                and r["results"]["year2"]["real_profit"] > L["year2"]["real_profit"])

    order = sorted(runs, key=lambda r: -r["results"]["2y"]["real_profit"])
    limit = int(doc.get("report_rows") or 150)
    rounds = sorted({r.get("round", 1) for r in runs if r["id"] != "live"}) or [1]
    lines = [
        "# Gainer strategy backtest report", "",
        f"- Generated: {doc['generated']} (tool version {doc['version']})",
        f"- Base config: `{doc['config']}`",
        f"- Data: {doc['data']['coins']} USDT perpetuals with 5-minute candles, delisted coins "
        f"included, {doc['data']['from']} to {doc['data']['to']}",
        f"- Deposits: ${doc['deposits']['start']:g} at the start, then "
        f"${doc['deposits']['monthly']:g} every 30 days",
        f"- Cost per round trip: {doc['cost_pct']:.2f}% of the trade (exit.fee_pct + "
        f"{doc['slippage_pct']:.2f}% slippage)",
        f"- Runs: {len(runs)} (the live settings + {len(runs) - 1} variants). Every run is in "
        f"results.csv (one row each) and results.json (all numbers, month by month).", "",
        "## How to read this", "",
        "- Each run is the live config.yaml with the settings in `changes` replaced. "
        "Settings not listed are the live values (see the last section).",
        "- Each period is a separate account that starts empty and gets the deposits above.",
        "- `real profit` = money moved to Funding + futures balance at the end - "
        "everything deposited. Positive means the account made money.",
        "- `year1`, `year2` are the first and second 365 days; `last6m` is the last 180 days.",
        "- `beats live both years` = more real profit than live in year 1 AND year 2, "
        "the check for a change that is not just luck in one period.",
        "- `worst` is the lowest profit-so-far at any month end over 2 years (how deep "
        "the account went under what was deposited); `behind` is how many month ends "
        "were below deposits.",
        "- With many runs some look good by chance. Prefer changes that beat live in both "
        "years, by a margin, and that make sense as trading rules.",
    ]
    if doc.get("search"):
        sr = doc["search"]
        lines += ["", "## Search", "",
                  "- Round 1 changes one setting at a time, over every value in the search space.",
                  ("- Round 2 combines, across settings, the round-1 values that beat live in "
                   "YEAR 1 (chosen on year 1 alone: year 2 is an unseen test, judge on it): "
                   if sr.get("select") == "year1" else
                   "- Round 2 combines, across settings, the round-1 values that beat live in "
                   "both years: ")
                  + f"up to {sr['keep_per_setting']} best value(s) per setting "
                  f"(or the live value), {sr['round2_runs']} combinations.",
                  "- Settings carried into round 2 (best 2y first): "
                  + (", ".join(sr["groups"]) or "none -- no single change beat live in both years")]
        if sr.get("dropped"):
            lines.append("- Winners left out of round 2 to stay under max_runs: "
                         + ", ".join(sr["dropped"]))
    head = ("| # | id | changes vs live | 2y profit | year1 | year2 | last6m | beats live both "
            "years | trades 2y | win % | avg/trade % | Funding $/month | worst | behind |")
    for rnd in rounds:
        title = {1: "Round 1: one setting changed at a time" if doc.get("search") else "Results",
                 2: "Round 2: combinations of the round-1 winners"}.get(rnd, f"Round {rnd}")
        rows = [live] + [r for r in order if r.get("round", 1) == rnd and r["id"] != "live"]
        rows.sort(key=lambda r: -r["results"]["2y"]["real_profit"])
        shown = rows[:limit + 1]
        if live not in shown:
            shown.append(live)
        lines += ["", f"## {title}, best 2-year real profit first", ""]
        if len(rows) > len(shown):
            lines += [f"Top {len(shown) - 1} of {len(rows) - 1} runs; the rest are in "
                      f"results.csv.", ""]
        lines += [head, "|---|---|---|---|---|---|---|---|---|---|---|---|---|---|"]
        for n, r in enumerate(shown, 1):
            x = r["results"]
            a = x["2y"]
            lines.append(
                f"| {n} | {r['id']} | {describe(r)} | {a['real_profit']:+.2f} | "
                f"{x['year1']['real_profit']:+.2f} | {x['year2']['real_profit']:+.2f} | "
                f"{x['last6m']['real_profit']:+.2f} | "
                f"{'-' if r['id'] == 'live' else ('YES' if beats(r) else 'no')} | {a['trades']} | "
                f"{a['win_rate_pct']:.0f} | {a['avg_return_per_trade_pct']:+.2f} | "
                f"{a['income_per_month']:.2f} | {a['worst_profit_so_far']:+.0f} | "
                f"{a['months_behind_deposits']}/{a['months']} |")
    import csv
    with open(out / "results.csv", "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["round", "id", "changes_vs_live", "profit_2y", "profit_year1", "profit_year2",
                    "profit_last6m", "beats_live_both_years", "trades_2y", "win_pct",
                    "avg_trade_pct", "funding_per_month", "worst_profit_so_far",
                    "months_behind_deposits"])
        for r in order:
            x = r["results"]
            a = x["2y"]
            w.writerow([r.get("round", 1), r["id"], describe(r), a["real_profit"],
                        x["year1"]["real_profit"], x["year2"]["real_profit"],
                        x["last6m"]["real_profit"],
                        "" if r["id"] == "live" else ("yes" if beats(r) else "no"),
                        a["trades"], a["win_rate_pct"], a["avg_return_per_trade_pct"],
                        a["income_per_month"], a["worst_profit_so_far"],
                        a["months_behind_deposits"]])
    flagged = [r for r in runs if r.get("notes")]
    if flagged:
        lines += ["", "## Replay warnings", ""]
        for r in flagged:
            for note in r["notes"]:
                lines.append(f"- {r['id']}: {note}")
    best = order[0] if order[0]["id"] != "live" else (order[1] if len(order) > 1 else None)
    for title, r in (("Live settings", live), ("Best run", best)):
        if r is None:
            continue
        a = r["results"]["2y"]
        lines += ["", f"## {title}: {r['id']} over 2 years", "", f"Changes: {describe(r)}", "",
                  f"Real profit {a['real_profit']:+.2f} on ${a['deposited']:,.0f} deposited: "
                  f"${a['to_funding_total']:,.2f} moved to Funding (${a['of_which_profit_sweeps']:,.2f} "
                  f"profit sweeps, ${a['of_which_principal']:,.2f} principal) and "
                  f"${a['futures_balance_end']:,.2f} left in futures.", "",
                  "Exits: " + ", ".join(f"{k} {v}" for k, v in sorted(a["exit_reasons"].items(),
                                                                       key=lambda kv: -kv[1])),
                  "",
                  "Leaders not bought: " + (", ".join(
                      f"{k} {v}" for k, v in sorted(a["skipped"].items(),
                                                    key=lambda kv: -kv[1])) or "none"), ""]
        for label in ("best_trade", "worst_trade"):
            tr = a.get(label)
            if tr:
                lines.append(f"- {label.replace('_', ' ')}: {tr['sym']} opened {fmt(tr['t'])}, "
                             f"{tr['ret']:+.2f}% ({tr['pnl']:+.2f} USDT), {tr['why']}")
        lines += ["", "| month | ends | deposited | to Funding | Funding so far | futures | "
                  "profit so far |", "|---|---|---|---|---|---|---|"]
        for m in a["monthly"]:
            lines.append(f"| {m['month']} | {m['end']} | {m['deposited']:.0f} | "
                         f"{m['to_funding']:.2f} | {m['funding_so_far']:.2f} | "
                         f"{m['futures_balance']:.2f} | {m['profit_so_far']:+.2f} |")
    lines += ["", "## Live settings every run starts from", "", "```"]
    lines += [f"{k} = {json.dumps(v)}" for k, v in sorted(doc["live_settings"].items())]
    lines += ["```", "", "## Method and limits", ""] + [f"- {x}" for x in METHOD]
    (out / "report.md").write_text("\n".join(lines) + "\n")
    (out / "results.json").write_text(json.dumps(doc, default=str))


METHOD = [
    "The board is rebuilt at every 5-minute close from the stored candles: 24h quote volume "
    "and 24h change (or the climb window) per coin, the same eligibility as the bot "
    "(board.min_quote_volume, excluded stablecoins).",
    "New leaders follow the bot's check_leader: checks every board.leader_check_minutes, "
    "entry.confirm_minutes of holding #1, and a waiting leader (rebuy cooldown, "
    "buy_only_if_rising) retried at later checks while it stays #1.",
    "An entry fills at the open of the next 5-minute bar. Within a bar the stop is checked "
    "before the take-profit (the cautious order); a stop that gaps fills at the bar's open.",
    "The ladder moves on each bar's high and protects from the next bar; the time limit and "
    "on_new_leader are judged at bar closes.",
    "Filters use 1h RSI(14) and 12h ATR built from 5-minute candles, BTC's 24h and 1h change, "
    "and the coin's first candle as its listing date (unknown for coins older than the data).",
    "A partial take-profit is booked with the rest of the trade when it closes.",
    "Sizing uses the balance without unrealised P&L. Below risk.min_equity_usdt the real bot "
    "halts until restarted; the replay just skips trades until deposits lift it.",
    "Positions still open at the end are booked at their own later exit (or the last price).",
    "Funding transfers follow sweep.*: pct of each win, carried in whole cents until "
    "min_transfer_usdt, and deposits moved out at principal_trigger_x.",
]


# ===================================================================== cli
def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--config", default=str(ROOT / "config.yaml"))
    common.add_argument("--data", default=str(DEFAULT_DATA), help="folder holding 5m/ (and cache/)")
    common.add_argument("--out", help="report folder (default: <data>/reports/<time>)")
    common.add_argument("--deposit-start", type=float, default=None)
    common.add_argument("--deposit-monthly", type=float, default=None)
    common.add_argument("--slippage-pct", type=float, default=0.05,
                        help="added to exit.fee_pct as the round-trip cost (default 0.05)")
    common.add_argument("--report-rows", type=int, default=150,
                        help="rows per table in report.md (every run is in results.csv)")
    common.add_argument("--periods", default="",
                        help="extra accounts: name=YYYY-MM-DD:YYYY-MM-DD or name=YYYY-MM-DDTHH:MM~YYYY-MM-DDTHH:MM, comma-separated (each starts empty)")
    common.add_argument("--keep-trades", action="store_true",
                        help="keep every run's trade list in results.json (big)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    run = sub.add_parser("run", parents=[common], help="replay settings and write a report")
    run.add_argument("--set", action="append", default=[], metavar="KEY=VALUE",
                     help="change one setting, e.g. gainer.filters.max_rsi_1h=85 (repeatable)")
    run.add_argument("--grid", help="YAML file of settings to vary (every combination is run)")
    run.add_argument("--shard", help="K/N: run only every Nth combination, starting at K")
    sr = sub.add_parser("search", parents=[common],
                        help="round 1: every value of every setting alone; "
                             "round 2: every combination of the round-1 winners")
    sr.add_argument("--space", default=str(ROOT / "tools" / "backtest_space.yaml"))
    sr.add_argument("--select-on", choices=("both", "year1"), default="both",
                    help="year1: pick round-2 settings on year 1 alone, so year 2 is "
                         "an unseen test")
    ex = sub.add_parser("export", parents=[common],
                        help="every new leader, its measurements and its result (CSV)")
    ex.add_argument("--set", action="append", default=[], metavar="KEY=VALUE")
    ex.add_argument("--csv", required=True)
    mg = sub.add_parser("merge", help="join results.json files from several machines")
    mg.add_argument("files", nargs="+")
    mg.add_argument("--out", required=True)
    args = ap.parse_args(argv)

    def log(msg):
        print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)

    if args.cmd == "merge":
        docs = [json.loads(Path(f).read_text()) for f in args.files]
        doc = docs[0]
        seen = {r["id"] for r in doc["runs"]}
        for d in docs[1:]:
            if d["data"] != doc["data"] or d["version"] != doc["version"]:
                raise SystemExit("cannot merge: different data or tool version")
            for r in d["runs"]:
                if r["id"] not in seen:
                    seen.add(r["id"])
                    doc["runs"].append(r)
        write_report(doc, Path(args.out))
        log(f"merged {len(doc['runs'])} runs into {args.out}/report.md")
        return 0

    EXTRA_PERIODS.update(parse_periods(args.periods))
    base_raw = yaml.safe_load(Path(args.config).read_text()) or {}
    grid = yaml.safe_load(Path(args.grid).read_text()) if getattr(args, "grid", None) else {}
    space = yaml.safe_load(Path(args.space).read_text()) if args.cmd == "search" else {}
    dep = (grid or space or {}).get("deposits") or {}
    deposits = (args.deposit_start if args.deposit_start is not None else float(dep.get("start", 50)),
                args.deposit_monthly if args.deposit_monthly is not None else float(dep.get("monthly", 50)))
    data = Path(args.data).expanduser()
    market = Market(data, log)
    oracle = Oracle(market, log)
    started = time.time()
    search_info = None

    if args.cmd == "export":
        sets = {k.strip(): parse_value(v) for k, v in (x.split("=", 1) for x in args.set)}
        st = Settings(base_raw, sets)
        export_events(st, market, oracle, (st.g.exit.fee_pct + args.slippage_pct) / 100,
                      Path(args.csv), log)
        return 0

    if args.cmd == "run":
        sets = {}
        for item in args.set:
            if "=" not in item:
                raise SystemExit(f"--set {item}: expected KEY=VALUE")
            k, v = item.split("=", 1)
            sets[k.strip()] = parse_value(v)
        shard = None
        if args.shard:
            k, n = (int(x) for x in args.shard.split("/"))
            if not 1 <= k <= n:
                raise SystemExit("--shard K/N needs 1 <= K <= N")
            shard = (k, n)
        runs = build_runs(base_raw, grid_specs(grid, sets), shard)
        cost = check_cost(runs, args.slippage_pct)
        log(f"{len(runs)} runs ({len(runs) - 1} variants + live)")
        replay(runs, market, oracle, cost, deposits, log, args.keep_trades)
    else:
        r1 = space.get("round1") or {}
        specs = [dict(name="", overrides={k: v}, group=k, round=1)
                 for k, values in (r1.get("single") or {}).items() for v in values]
        for group, sets_ in (r1.get("bundles") or {}).items():
            specs += [dict(name=group, overrides=ov, group=group, round=1) for ov in sets_]
        runs = build_runs(base_raw, specs)
        cost = check_cost(runs, args.slippage_pct)
        log(f"round 1: {len(runs) - 1} single changes + live")
        replay(runs, market, oracle, cost, deposits, log, args.keep_trades)
        specs2, search_info = round2_specs(runs, space.get("round2") or {}, log,
                                           args.select_on)
        runs2 = build_runs(base_raw, specs2, live=runs[0])[1:]
        if runs2:
            check_cost(runs2, args.slippage_pct)
            replay(runs2, market, oracle, cost, deposits, log, args.keep_trades)
        runs += runs2

    live = runs[0]["settings"]
    doc = dict(
        version=VERSION, generated=time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime()),
        config=args.config, deposits=dict(start=deposits[0], monthly=deposits[1]),
        cost_pct=cost * 100, slippage_pct=args.slippage_pct, keep_trades=args.keep_trades,
        report_rows=args.report_rows, search=search_info,
        data=dict(coins=len(market.symbols), fingerprint=market.fingerprint,
                  **{"from": fmt(market.t_lo), "to": fmt(market.t_hi)}),
        periods={k: [fmt(a), fmt(b)] for k, (a, b) in periods(market).items()},
        live_settings={k: v for k, v in live.flat.items()
                       if not k.startswith(IGNORED_PREFIXES)},
        runs=[dict(id=r["id"], name=r["name"], round=r.get("round", 1), changes=r["changes"],
                   notes=notes_for(r["settings"]), results=r["results"]) for r in runs])
    out = Path(args.out) if args.out else data / "reports" / time.strftime("%Y%m%d-%H%M%S")
    write_report(doc, out)
    log(f"done in {time.time() - started:.0f}s: {len(runs)} runs -> {out}/report.md")
    return 0


def check_cost(runs: list, slippage_pct: float) -> float:
    if len({r["settings"].g.exit.fee_pct for r in runs}) > 1:
        raise SystemExit("exit.fee_pct must be the same in every run (it is the cost model)")
    return (runs[0]["settings"].g.exit.fee_pct + slippage_pct) / 100


if __name__ == "__main__":
    sys.exit(main())
