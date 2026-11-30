# Lane drawdown diagnostic — 2026-11-30

**Question:** Main (autobets) and ENH are both in drawdown. Where did we go
wrong, and should we run the replay harness to see if the machine can be saved?

**Short answer.** Main's collapse is not a settlement bug and not one bad gate:
it is a jackpot day (2026-11-19) that tripled the bank, immediately followed by
the ordinary loss rate of a 25%-of-bank-per-day five-double program. ENH is
different and worse — it never had an edge and is now a zombie at 23% of base.
The selection side did drift: the engine moved to longer prices in the window
where the model's stated probability is measurably over-optimistic, and the
saturation tail (ranks 4–5) is 1 win in 12. **The harness cannot answer this
question**: it needs a morning pick pool per day and the pool archive ends
2026-10-31, so the whole drawdown window replays as `0 candidate-days`. What
needs saving is the measurement layer, not another recipe search.

Evidence is the committed ledger: `localdata/auto_tickets_state.json`,
`localdata/enhancement_tickets_state.json`, `localdata/auto_tickets_slice_ledger.jsonl`
and `localdata/clv_snapshots_2026-11.csv.gz`, all read by
[`scripts/audit_lane_drawdown.py`](../scripts/audit_lane_drawdown.py)
(read-only; every table below is reproducible with one command).

---

## 1. What the two lanes actually did

| | Main | ENH |
|---|---:|---:|
| bank now (% of 100% base) | **246.9%** | **23.1%** |
| peak | 676.8% on 11-19 | 101.2% on 10-16 |
| drawdown from peak | **−63.5%** | **−77.2%** |
| record | 99W/95L (51.0%) | 36W/44L (45.0%) |
| acca unit ROI (flat stake) | **+5.71% ±17.2%** (95%), t=+0.65 | **−11.14% ±21.9%**, t=−1.00 |
| leg unit ROI | +1.44% ±10.9%, n=194 | −8.33% ±10.9%, n=155 |
| leg hit vs market-implied | 66.5% vs 65.5% | 64.5% vs **69.3%** |
| hit rate needed at its own prices | 48.5% (got 51.0%) | 46.5% (got 45.0%) |

Two facts to hold on to:

1. **Main's measured edge is indistinguishable from zero.** +5.71% per acca has
   a 95% interval of −11.5% to +22.9%. It is not evidence of an edge and not
   evidence against one. Everything below therefore has to be argued from
   structure and risk, not from "the edge broke".
2. **ENH's is negative at the leg level with n=155** (−8.3%), and its legs hit
   64.5% when its own prices imply 69.3%. That is the classic
   paying-the-vig signature, not variance.

### Day concentration (Main)

| day | net (% of capital) |
|---|---:|
| 2026-11-19 | **+378.3** |
| 2026-11-18 | +85.5 |
| 2026-10-26 | +74.8 |
| 2026-11-09 | −113.8 |
| 2026-11-21 | −126.9 |
| 2026-11-20 | **−169.2** |

The best day is 258% of the entire net day-sum (+146.9%). On 11-19 both accas
won — a @9.64 (containing a @4.19 leg) and a @2.50 — a combined market price of
1 in 24. That day is why the peak exists. It is not a repeatable engine
output and it should not be allowed to size the next week's stakes.

---

## 2. Where the money left — the causes, separated

### 2A. Compounding at 25% of bank per day (Main) — a design property, not a bug

Stake is 25% of *free bank*, split evenly across up to 5 accas. Recorded
deployment is therefore always exactly a quarter of the bank at open
(11-20: 169.2% of capital on a 676.8% bank; 11-27: 82.8% on 331.3%). Four
total-loss bet-days in eight is what that stake costs:

| day | accas | outcome | bank |
|---|---|---|---:|
| 11-20 | 2.68 / 8.05 / 3.28 / 2.06 / 3.79 | 0W/5L | 507.6% |
| 11-21 | 1.84 / 7.10 / 3.24 / 2.91 / 3.16 | 0W/5L | 380.7% |
| 11-22 | 2.85 / 2.82 / 2.66 / 2.30 / 3.12 | 1W/4L | 329.3% |
| 11-27 | 2.65 / 2.95 / 6.08 / 3.90 / 2.72 | 0W/5L | 248.5% |

Monte Carlo at the live recipe (5 accas, odds 2.283, 25% of bank/day, 87
bet-days, 20k paths, seeded):

| true acca hit rate | deployment | median final | 10th pct | median maxDD | 90th pct maxDD | P(DD ≥ 1/3) |
|---|---:|---:|---:|---:|---:|---:|
| 0.49 (lower CI region) | 25% | 6.44× | 1.42× | **52%** | 72% | 95% |
| 0.51 (measured) | 25% | 17.2× | 3.81× | **45%** | 63% | 87% |
| 0.51 (measured) | 12.5% | 4.97× | 2.33× | 25% | 37% | 17% |
| 0.45 (ENH measured) | 25% | **0.89×** | 0.19× | 72% | 90% | 100% |

At the measured hit rate, the observed path (2.47× final, 63.5% max drawdown)
sits at the **5th and 10th percentile** — unlucky but entirely consistent with
the stake. At a true rate of 0.49 it is the 21st/23rd percentile, i.e. ordinary.
**The armed stake makes a ≥50% drawdown a 36%-likely event within 87 bet-days
even if the edge is real.** The 11-15 tripwire treated the earlier −45% slide as
evidence of failure; at this stake that slide is the median behaviour.

### 2B. Price drift to the band where the model is wrong (Main)

Average acca odds and leg prices drifted up while the hit rate fell:

| era | accas | hit | unit ROI | ±95% | avg acca odds |
|---|---:|---:|---:|---:|---:|
| to 11-08 | 141 | 58.9% | **+13.57%** | 16.5% | 2.00 |
| 11-09..11-14 | 8 | 25.0% | −49.12% | 66.5% | 2.93 |
| 11-15..11-30 (post-ship) | 45 | 31.1% | **−9.18%** | 51.4% | **3.06** |

Leg price mix (Main, settled legs): mean 1.44 and 0% above 2.5 before 11-09;
mean 1.74 with 16.7% above 2.0 and 6.7% above 2.5 after. The engine started
buying longer prices exactly when its doubles stopped landing.

Price-band calibration (Main legs, realized hit vs vig-free implied):

| band | n | hit | implied | delta | ROI |
|---|---:|---:|---:|---:|---:|
| 1.0–1.4 | 69 | 81.2% | 75.2% | **+6.0%** | **+7.68%** |
| 1.4–1.7 | 81 | 65.4% | 66.3% | −0.8% | −0.88% |
| 1.7–2.5 | 38 | 47.4% | 51.6% | −4.2% | −7.06% |
| 2.5+ | 6 | 33.3% | 30.2% | +3.1% | +14.83% |

The one band that pays is the deep band the 11-15 floor widening admitted
(`MIN_LEG_ODDS 1.30 → 1.25`). The mid band — where most of the drift went —
loses. Away legs are the sharpest version of this (see §13 of the
[11-15 diagnostic](edge_loss_diagnostic_2026-11-15.md), unchanged here):
AWAY 1.4–1.7 −9.10% (n=20), AWAY 1.7–2.5 −19.29% (n=9), while AWAY 1.0–1.4 is
+8.84% (n=22).

### 2C. The ranking optimises a cell that now loses (Main)

The engine ranks by stated probability, so it prefers the legs where the model
disagrees upward with the market. On the full live sample that cell is the worst
one, and the sign is the reverse of the 24-leg reading that produced the
§13 gate rule:

| model − market | n | hit | ROI |
|---|---:|---:|---:|
| model ≥ market + 5pp | 47 | 51.1% | **−4.85%** |
| within 5pp | 95 | 68.4% | +0.62% |
| model ≤ market − 5pp | 52 | **76.9%** | **+8.61%** |

Stated-probability calibration, Main:

| stated | n | hit | stated | delta | ROI |
|---|---:|---:|---:|---:|---:|
| <60% | 27 | 59.3% | 50.7% | +8.5% | +6.33% |
| 60–69% | 82 | 62.2% | 64.7% | −2.5% | **−6.91%** |
| 70%+ | 85 | 72.9% | 73.5% | −0.5% | +7.94% |

The printed slips also contain probabilities that cannot be probabilities:
20% of the 140 printed Main legs in November carry `prob × odds > 1.15`, and the
tail runs to 3.3× — "EMPOLI vs PISA HOME @ 4.20 (stated 77%)", "INVERNESS vs AYR
UNITED AWAY @ 5.26 (stated 63%)", "BOSTON RIVER vs MALDONADO HOME @ 4.19 (stated
74%)". A 77% shot priced at 4.20 is a 223% claimed edge on a 1X2 market. Whether
or not those three legs won, a ranking key built on that number is not ordering
by anything real. It is at minimum a display defect and at worst the reason the
engine reaches for longshots.

### 2D. Saturation (ranks 4–5) is the one armed lever with a live loss record

Rank-slot attribution on settled Main accas:

| slot | n | hit | unit ROI | ±95% |
|---|---:|---:|---:|---:|
| 1 | 87 | 44.8% | −2.23% | 29.4% |
| 2 | 76 | 63.2% | **+24.25%** | 22.4% |
| 3 | 19 | 57.9% | +22.53% | 55.0% |
| 4 | 7 | 14.3% | **−67.14%** | 64.4% |
| 5 | 5 | **0.0%** | **−100.00%** | — |

Slots 4–5 exist only because `SATURATED_ACCAS = 5` shipped on 11-15. They are
**1 win in 12 bets**. Post-ship alone, slots 1–3 are +22.7% / +12.1% / +15.0%
while slot 4 is −67.1% and slot 5 is −100%. Over the 13 post-ship bet-days Main
churned 1,024% of capital through the book and booked −10.9%.

### 2E. ENH: never an edge; the parity window was the worst stretch

| era | accas | hit | unit ROI | ±95% |
|---|---:|---:|---:|---:|
| to 11-08 | 52 | 38.5% | **−20.92%** | 27.7% |
| 11-15..11-30 | 26 | 57.7% | +7.54% | 36.5% |

`EDGE_FACTORY_ENH_COHORT_PARITY=1` has been set in the installed workflow and is
the default in `picks_today.py` since 2026-10-19. In that window
(10-19 → 11-08) the lane's legs hit 57.1% against 67.4% implied — **−16.78% ROI
on 77 legs** — and 39 accas returned −27.08%. The lane was already negative
before the switch (13 accas, −2.46%), so parity is a suspect, not a proven
cause; either way its leg-level expectation is negative across the whole
recorded history.

ENH's bands repeat Main's failure with tighter prices: 1.4–1.7 = −12.44% (n=76),
1.7–2.5 = −28.55% (n=15), 1.0–1.4 = +2.90% (n=63). Only the deep band is not
bleeding. At 23.1% of base, 25% of free bank is now 2–3% of capital per day, so
the lane cannot recover even while it prints near-break-even: it is a zombie
that keeps a losing selection rule in production for no stake of consequence.

### 2F. The instruments that should have caught this are broken

* **No replayable pools since 2026-10-31.** `localdata/archive/picks_morning/`
  (the archive the harness consumes) stops at 10-31, and `picks/` at 10-31.
  Every day of this drawdown is replay-invisible.
* **CLV is measuring nothing.** Of 1,067 pick pairs in
  `clv_snapshots_2026-11.csv.gz`, **98.9% are the identical quote from the same
  provider** (1,055 identical, 12 differing). The rolling "beat-later-price rate
  = 0.8%" is therefore arithmetic over unchanged numbers, not closing-line
  value. The only decay detector on the machine is blind, which is why a
  −63.5% giveback had to be noticed by hand.

---

## 3. Should we run the harness? No — and here is the proof

The harness rebuilds each day from that day's morning pool and re-runs the live
selection code. Two facts decide the question:

**Run 1 — the drawdown window is empty.**

```sh
PYTHONPATH=src:scripts python3 scripts/replay_harness.py \
  --since 2026-11-01 --until 2026-11-30 --drop-pending-days
```

```
REPLAY UNIVERSE: 0 candidate-days (selection precedes result grading)
live settings (reference)  log/day +0.0000  final 100%  days 0  accas 0  hit 0%
```

Zero. Not "no difference", not "small n" — no inputs. A harness run cannot see
the question that was asked.

**Run 2 — the lever the harness shipped is a no-op on the data it can see.**

```sh
PYTHONPATH=src:scripts python3 scripts/replay_harness.py \
  --since 2026-08-27 --until 2026-10-31 --drop-pending-days \
  --ab live "saturated_accas=5"
```

```
REPLAY UNIVERSE: 57 candidate-days (selection precedes result grading)
A: live settings       log/day +0.0533  final 1161%  days 46  accas 110  hit 59%  maxDD 25%
B: saturated_accas=5   log/day +0.0533  final 1161%  days 46  accas 110  hit 59%  maxDD 25%
cards differ on 0/57 days
NO-OP: the two variants produce IDENTICAL cards AND identical daily growth
```

(`--drop-pending-days` excludes 6 pending days, leaving 46 graded of 57
candidate-days; the bootstrap refuses both arms because nothing differs.)

The saturation cap — the half of the 11-15 ship that is 1-for-12 live — changes
**zero of 57 days** in the whole era window the harness can reach. The §22
certification ("P(B>A)=98%, 3 differ-days") was carried by a handful of days
that do not reproduce once the pool doctrine is live-faithful. Running the
harness again would not find the November problem; it would only re-price a
lever it cannot see firing.

**What the harness is still good for** (all operator-gated): the era ladder and
`--kelly`/`--slots` reads on the reachable universe as *relative* comparisons,
and `--parity` as an integration test. It is not a rescue tool, and a variant
that looks good on 43 pre-recovery bet-days is exactly the object that produced
this drawdown.

---

## 4. Where the 11-15 ship stands against its own tripwire

§23 pre-authorized a revert of the shipped bundle (`MIN_LEG_ODDS 1.30`,
`SATURATED_ACCAS None`) if live forward growth over ~15 graded bet-days was
"materially below the baseline trajectory". The window is now 13 graded bet-days
old (11-15 → 11-29).

**The literal test passes — and that is the problem.** Bank went 193.3% →
246.9% (+27.7%), because one 1-in-24 day is inside the window. Remove 11-19 and
the same window runs 298.5% → 246.9% (**−17.3%**), with the peak −63.5%. A
tripwire denominated in a single bank number cannot distinguish "the lever
works" from "one jackpot masked four 0%-return days". Any replacement should be
denominated in per-slot ROI and drawdown percentile, not in the bank.

The two halves of the bundle have opposite live evidence, so they should not be
reverted together:

| lever | live evidence | verdict |
|---|---|---|
| `MIN_LEG_ODDS 1.25` | 1.0–1.4 band: 81.2% hit vs 75.2% implied, +7.68% ROI (n=69) | **keep** |
| `SATURATED_ACCAS = 5` | ranks 4–5: 1 win in 12, −67%/−100% ROI; harness: no-op on 57 days | **revert to `None`** |

I have **not** changed either constant. §23 is an operator decision and
splitting it is a new one.

---

## 5. Recommendations, in the order the money is at risk

1. **Revert the saturation cap** (`SATURATED_ACCAS = 5` → `None` in
   `scripts/auto_tickets.py`, resolved in `select_accas` defaults). Keeps the
   floor widening, removes the lever with a 1-for-12 live record and a no-op
   replay record. Nothing else about the recipe moves.
2. **Cut total daily deployment.** 25% of bank/day on ~2.3-odds doubles makes
   a ≥50% drawdown a 36%-likely event inside ~3 months of bet-days (§2A). On
   the same recorded tickets, a 12.5% cap returns 199.8% with a 38.2% max
   drawdown instead of
   234.1% with 65.4%; 6.25% returns 154.9% with 20.8%. The handbook's "manual
   15-graded-bet-day review" of deployment is now due — this is that review's
   input, and the answer it supports is "halve it until the live edge has a
   positive interval".
3. **Stop ENH.** −8.3% per leg at n=155 with a shrinking bank is not a lane to
   tune; retire it the way the ML paper lane was retired, or move it to
   paper-only until any cohort has a positive live leg interval. Keeping it at
   2–3% of capital costs little money and a lot of credibility.
4. **Do not re-search the recipe with the harness.** The next engine change
   should be pre-registered with a minimum evidence size (the 24-leg
   model-vs-market cell, and the 3-differ-day saturation cell, both inverted at
   live n) and judged on forward data only.
5. **Repair the two blind instruments before anything else is certified.**
   (a) Resume committing the morning pick pool (the writers still run;
   persistence is what broke — see §23's capture-resume note), so the next
   drawdown is replayable. (b) Fix CLV so the second snapshot is a genuinely
   later quote from a different observation — otherwise delete the beat-rate
   from the reports rather than quote a number that cannot move.
6. **Cap the displayed probability at something defensible.** A slip that
   prints "77%" next to 4.20 invites the next operator decision to be made on a
   number that is not a probability. Either calibrate it or print it as a score.

---

## 6. Reproduce

```sh
PYTHONPATH=src python3 scripts/audit_lane_drawdown.py                 # both lanes
PYTHONPATH=src python3 scripts/audit_lane_drawdown.py --lane enh      # ENH only
PYTHONPATH=src python3 scripts/audit_lane_drawdown.py --json /tmp/dd.json
PYTHONPATH=src:scripts:tests python3 -m pytest tests/test_audit_lane_drawdown.py -q
```

Read-only: it opens the two lane states, the slice ledger and the CLV snapshot
archive, prints tables and writes nothing unless `--json`/`--md` is given. The
Monte Carlo is seeded (`seed=7`) and assumes independent accas, which is
optimistic — real drawdowns are at least as frequent as §2A reports.

---

## 7. What this does not establish

* It does not show Main has no edge. +5.71% ±17.2% is compatible with −11% and
  with +23%.
* It does not show the saturated cap *caused* the November slide; ranks 1–3 also
  lost on those days. It shows the cap bought 12 live bets, won 1, and cannot be
  validated by replay.
* It does not attribute ENH's collapse to cohort parity — the lane was already
  negative across its first 13 accas.
* It says nothing about settlement integrity. Every figure here comes from the
  committed finance as booked; if a result is mis-booked, this audit inherits
  it. Orphaned-leg healing is a separate, already-documented process
  ([§24](edge_loss_diagnostic_2026-11-15.md)).
