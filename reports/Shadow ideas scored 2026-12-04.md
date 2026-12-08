# Shadow logger ideas, scored 2026-12-04

Data: shadow logger, 2026-10-10 to 2026-12-04. 472 distinct new 24h #1
leaders (first sighting per coin per 3h) with finished trades, each traded on
paper with the live gainer exits. Prices from 5m_live candles.
Scorer: tools/shadow_score.py. Pass rule (fixed 2026-10-09): more than 3
points in the predicted direction, with the same sign in both halves (split
2026-11-07).

All leaders: −2.11% average, 34% wins.

| idea | predicted | flagged n | flagged avg | rest avg | halves | verdict |
|---|---|---|---|---|---|---|
| 1a leverage limit cut 24h before | fade | 5 | +2.76 | −2.16 | +5.69 / n/a | too few cases |
| 1b hourly funding + negative funding | run | 18 | **−10.91** | −1.76 | −16.8 / −6.7 | fail (the OPPOSITE in both halves) |
| 2 short liquidations drying up | fade | 149 | −3.51 | −1.39 | −1.7 / −2.5 | fail (right direction, < 3 pts) |
| 3 hidden-seller share > median | fade | 230 | −2.47 | −1.61 | +0.4 / −2.1 | fail |
| 4 leader churn > median | fade | 176 | −2.43 | −1.92 | −4.2 / +2.7 | fail |

## Full slots and live-trade checks

- **Leaders arriving while the gainer was full:** 160, averaging −2.95%
  (vs −1.68% when not full). Missing them was not costly.
- **Idea 6 (borrow squeeze budget):** 12 cases, +3.30%. Too few.
- **Idea 7 (probe):** 57% of full-slot leaders touched +10% (avg +11.06% for
  those), but all of them together averaged −2.95%. A proper probe/promote
  replay was not done.
- **Idea 8 (sell a third at +10%), 48 real gainer trades:** +11.67% vs
  +12.51% actual. Worse.
- **Idea 9 (never-armed gainer positions):** their remaining return was
  +1.9% at every age (0–12h, 12–24h, 24–48h), against −2.1% for an average
  new leader. Keeping them beats swapping.
- **Squeeze ladder 30/30, 35 real squeeze trades:** −5.96% vs −3.85% without
  (price only). Worse.

## Conclusion

No idea passed. 1b's opposite result (leaders with hourly negative funding
fade hard) was not the pre-registered direction; the 2-year data is the
independent place to test it as a gainer filter.

## Follow-up: idea 1b as a gainer filter on the 2-year replay (`test.skip_hourly_neg_funding`)

| run | median 12m | year 1 | year 2 |
|---|---|---|---|
| current (compounding) | +2810 | +3247 | +2624 |
| skip hourly-negative leaders | +3109 | +3492 | +3065 (beats 8 of 12) |
| current, $6 per trade | +140 | +141 | +105 |
| skip, $6 per trade | +140 | +144 | +84 (beats 7 of 12) |

Not confirmed: at fixed size (the cleaner test) year 2 is worse and the
median is equal. Not deployed; the shadow logger keeps recording it.
