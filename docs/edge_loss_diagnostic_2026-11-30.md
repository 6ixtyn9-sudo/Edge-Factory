# Lane drawdown diagnostic — 2026-11-30

**Question:** Main (autobets) and ENH are both in drawdown. Where did we go
wrong, should we run the replay harness to see if the machine can be saved, and
should ENH be retired?

**Short answer.** The break is a **selection** break and it is datable: in the
week of 2026-11-09 the card's price mix stepped from 0–4% of legs above 2.0 to
25%, average acca odds went 2.42 → 3.07, and the doubles stopped landing
(50% → 20% hit). That is the international break of the
[11-15 diagnostic §2b](edge_loss_diagnostic_2026-11-15.md), and it has not
reverted: W48 still runs 8.8% of legs above 2.0 against a 0–4% pre-break
baseline. Staking is **not** the cause — it is the amplifier that sets how much
of the bank each bad card costs, and at 25% of bank per day a −1%-on-stake
window still prints a −63.5% drawdown. Both statements are in §2C, reconciled.

ENH should be **parked, not deleted**, on evidence of no demonstrated edge plus
correlated exposure (§2E). The replay harness cannot help: it has no pool for
the window (§3).

Evidence is the committed ledger — `localdata/auto_tickets_state.json`,
`localdata/enhancement_tickets_state.json`, `localdata/auto_tickets_slice_ledger.jsonl`,
`localdata/clv_snapshots_2026-11.csv.gz` — all read by
[`scripts/audit_lane_drawdown.py`](../scripts/audit_lane_drawdown.py). Every
table below is reproduced by that one command; it is read-only.

---

## 1. What the two lanes actually did

| | Main | ENH |
|---|---:|---:|
| bank now (% of 100% base) | **246.9%** | **23.1%** |
| peak | 676.8% on 11-19 | 101.2% on 10-16 |
| drawdown from peak | **−63.5%** | **−77.2%** |
| record | 99W/95L (51.0%) | 36W/44L (45.0%) |
| acca unit ROI (equal weight) | **+5.71% ±17.2%** (95%), t=+0.65 | **−11.14% ±21.9%**, t=−1.00 |
| leg unit ROI | +1.44% ±10.9%, n=194 | −8.33% ±10.9%, n=155 |
| leg hit vs market-implied | 66.5% vs 65.5% | 64.5% vs **69.3%** |
| hit rate needed at its own prices | 48.5% (got 51.0%) | 46.5% (got 45.0%) |

Neither lane's whole-history interval excludes zero, so nothing here is a
significance claim. What follows is about *structure* — where the losses sit,
when they started, and what sets their size.

### Day concentration (Main)

| day | net (% of capital) |
|---|---:|
| 2026-11-19 | **+378.3** |
| 2026-11-18 | +85.5 |
| 2026-10-26 | +74.8 |
| 2026-11-09 | −113.8 |
| 2026-11-21 | −126.9 |
| 2026-11-20 | **−169.2** |

The best day is 258% of the entire net day-sum. On 11-19 both accas won — a
@9.64 (containing a @4.19 leg) and a @2.50, a 1-in-24 combined price. That day
built the peak; it is not a repeatable engine output.

---

## 2. Where it broke

### 2A. The break is dated — and it is a selection regime change

| week | bet-days | accas | hit | equal-weight ROI | avg acca odds | legs > 2.0 | bank |
|---|---:|---:|---:|---:|---:|---:|---:|
| W42 (10-12→10-18) | 7 | 13 | 46.2% | −12.77% | 2.06 | 0.0% | 164.7% |
| W43 | 7 | 12 | 66.7% | +28.33% | 1.98 | 0.0% | 215.2% |
| W44 | 7 | 12 | 66.7% | +31.17% | 1.94 | 4.2% | 317.9% |
| W45 (11-02→11-08) | 6 | 12 | 50.0% | +25.58% | 2.42 | 0.0% | **455.1%** |
| **W46 (11-09→11-15)** | 5 | 10 | **20.0%** | **−59.30%** | **3.07** | **25.0%** | 193.3% |
| W47 (11-16→11-22) | 7 | 26 | 30.8% | +11.23% | 3.38 | 19.2% | 329.3% |
| W48 (11-23→11-29) | 5 | 17 | 35.3% | −29.71% | 2.49 | 8.8% | 246.9% |

Read the last four columns together: the price mix and the acca price stepped
up together in W46 and **stayed** up. W44–W45 bought 0–4% longshots; W46 bought
a quarter; W47–W48 still buy 9–19%. Hit rate fell from 50–67% to 20–35% and has
not recovered.

Two caveats, stated plainly:

* Leg-level price detail only survives from W42 (2026-10-12), so the "0–4%
  baseline" is five weeks, not the whole history.
* The trigger is a **supply** change, not a code change: `scripts/auto_tickets.py`
  is unchanged between 2026-10-14 and the 11-15 ship, and no model activation
  happened in November (`localdata/phase5_activation/active_era.json` is dated
  2026-10-07). A thin slate makes the miner reach into internationals and
  uncovered micro-leagues; those legs are longer, thinner-priced and
  worse-predicted. That mechanism is documented in §2b of the 11-15 diagnostic;
  the weekly table above is the same event, dated to the week rather than the day.

**New fact this window adds:** the drift outlived its trigger. Club football
returned around 11-21/22 and the card is still buying ~9% longshots with 35%
accas. Whatever else changes, the engine does not currently return to its
pre-break price mix on its own.

### 2B. The drift landed in the band where the model is wrong

Price-band calibration (Main legs, realized hit vs vig-free implied):

| band | n | hit | implied | delta | ROI |
|---|---:|---:|---:|---:|---:|
| 1.0–1.4 | 69 | 81.2% | 75.2% | **+6.0%** | **+7.68%** |
| 1.4–1.7 | 81 | 65.4% | 66.3% | −0.8% | −0.88% |
| 1.7–2.5 | 38 | 47.4% | 51.6% | −4.2% | **−7.06%** |
| 2.5+ | 6 | 33.3% | 30.2% | +3.1% | +14.83% |

The only band that pays is the deep one the 11-15 floor widening admitted
(`MIN_LEG_ODDS 1.30 → 1.25`). Everything the drift added sits in 1.4–2.5, which
is flat-to-negative. Away legs are the sharpest form of the same cell (§13 of
the 11-15 diagnostic, unchanged here): AWAY 1.4–1.7 −9.10% (n=20), AWAY 1.7–2.5
−19.29% (n=9), AWAY 1.0–1.4 +8.84% (n=22).

The ranking makes this worse, because it sorts by stated probability and so
prefers exactly the legs where the model disagrees upward with the market:

| model − market | n | hit | ROI |
|---|---:|---:|---:|
| model ≥ market + 5pp | 47 | 51.1% | **−4.85%** |
| within 5pp | 95 | 68.4% | +0.62% |
| model ≤ market − 5pp | 52 | **76.9%** | **+8.61%** |

That is the reverse of the 24-leg reading that produced the §13 gate rule. And
the printed probabilities at the long end are not probabilities: 20% of the 140
printed Main legs in November carry `prob × odds > 1.15`, tailing to 3.3× —
"EMPOLI vs PISA HOME @ 4.20 (stated 77%)", "INVERNESS vs AYR UNITED AWAY @ 5.26
(stated 63%)", "BOSTON RIVER vs MALDONADO HOME @ 4.19 (stated 74%)". A 77% shot
at 4.20 is a 223% claimed edge on a 1X2 market.

### 2C. Staking is the amplifier: it sets the size, not the sign

Two different ROI questions, both correct, often conflated:

| window | accas | equal-weight acca ROI | money ROI on recorded stake |
|---|---:|---:|---:|
| full history | 194 | +5.71% | **+3.59%** on 4,090% staked |
| post-ship | 45 | **−9.18%** | **−1.06%** on 1,024% staked |

Equal weight answers *"is the selection good?"*. Money answers *"what did the
bank do?"*. Post-ship they disagree by eight points because 11-19 carried 74.6%
of capital at stake and returned 453% — a single day that outweighs thirteen
days of drift in a stake-weighted average. **So: the selection decay is real
(−9.18% per acca equal-weight), and the money over the window was roughly flat
(−1.06%).** The −63.5% is neither: it is the *path* — three 0-for-5 days in a
row, each at 25% of bank, immediately after the peak.

That is what the stake decides. Monte Carlo at the live recipe (5 accas, odds
2.283, 87 bet-days, 20k seeded paths):

| true acca hit rate | deployment | median final | 10th pct | median maxDD | 90th pct maxDD |
|---|---:|---:|---:|---:|---:|
| 0.438 (true zero edge at these prices) | 25% | **0.49×** | 0.11× | **79%** | 93% |
| 0.438 (true zero edge) | 12.5% | 0.84× | 0.39× | 50% | 70% |
| 0.485 | 25% | 5.07× | 1.11× | 54% | 74% |
| 0.510 (measured) | 25% | 17.2× | 3.81× | **45%** | 63% |
| 0.510 (measured) | 12.5% | 4.97× | 2.33× | 25% | 37% |

Read the first two rows against the last two. **If selection is fine, 25% makes
a ~45–63% drawdown ordinary; if selection is broken, no stake setting fixes it —
it only decides how fast the bank finds out.** The observed path (2.47× final,
63.5% max DD) is the 5th/10th percentile under the measured edge and the 21st
percentile under a 0.49 edge.

So the honest ordering is: **selection decay is the cause; the stake is why one
week of it cost 63% of the bank instead of 15%.** Candidates that only reduce
the stake buy time without touching the cause — which is exactly why the next
section matters more.

### 2D. Saturation put the extra money on the worst part of the drift

Rank-slot attribution on settled Main accas:

| slot | n | hit | unit ROI | ±95% |
|---|---:|---:|---:|---:|
| 1 | 87 | 44.8% | −2.23% | 29.4% |
| 2 | 76 | 63.2% | **+24.25%** | 22.4% |
| 3 | 19 | 57.9% | +22.53% | 55.0% |
| 4 | 7 | 14.3% | **−67.14%** | 64.4% |
| 5 | 5 | **0.0%** | **−100.00%** | — |

Slots 4–5 exist only because `SATURATED_ACCAS = 5` shipped on 11-15; they are
**1 win in 12**. Post-ship alone, slots 1–3 are +22.7% / +12.1% / +15.0% while
slot 4 is −67.1% and slot 5 is −100%. The cap fires on the days the pool is
deepest — i.e. it adds cards precisely when the ranking has already run past the
prices that pay.

### 2E. ENH: no demonstrated edge, correlated with Main, and too small to matter

| era | accas | hit | unit ROI | ±95% | legs: hit vs implied |
|---|---:|---:|---:|---:|---|
| to 11-08 | 52 | 38.5% | **−20.92%** | 27.7% | 61.2% vs 69.3% (n=103) |
| 11-15→11-30 | 26 | 57.7% | +7.54% | 36.5% | 71.2% vs 72.3% (n=52) |

* Leg expectation is **−8.33% ± 10.9%** over n=155; the lane has never printed a
  positive whole-history interval on either acca or leg ROI.
* Its bands repeat Main's failure at tighter prices: 1.4–1.7 = −12.44% (n=76),
  1.7–2.5 = −28.55% (n=15); only 1.0–1.4 is not bleeding (+2.90%, n=63).
* `EDGE_FACTORY_ENH_COHORT_PARITY=1` is set in the workflow and defaults on in
  `picks_today.py` since 2026-10-19. In that window legs hit 57.1% against 67.4%
  implied — **−16.78% ROI on 77 legs**. The lane was already negative before the
  switch (13 accas, −2.46%), so parity is a suspect, not a proven cause; it does
  mean the live history cannot be read as one policy.
* **26% of ENH legs sit on fixtures Main bets the same day** (40 of 155). The
  markets differ (ENH is totals/over-under, Main is 1x2) but the underlying
  scores are shared, so the lanes are positively correlated on overlap days.
  ENH adds no independent bet stream where it overlaps; it adds a second way to
  be wrong about the same match.
* At 23.1% of base, 25% of free bank is 2–3% of capital per day. Over the last
  12 bet-days it staked 55.5% of capital and netted −0.4%. It can no longer move
  the bank in either direction — which removes the only reason to keep it live
  while it is unproven.

**Recommendation: park it, do not delete it.** The switch already exists and is
documented as inert: `ENH_BOARD_FLAG = EDGE_FACTORY_ENH_BOARD` — *"Unset, nothing
about the existing pipeline changes: no lane state is read, no artifact is
written."* Parking is one workflow line (`EDGE_FACTORY_ENH_BOARD: '1'` → `'0'`),
keeps every receipt and the registry code for a later decision, and can be
reversed in a minute.

Do not delete it yet, for two reasons: (1) post-11-15 it is *near*
break-even (+7.54% per acca, n=26), so "proven loser" would overstate the
evidence — "unproven and correlated" is what the data supports; (2) deleting
means removing the only consumer of `enh_registry`/`enh_pricing` (~150 KB of
code plus tests), which is a separate, larger decision than "stop placing
money". The 11-23 ML-lane retirement is the precedent for the deletion path.

A re-entry bar that is not a vibe: at least 100 settled accas under **one**
stated policy (parity question settled first), with the lower bound of acca ROI
above 0 — and paper/shadow output only until then.

### 2F. The instruments that should have caught this are broken

* **No replayable pools since 2026-10-31.** `localdata/archive/picks_morning/`
  (what the harness consumes) stops at 10-31, as does `picks/`. Every day of
  this drawdown is replay-invisible.
* **CLV is measuring nothing.** Of 1,067 pick pairs in
  `clv_snapshots_2026-11.csv.gz`, **98.9% are the identical quote from the same
  provider** (1,055 identical, 12 differing). The rolling "beat-later-price rate
  = 0.8%" is arithmetic over unchanged numbers, not closing-line value.

---

## 3. Should we run the harness? No — and here is the proof

The harness rebuilds each day from that day's morning pool and re-runs the live
selection code. Two runs decide the question.

**Run 1 — the drawdown window is empty.**

```sh
PYTHONPATH=src:scripts python3 scripts/replay_harness.py \
  --since 2026-11-01 --until 2026-11-30 --drop-pending-days
```

```
REPLAY UNIVERSE: 0 candidate-days (selection precedes result grading)
live settings (reference)  log/day +0.0000  final 100%  days 0  accas 0  hit 0%
```

Zero. Not "no difference", not "small n" — no inputs.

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
candidate-days.) The saturation cap changes **zero of 57 days** in the whole
window the harness can reach, against 1-for-12 live. Running it again would
re-price a lever it cannot see firing — and it cannot see the selection drift at
all, because the drift is a property of a pool the archive no longer contains.

**What it is still good for** (operator-gated): relative A/B reads and
`--parity` as an integration test on the reachable universe. It is not a rescue
tool.

---

## 4. Where the 11-15 ship stands against its own tripwire

§23 pre-authorized a revert of the shipped bundle (`MIN_LEG_ODDS 1.30`,
`SATURATED_ACCAS None`) if live forward growth over ~15 graded bet-days was
"materially below the baseline trajectory". The window is 13 graded bet-days old
(11-15 → 11-29).

**The literal test passes — and that is the flaw.** Bank went 193.3% → 246.9%
(+27.7%) because one 1-in-24 day is inside the window. Remove 11-19 and the same
window runs 298.5% → 246.9% (**−17.3%**). A tripwire denominated in one bank
number cannot separate "the lever works" from "one jackpot masked four
0%-return days". A replacement should be denominated in equal-weight acca ROI
and drawdown percentile.

The two halves have opposite live evidence:

| lever | live evidence | verdict |
|---|---|---|
| `MIN_LEG_ODDS 1.25` | 1.0–1.4: 81.2% hit vs 75.2% implied, +7.68% ROI (n=69) | **keep** |
| `SATURATED_ACCAS = 5` | ranks 4–5: 1 win in 12, −67%/−100%; harness no-op on 57 days | **revert to `None`** |

I have changed neither constant.

---

## 5. Decisions, in the order they attack the cause

**Now, no new evidence needed:**

1. **Revert the saturation cap** (`SATURATED_ACCAS = 5` → `None`). Removes the
   one lever with a live loss record and no replay support. Keeps the floor.
2. **Park ENH** (`EDGE_FACTORY_ENH_BOARD: '1'` → `'0'`). Stops a lane with no
   demonstrated edge and partial overlap with Main; keeps every receipt and the
   re-entry bar in §2E.
3. **Halve total deployment** (25% → 12.5% of bank per bet-day) *while* the
   selection question is open. This does not fix selection — §2C is explicit
   that it cannot — but it halves the cost of finding out, and the same recorded
   tickets would have ended at 199.8% with a 38.2% max drawdown instead of
   234.1% with 65.4%. The handbook's 15-bet-day deployment review is due; this
   is its input.

**Next, attacks the selection drift itself:**

4. **Narrow admission to the band that pays until the rest re-earns its place.**
   The live data supports 1.0–1.7 (81.2%/65.4% hit vs 75.2%/66.3% implied) and
   rejects 1.7–2.5 (−7.06%). A pre-registered rule of the form "no leg above
   1.70 until the 1.7+ band shows positive ROI at n ≥ 100" directly addresses
   the drift; it also shrinks the slate, so it must be paired with an explicit
   abstain — the handbook already treats `NO BET` as a valid outcome.
5. **Repair the instruments before certifying anything.** Resume committing the
   morning pick pool (writers still run; persistence broke) so the next drift is
   replayable, and either make the CLV second snapshot a genuinely later quote
   or drop the beat-rate from the reports.
6. **Stop certifying levers on tiny cells.** Both the 24-leg model-vs-market
   cell and the 3-differ-day saturation cell inverted at live n. A minimum
   evidence size and a forward-only judgement would have caught both.

---

## 6. Reproduce

```sh
PYTHONPATH=src python3 scripts/audit_lane_drawdown.py                 # both lanes
PYTHONPATH=src python3 scripts/audit_lane_drawdown.py --lane enh      # ENH only
PYTHONPATH=src python3 scripts/audit_lane_drawdown.py --json /tmp/dd.json
PYTHONPATH=src:scripts:tests python3 -m pytest tests/test_audit_lane_drawdown.py -q
```

Read-only: opens the two lane states, the slice ledger and the CLV archive,
prints tables, writes nothing unless `--json`/`--md` is given. The Monte Carlo
is seeded (`seed=7`) and assumes independent accas — optimistic, since live
accas share slates and model error, so real drawdowns are at least as frequent.

---

## 7. What this does not establish

* It does not show Main has no edge. +5.71% ±17.2% is compatible with −11% and
  with +23%.
* It does not prove the drift is *supply* rather than something unmeasured in
  the pipeline. The dated step change, the unchanged code, and the unchanged
  model activation are consistent with the break-week mechanism; they are not a
  controlled experiment.
* It does not show the saturated cap caused the November slide; ranks 1–3 also
  lost. It shows the cap bought 12 live bets, won 1, and cannot be validated.
* It does not attribute ENH's collapse to cohort parity — the lane was already
  negative over its first 13 accas.
* It says nothing about settlement integrity. Every figure comes from committed
  finance as booked; a mis-booked result would be inherited here. Orphaned-leg
  healing is separate and already documented (§24 of the 11-15 diagnostic).
