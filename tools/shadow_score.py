"""
Score the shadow logger's ideas (research_notes/new_methods_2026-10-09.md)
against what prices did afterwards.

    python3 tools/shadow_score.py [--shadow /opt/trading-bot/data/shadow]
                                  [--candles ~/backtest-data/5m_live]

Every new 24h #1 the logger saw (first sighting of a coin per 3 hours, the
gainer's rebuy cooldown, so 60-second flip-flops count once) is traded on
paper with the live gainer exits: buy at the next 5-minute open, 30% stop,
lock ladder 10/10 on closes, take-profit +95%, 48h limit if never armed,
1% stop slippage, 0.20% costs.

Each idea splits those leaders into the group it says should fade or run.
Pass rule, fixed on 2026-10-09: the predicted group's average return differs
from the rest by more than 3 percentage points in the predicted direction,
with the same sign in both halves of the period.
"""

from __future__ import annotations

import argparse
import bisect
import glob
import json
import os
import pickle
import statistics as st
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from tools.backtest_gainer import Oracle  # noqa: E402

H = 3_600_000
COOLDOWN = 3 * H


def load_jsonl(pattern):
    rows = []
    for f in sorted(glob.glob(pattern)):
        with open(f) as fh:
            rows += [json.loads(x) for x in fh if x.strip()]
    return rows


class Prices:
    def __init__(self, folder):
        self.folder, self.cache = folder, {}

    def get(self, sym):
        if sym not in self.cache:
            p = os.path.join(self.folder, f"{sym}.pkl")
            self.cache[sym] = pickle.load(open(p, "rb")) if os.path.exists(p) else None
        return self.cache[sym]


def trade(prices, sym, t_ms):
    """(return, exit ms, reason, best close %) of the live gainer exits, or None."""
    d = prices.get(sym)
    if not d:
        return None
    T = d[0]
    j = bisect.bisect_left(T, t_ms)
    if j >= len(T) - 1:
        return None
    e = d[1][j]
    r, x, why, k, _top = Oracle._leg(sym, d, j, e, T[j], 30.0, 95.0, True, 10.0, 10.0, "lock",
                                     48.0, 0.0, 0.5, 0.002, "close", 1.0, (), 0.0, (), (), "keep")
    if why == "end of data":
        return None                                    # still open: no outcome yet
    best = max(d[4][j:k + 1]) / e - 1
    return r, x, why, best


def judge(name, rows, flag, predicted, split):
    """predicted: 'fade' (flagged group should do worse) or 'run' (better)."""
    a = [r["ret"] for r in rows if flag(r) is True]
    b = [r["ret"] for r in rows if flag(r) is False]
    out = dict(idea=name, predicted=predicted, n_flag=len(a), n_rest=len(b))
    if len(a) < 5 or len(b) < 5:
        out["verdict"] = "too few cases"
        return out
    diff = st.mean(a) - st.mean(b)
    halves = []
    for part in (lambda r: r["t"] < split, lambda r: r["t"] >= split):
        aa = [r["ret"] for r in rows if part(r) and flag(r) is True]
        bb = [r["ret"] for r in rows if part(r) and flag(r) is False]
        halves.append(st.mean(aa) - st.mean(bb) if len(aa) >= 3 and len(bb) >= 3 else None)
    sign = -1 if predicted == "fade" else 1
    ok = (sign * diff > 3 and all(h is not None and sign * h > 0 for h in halves))
    out.update(avg_flag=round(st.mean(a), 2), avg_rest=round(st.mean(b), 2),
               win_flag=round(100 * sum(x > 0 for x in a) / len(a)),
               win_rest=round(100 * sum(x > 0 for x in b) / len(b)),
               diff=round(diff, 2), half1=None if halves[0] is None else round(halves[0], 2),
               half2=None if halves[1] is None else round(halves[1], 2),
               verdict="PASS" if ok else "fail")
    return out


def live_checks(a, prices):
    """Checks on the bot's real trades: squeeze ladder 30/30 (replayed from each
    real entry), idea 8 (sell a third at +10%), idea 9 (what old never-armed
    gainer positions went on to do)."""
    import csv
    import datetime as dt
    snaps = load_jsonl(f"{a.shadow}/positions-*.jsonl")
    kind_at = {}
    for s in snaps:
        for p in s["positions"]:
            kind_at.setdefault(p["sym"], []).append((s["t"] * 1000, p["kind"]))
    tpath = os.path.join(a.shadow, "..", "trades.csv")
    trades = []
    for r in csv.DictReader(open(tpath)):
        if r["mode"] != "live" or r["opened_utc"] < "2026-10-09":
            continue
        ts = lambda x: int(dt.datetime.strptime(x, "%Y-%m-%d %H:%M").replace(
            tzinfo=dt.timezone.utc).timestamp() * 1000)
        t0, t1 = ts(r["opened_utc"]), ts(r["closed_utc"])
        kinds = [k for (t, k) in kind_at.get(r["symbol"], []) if t0 <= t <= t1 + 15 * 60_000]
        if not kinds:
            continue
        notional = float(r["qty"]) * float(r["entry"])
        trades.append(dict(sym=r["symbol"], t0=t0, t1=t1, kind=kinds[0],
                           ret=float(r["pnl_usdt"]) / notional * 100 if notional else 0.0,
                           pnl=float(r["pnl_usdt"]), notional=notional))
    out = dict(live_trades_matched=len(trades))
    # squeeze ladder 30/30 vs none, both replayed from the real entry bar
    sq = [x for x in trades if x["kind"] == "squeeze"]
    base, lad, n = [], [], 0
    for x in sq:
        d = prices.get(x["sym"])
        if not d:
            continue
        j = bisect.bisect_left(d[0], x["t0"])
        if j >= len(d[0]) - 1:
            continue
        e = d[1][j]
        args = (x["sym"], d, j, e, d[0][j], 20.0, 0.0, True)
        tail = (0.0, 0.5, 0.002, "close", 1.0, (), 0.0, (), (), "keep")
        r0 = Oracle._leg(*args, 1e9, 1e9, "lock", -72.0, *tail)
        r1 = Oracle._leg(*args, 30.0, 30.0, "lock", -72.0, *tail)
        if r0[2] == "end of data" or r1[2] == "end of data":
            continue
        base.append(r0[0] * 100)
        lad.append(r1[0] * 100)
    out["squeeze_ladder_30_30"] = dict(
        trades=len(base), avg_no_ladder=round(st.mean(base), 2) if base else None,
        avg_ladder=round(st.mean(lad), 2) if lad else None,
        ladder_better=sum(1 for a_, b_ in zip(lad, base) if a_ > b_ + 0.01),
        ladder_worse=sum(1 for a_, b_ in zip(lad, base) if a_ < b_ - 0.01),
        note="price only, funding excluded (the same in both)")
    # idea 8: harvest a third at +10% on gainer trades that reached +10%
    g = [x for x in trades if x["kind"] == "gainer"]
    harvest = []
    for x in g:
        d = prices.get(x["sym"])
        if not d:
            continue
        j = bisect.bisect_left(d[0], x["t0"])
        k = bisect.bisect_left(d[0], x["t1"])
        if j >= k:
            continue
        if max(d[4][j:k + 1]) / d[1][j] - 1 >= 0.10:
            harvest.append((x["ret"], 10.0 / 3 + 2 * x["ret"] / 3))
    out["idea8_harvest_third_at_10pct"] = dict(
        trades_reaching_10pct=len(harvest),
        avg_actual=round(st.mean(h[0] for h in harvest), 2) if harvest else None,
        avg_with_harvest=round(st.mean(h[1] for h in harvest), 2) if harvest else None)
    # idea 9: never-armed gainer positions by age: what they went on to make
    final = {}
    for x in g:
        final.setdefault(x["sym"], []).append(x)
    buckets = {"0-12h": [], "12-24h": [], "24-48h": []}
    seen = set()
    for s in snaps:
        t = s["t"] * 1000
        for p in s["positions"]:
            if p["kind"] != "gainer" or (p["best"] or 0) >= 10 or p["ret"] is None or p["age_h"] is None:
                continue
            tr = next((x for x in final.get(p["sym"], []) if x["t0"] <= t <= x["t1"]), None)
            if not tr:
                continue
            b = "0-12h" if p["age_h"] < 12 else "12-24h" if p["age_h"] < 24 else "24-48h"
            key = (p["sym"], tr["t0"], b)
            if key in seen:
                continue
            seen.add(key)
            buckets[b].append(((1 + tr["ret"] / 100) / (1 + p["ret"] / 100) - 1) * 100)
    out["idea9_remaining_return_of_unarmed_gainer"] = {
        b: dict(n=len(v), avg_remaining=round(st.mean(v), 2) if v else None) for b, v in buckets.items()}
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--shadow", default="/opt/trading-bot/data/shadow")
    ap.add_argument("--candles", default=str(Path.home() / "backtest-data" / "5m_live"))
    ap.add_argument("--out", default=str(Path.home() / "backtest-data" / "reports" / "shadow_score"))
    a = ap.parse_args()
    os.makedirs(a.out, exist_ok=True)
    prices = Prices(a.candles)

    events = load_jsonl(f"{a.shadow}/events-*.jsonl")
    refill = {(r["t"], r["sym"]): r for r in load_jsonl(f"{a.shadow}/refill-*.jsonl")}
    brackets = load_jsonl(f"{a.shadow}/brackets.jsonl")
    finfo = load_jsonl(f"{a.shadow}/funding_info.jsonl")

    last, rows = {}, []
    for ev in sorted(events, key=lambda r: r["t"]):
        t = ev["t"] * 1000
        if t - last.get(ev["sym"], -10 ** 15) < COOLDOWN:
            continue
        last[ev["sym"]] = t
        res = trade(prices, ev["sym"], t)
        if res is None:
            continue
        r, x, why, best = res
        row = dict(t=t, sym=ev["sym"], ret=r * 100, why=why, best=best * 100, ev=ev,
                   refill=refill.get((ev["t"], ev["sym"])))
        rows.append(row)
    split = st.median(r["t"] for r in rows)

    def cut_before(sym, t):
        """Leverage limit or tier cap cut on this coin in the 24h before t."""
        for b in brackets:
            bt = b["t"] * 1000
            if b["sym"] == sym and t - 24 * H <= bt <= t and b.get("old") and b.get("new"):
                o, n = b["old"], b["new"]
                if (n.get("max_lev") or 0) < (o.get("max_lev") or 0) or \
                        (n.get("cap_last") or 0) < (o.get("cap_last") or 0):
                    return True
        return False

    def hourly_negative(r):
        fi, f = r["ev"].get("funding_info"), r["ev"].get("funding")
        if f is None:
            return None
        return bool(fi and fi.get("h") == 1 and f < 0)

    def liq_dry(r):
        l60, l240 = r["ev"].get("liq_60m"), r["ev"].get("liq_240m")
        if not l60 or not l240 or l240[0] <= 0:
            return None
        before = (l240[0] - l60[0]) / 3
        return l60[0] < 0.5 * before if before > 0 else None

    hs = [r["refill"]["hidden_share"] for r in rows if r["refill"] and r["refill"].get("hidden_share") is not None]
    hs_med = st.median(hs) if hs else None
    ch = [r["ev"].get("churn_24h") for r in rows if r["ev"].get("churn_24h")]
    ch_med = st.median(ch) if ch else None

    def hidden_high(r):
        x = r["refill"] and r["refill"].get("hidden_share")
        return None if x is None or hs_med is None else x > hs_med

    def churn_high(r):
        c = r["ev"].get("churn_24h")
        return None if not c or ch_med is None else c > ch_med

    ideas = [
        judge("1a leverage limit cut in the 24h before (Binance risk desk)", rows,
              lambda r: cut_before(r["sym"], r["t"]), "fade", split),
        judge("1b hourly funding interval while funding negative", rows, hourly_negative, "run", split),
        judge("2 short liquidations drying up while price rises", rows, liq_dry, "fade", split),
        judge(f"3 hidden-seller share above median ({hs_med:.2f})" if hs_med else "3 hidden seller",
              rows, hidden_high, "fade", split),
        judge(f"4 leader churn above median ({ch_med:g} coins in 24h)" if ch_med else "4 churn",
              rows, churn_high, "fade", split),
    ]

    # full-slot ideas: leaders that arrived while the gainer was full
    full = [r for r in rows if (r["ev"].get("bot") or {}).get("gainer_full")]
    borrow = [r for r in full if r["ev"]["bot"].get("would_borrow_squeeze")]
    armed = [r for r in full if r["best"] >= 10]
    slots = dict(
        leaders_scored=len(rows), arrived_while_full=len(full),
        full_avg=round(st.mean(r["ret"] for r in full), 2) if full else None,
        not_full_avg=round(st.mean(r["ret"] for r in rows if r not in full), 2) if len(full) < len(rows) else None,
        idea6_borrow_cases=len(borrow),
        idea6_borrow_avg=round(st.mean(r["ret"] for r in borrow), 2) if borrow else None,
        idea7_probe_reached_10pct=len(armed),
        idea7_share=round(100 * len(armed) / len(full), 1) if full else None,
        idea7_avg_of_those=round(st.mean(r["ret"] for r in armed), 2) if armed else None,
        idea7_probe_all_avg_3pct_size=round(st.mean(r["ret"] for r in full), 2) if full else None)

    allr = [r["ret"] for r in rows]
    summary = dict(leaders=len(rows), avg=round(st.mean(allr), 2),
                   win=round(100 * sum(x > 0 for x in allr) / len(allr)),
                   split_utc=__import__("datetime").datetime.utcfromtimestamp(split / 1000).strftime("%Y-%m-%d"))
    report = dict(summary=summary, ideas=ideas, full_slots=slots,
                  live=live_checks(a, prices))
    json.dump(report, open(os.path.join(a.out, "report.json"), "w"), indent=1)
    print(json.dumps(report, indent=1))


if __name__ == "__main__":
    main()
