#!/usr/bin/env python3
"""Read-only drawdown audit for the two real-money lanes (Main and ENH).

Answers "where did the money go" from the frozen finance the engine already
wrote, not from a replay. Nothing here re-selects a card, re-settles a slip or
touches state: it reads the committed lane states, the printed-slip slice
ledger and the CLV snapshot archive, and prints tables.

Why a ledger read instead of the harness: the replay harness needs a morning
pick pool per day, and `localdata/archive/picks_morning/` ends before the
current slump began. A replay over a window with no pools reports
`0 candidate-days`; it cannot see this drawdown at all. The engine ledger is
the only source that covers it.

Sections (all percentages of the 100% capital base unless noted):

  1. lane P&L, peak and drawdown
  2. acca-level and leg-level unit ROI with a 95% interval
  3. era splits
  4. rank-slot attribution (what the saturation cap actually bought)
  5. price-band calibration: realized hit vs market-implied vs stated prob
  6. venue x price cells
  7. model-vs-market disagreement cells
  8. staking counterfactuals on the same real tickets
  9. risk of drawdown at the armed stake (Monte Carlo, seedable)
 10. CLV instrument health (are the two snapshots actually different?)

Usage:
  PYTHONPATH=src python3 scripts/audit_lane_drawdown.py
  PYTHONPATH=src python3 scripts/audit_lane_drawdown.py --lane enh --json /tmp/enh.json
"""
from __future__ import annotations

import argparse
import csv
import gzip
import json
import math
import random
import statistics as st
import unicodedata
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LOCALDATA = ROOT / "localdata"

LANES = {
    "main": LOCALDATA / "auto_tickets_state.json",
    "enh": LOCALDATA / "enhancement_tickets_state.json",
}
SLICE_LEDGER = LOCALDATA / "auto_tickets_slice_ledger.jsonl"
CLV_SNAPSHOTS = LOCALDATA / "clv_snapshots_2026-11.csv.gz"

# Bands are closed-open; the deep band is the one the live floor admits.
PRICE_BANDS = ((1.00, 1.40), (1.40, 1.70), (1.70, 2.50), (2.50, 99.0))


# --------------------------------------------------------------------------
# loading
# --------------------------------------------------------------------------
def load_state(path: Path) -> dict:
    with path.open(encoding="utf-8") as fh:
        return json.load(fh)


def normalize(text: object) -> str:
    """Fixture-name key for joining printed slips to settled legs."""
    raw = unicodedata.normalize("NFKD", str(text or "")).lower()
    kept = "".join(ch for ch in raw if ch.isalnum() or ch.isspace())
    return " ".join(kept.split())


def load_stated_probs(path: Path) -> dict[tuple[str, str], float]:
    """(date, fixture) -> stated probability, from printed-slip ledger rows."""
    out: dict[tuple[str, str], float] = {}
    if not path.exists():
        return out
    with path.open(encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            if row.get("src") != "slip":
                continue
            prob = row.get("prob_stated")
            if prob is None:
                continue
            out[(row.get("date"), normalize(row.get("match")))] = float(prob)
    return out


def settled_accas(history: list[dict]) -> list[dict]:
    out = []
    for day in history:
        for acca in day.get("accas") or []:
            if acca.get("won") is None:
                continue
            out.append(
                {
                    "date": day["date"],
                    "odds": float(acca["odds"]),
                    "won": bool(acca["won"]),
                }
            )
    return out


def settled_legs(history: list[dict], probs: dict[tuple[str, str], float]) -> list[dict]:
    out = []
    for day in history:
        for acca in day.get("accas") or []:
            for leg in acca.get("legs") or []:
                result = leg.get("result")
                if result not in ("win", "loss"):
                    continue
                out.append(
                    {
                        "date": day["date"],
                        "match": leg.get("match"),
                        "pick": str(leg.get("pick") or "").upper(),
                        "odds": float(leg["odds"]),
                        "win": result == "win",
                        "won": result == "win",
                        "prob": probs.get((day["date"], normalize(leg.get("match")))),
                        "acca_odds": float(acca["odds"]),
                        "acca_won": bool(acca["won"]),
                    }
                )
    return out


# --------------------------------------------------------------------------
# statistics
# --------------------------------------------------------------------------
def _won(bet: dict) -> bool:
    """Acca rows carry ``won``; leg rows carry ``win`` and ``won``."""
    return bool(bet["won"] if "won" in bet else bet["win"])


def unit_roi(bets: list[dict]) -> dict:
    """Flat-stake return per bet: (odds-1) on a win, -1 on a loss."""
    if not bets:
        return {"n": 0, "wins": 0, "mean": None, "se": None, "odds": None}
    vals = [(b["odds"] - 1.0) if _won(b) else -1.0 for b in bets]
    n = len(vals)
    mean = st.mean(vals)
    se = st.stdev(vals) / math.sqrt(n) if n > 1 else 0.0
    return {
        "n": n,
        "wins": sum(1 for b in bets if _won(b)),
        "mean": mean,
        "se": se,
        "odds": st.mean(b["odds"] for b in bets),
    }


def hit_table(bets: list[dict]) -> dict:
    """Realized hit rate against the vig-free market-implied rate."""
    if not bets:
        return {"n": 0}
    n = len(bets)
    wins = sum(1 for b in bets if _won(b))
    implied = st.mean(1.0 / b["odds"] for b in bets)
    return {
        "n": n,
        "wins": wins,
        "hit": wins / n,
        "implied": implied,
        "delta": wins / n - implied,
        "roi": unit_roi(bets)["mean"],
    }


def bank_path(history: list[dict]) -> dict:
    closes = [(d["date"], float(d["bank_pct"])) for d in history if d.get("bank_pct") is not None]
    if not closes:
        return {}
    peak_date, peak = max(closes, key=lambda t: t[1])
    last_date, last = closes[-1]
    trough_after = min((v, d) for d, v in closes if d >= peak_date)
    return {
        "first": closes[0][1],
        "peak": peak,
        "peak_date": peak_date,
        "low_after_peak": trough_after[0],
        "low_after_peak_date": trough_after[1],
        "now": last,
        "now_date": last_date,
        "drawdown_from_peak": last / peak - 1.0,
        "bet_days": len(closes),
    }


def slot_table(history: list[dict]) -> list[dict]:
    """Performance by rank slot within the day (slot 1 = first selected acca)."""
    rows = []
    width = max((len(d.get("accas") or []) for d in history), default=0)
    for slot in range(width):
        bets = [
            {"odds": float(d["accas"][slot]["odds"]), "won": bool(d["accas"][slot]["won"])}
            for d in history
            if len(d.get("accas") or []) > slot and slot < len(d["accas"])
        ]
        r = unit_roi(bets)
        if r["n"]:
            r["slot"] = slot + 1
            rows.append(r)
    return rows


def era_table(history: list[dict], eras: list[tuple[str, str, str]]) -> list[dict]:
    out = []
    for label, lo, hi in eras:
        bets = [
            {"odds": float(a["odds"]), "won": bool(a["won"])}
            for d in history
            if lo <= d["date"] <= hi
            for a in (d.get("accas") or [])
            if a.get("won") is not None
        ]
        if not bets:
            continue
        r = unit_roi(bets)
        r["era"] = label
        out.append(r)
    return out


def week_table(history: list[dict]) -> list[dict]:
    """Selection drift by ISO week: hit, equal-weight ROI, prices, and leg mix.

    Equal-weight (one unit per acca) is the selection measure; the recorded
    money is stake-weighted and dominated by whichever day happened to carry
    the largest bank, so the two answer different questions.
    """
    import datetime as _dt

    weeks: dict[tuple[int, int], list[dict]] = {}
    for day in history:
        year, month, dom = (int(part) for part in day["date"].split("-"))
        weeks.setdefault(_dt.date(year, month, dom).isocalendar()[:2], []).append(day)
    rows = []
    for key in sorted(weeks):
        days = weeks[key]
        accas = [a for d in days for a in (d.get("accas") or []) if a.get("won") is not None]
        if not accas:
            continue
        legs = [float(leg["odds"]) for d in days for a in (d.get("accas") or [])
                for leg in (a.get("legs") or []) if leg.get("odds")]
        row = unit_roi([{"odds": float(a["odds"]), "won": bool(a["won"])} for a in accas])
        rows.append({
            "week": f"{key[0]}-W{key[1]:02d}",
            "first": days[0]["date"],
            "last": days[-1]["date"],
            "bet_days": len(days),
            "n": row["n"],
            "hit": row["wins"] / row["n"],
            "roi": row["mean"],
            "odds": row["odds"],
            "legs_over_2": (sum(1 for o in legs if o > 2.0) / len(legs)) if legs else None,
            "bank": float(days[-1].get("bank_pct") or 0.0),
        })
    return rows


def money_vs_equal_weight(history: list[dict], lo: str, hi: str) -> dict:
    """Reconcile per-acca ROI (selection) with ROI on recorded stake (money)."""
    days = [d for d in history if lo <= d["date"] <= hi]
    staked = sum(float(d.get("staked_pct") or 0.0) for d in days)
    returned = sum(float(d.get("returned_pct") or 0.0) for d in days)
    accas = [{"odds": float(a["odds"]), "won": bool(a["won"])}
             for d in days for a in (d.get("accas") or []) if a.get("won") is not None]
    row = unit_roi(accas)
    return {
        "window": f"{lo}..{hi}",
        "bet_days": len(days),
        "accas": row["n"],
        "equal_weight_roi": row["mean"],
        "staked_pct": staked,
        "returned_pct": returned,
        "money_roi": (returned / staked - 1.0) if staked else None,
    }


def band_table(bets: list[dict]) -> list[dict]:
    rows = []
    for lo, hi in PRICE_BANDS:
        cell = [b for b in bets if lo <= b["odds"] < hi]
        if not cell:
            continue
        row = hit_table(cell)
        row["band"] = f"{lo:.1f}-{hi:.1f}" if hi < 90 else f"{lo:.1f}+"
        rows.append(row)
    return rows


def staking_sim(history: list[dict], cap_frac: float | None = None,
                top: int | None = None, base: float = 100.0) -> dict:
    """Replay the SAME recorded tickets under a different stake policy."""
    bank = base
    peak = bank
    mdd = 0.0
    for day in history:
        accas = list(day.get("accas") or [])
        if not accas or not bank:
            continue
        if top is not None:
            accas = accas[:top]
            if not accas:
                continue
        staked = float(day.get("staked_pct") or 0.0)
        frac = staked / bank if bank else 0.0
        if cap_frac is not None:
            frac = min(frac, cap_frac)
        total = frac * bank
        per = total / len(accas)
        returned = sum(per * float(a["odds"]) for a in accas if a.get("won"))
        bank = bank - total + returned
        peak = max(peak, bank)
        mdd = max(mdd, 1.0 - bank / peak)
    return {"final": bank, "max_drawdown": mdd}


def monte_carlo(p: float, deploy: float, odds: float = 2.283, accas: int = 5,
                bet_days: int = 87, trials: int = 20000, seed: int = 7) -> dict:
    """Risk of drawdown at a fixed daily deployment, given a true acca hit rate.

    Independence is assumed and is optimistic: the live accas share slates and
    model error, so real drawdowns are at least this frequent.
    """
    rng = random.Random(seed)
    drawdowns = []
    finals = []
    for _ in range(trials):
        bank = 1.0
        peak = 1.0
        mdd = 0.0
        for _ in range(bet_days):
            total = deploy * bank
            per = total / accas
            returned = 0.0
            for _ in range(accas):
                if rng.random() < p:
                    returned += per * odds
            bank = bank - total + returned
            peak = max(peak, bank)
            mdd = max(mdd, 1.0 - bank / peak)
        drawdowns.append(mdd)
        finals.append(bank)
    drawdowns.sort()
    finals.sort()

    def q(values: list[float], frac: float) -> float:
        return values[int(frac * (len(values) - 1))]

    return {
        "p": p,
        "deploy": deploy,
        "median_final": q(finals, 0.5),
        "p10_final": q(finals, 0.1),
        "median_max_drawdown": q(drawdowns, 0.5),
        "p90_max_drawdown": q(drawdowns, 0.9),
        "p_dd_50": sum(1 for d in drawdowns if d >= 0.50) / len(drawdowns),
        "p_dd_third": sum(1 for d in drawdowns if d >= 1 / 3) / len(drawdowns),
    }


def clv_health(path: Path) -> dict:
    """How often the two 'snapshots' behind a CLV delta are the same quote."""
    if not path.exists():
        return {}
    pairs = {}
    with gzip.open(path, "rt", encoding="utf-8") as fh:
        for row in csv.DictReader(fh):
            pairs.setdefault(row.get("pick_id"), []).append(row)
    identical = 0
    differing = 0
    same_book = 0
    total = 0
    for rows in pairs.values():
        if len(rows) < 2:
            continue
        rows = sorted(rows, key=lambda r: (r.get("captured_at_utc") or "",
                                           r.get("snapshot_label") or ""))
        try:
            first = float(rows[0]["observed_odds"])
            last = float(rows[-1]["observed_odds"])
        except (TypeError, ValueError, KeyError):
            continue
        total += 1
        if abs(last - first) < 1e-9:
            identical += 1
        else:
            differing += 1
        if rows[0].get("odds_provider") == rows[-1].get("odds_provider"):
            same_book += 1
    if not total:
        return {}
    return {
        "pairs": total,
        "identical": identical,
        "identical_share": identical / total,
        "same_provider_share": same_book / total,
        "differing": differing,
    }


# --------------------------------------------------------------------------
# report
# --------------------------------------------------------------------------
def pct(value: float | None) -> str:
    return "     --" if value is None else f"{value:+7.2%}"


def report_lane(name: str, state: dict, probs: dict, eras: list[tuple[str, str, str]],
                mc_rows: list[dict]) -> dict:
    history = state.get("history") or []
    accas = settled_accas(history)
    legs = settled_legs(history, probs)
    path = bank_path(history)
    acca_roi = unit_roi(accas)
    leg_roi = unit_roi(legs)

    print("=" * 78)
    print(f"LANE {name.upper()}")
    print("=" * 78)
    print(
        f"bank {path['now']:.1f}% of base · peak {path['peak']:.1f}% on {path['peak_date']}"
        f" · drawdown from peak {path['drawdown_from_peak']:+.1%}"
        f" · {path['bet_days']} bet-days"
    )
    print(
        f"accas {acca_roi['wins']}W/{acca_roi['n'] - acca_roi['wins']}L"
        f" ({acca_roi['wins'] / acca_roi['n']:.1%} hit)"
        if acca_roi["n"] else "no settled accas"
    )
    if acca_roi["n"]:
        be = st.mean(1.0 / a["odds"] for a in accas)
        t_stat = acca_roi["mean"] / acca_roi["se"] if acca_roi["se"] else 0.0
        print(
            f"  acca unit ROI {pct(acca_roi['mean'])} ±{1.96 * acca_roi['se']:.1%} (95%)"
            f" · avg odds {acca_roi['odds']:.3f} · collected hit {acca_roi['wins'] / acca_roi['n']:.1%}"
            f" vs {be:.1%} needed at these prices · t={t_stat:+.2f}"
        )
    if leg_roi["n"]:
        leg_hit = hit_table(legs)
        print(
            f"  leg  unit ROI {pct(leg_roi['mean'])} ±{1.96 * leg_roi['se']:.1%} (95%)"
            f" · n={leg_roi['n']} · hit {leg_hit['hit']:.1%} vs implied {leg_hit['implied']:.1%}"
            f" · avg odds {leg_roi['odds']:.3f}"
        )

    day_nets = sorted(
        ((float(d.get("returned_pct") or 0.0) - float(d.get("staked_pct") or 0.0), d["date"])
         for d in history),
        reverse=True,
    )
    if day_nets:
        print("\n-- day concentration (net, percent of capital) " + "-" * 29)
        for net, day in day_nets[:3]:
            print(f"   best  {day}  {net:+8.1f}")
        for net, day in day_nets[-3:]:
            print(f"   worst {day}  {net:+8.1f}")
        top = day_nets[0][0]
        total = sum(n for n, _ in day_nets)
        if total:
            print(f"   best day alone is {top / abs(total):.0%} of the net day-sum"
                  f" ({total:+.1f} of capital)")

    print("\n-- era splits (accas) " + "-" * 55)
    print(f"{'era':18s} {'n':>4s} {'hit':>7s} {'unitROI':>9s} {'±95%':>7s} {'avgodds':>8s}")
    for row in era_table(history, eras):
        print(
            f"{row['era']:18s} {row['n']:4d} {row['wins'] / row['n']:7.1%}"
            f" {pct(row['mean'])} {1.96 * row['se']:7.1%} {row['odds']:8.2f}"
        )

    print("\n-- selection drift by week (accas + settled legs) " + "-" * 27)
    print(f"{'week':10s} {'days':>4s} {'accas':>5s} {'hit':>7s} {'eqROI':>8s}"
          f" {'avgodds':>7s} {'legs>2.0':>8s} {'bank':>8s}")
    for row in week_table(history):
        share = "      --" if row["legs_over_2"] is None else f"{row['legs_over_2']:8.1%}"
        print(f"{row['week']:10s} {row['bet_days']:4d} {row['n']:5d} {row['hit']:7.1%}"
              f" {pct(row['roi'])} {row['odds']:7.2f} {share} {row['bank']:8.1f}")

    print("\n-- selection vs money (equal-weight acca ROI vs recorded stake) " + "-" * 16)
    for label, lo, hi in (("full history", "2026-01-01", "2026-12-31"),
                          ("post-ship", "2026-11-15", "2026-12-31")):
        row = money_vs_equal_weight(history, lo, hi)
        if not row["accas"]:
            continue
        print(f"{label:14s} accas {row['accas']:3d} · equal-weight ROI {pct(row['equal_weight_roi'])}"
              f" · money ROI {pct(row['money_roi'])} on {row['staked_pct']:.0f}% staked")

    print("\n-- rank-slot attribution (accas) " + "-" * 45)
    print(f"{'slot':6s} {'n':>4s} {'hit':>7s} {'unitROI':>9s} {'±95%':>7s} {'avgodds':>8s}")
    for row in slot_table(history):
        print(
            f"{row['slot']:<6d} {row['n']:4d} {row['wins'] / row['n']:7.1%}"
            f" {pct(row['mean'])} {1.96 * row['se']:7.1%} {row['odds']:8.2f}"
        )

    if legs:
        print("\n-- price-band calibration (legs) " + "-" * 47)
        print(f"{'band':10s} {'n':>4s} {'hit':>7s} {'implied':>8s} {'delta':>7s} {'ROI':>9s}")
        for row in band_table(legs):
            print(
                f"{row['band']:10s} {row['n']:4d} {row['hit']:7.1%} {row['implied']:8.1%}"
                f" {row['delta']:+7.1%} {pct(row['roi'])}"
            )

        print("\n-- venue x price (legs) " + "-" * 53)
        print(f"{'cell':16s} {'n':>4s} {'hit':>7s} {'implied':>8s} {'delta':>7s} {'ROI':>9s}")
        for venue in ("HOME", "AWAY"):
            for lo, hi in PRICE_BANDS:
                cell = [b for b in legs if b["pick"] == venue and lo <= b["odds"] < hi]
                row = hit_table(cell)
                if not row["n"]:
                    continue
                label = f"{venue} {lo:.1f}-{hi:.1f}" if hi < 90 else f"{venue} {lo:.1f}+"
                print(
                    f"{label:16s} {row['n']:4d} {row['hit']:7.1%} {row['implied']:8.1%}"
                    f" {row['delta']:+7.1%} {pct(row['roi'])}"
                )

        with_prob = [b for b in legs if b["prob"] is not None]
        if with_prob:
            print("\n-- stated probability vs realized " + "-" * 42)
            print(f"{'stated':10s} {'n':>4s} {'hit':>7s} {'stated':>8s} {'delta':>7s} {'ROI':>9s}")
            for lo, hi, label in ((0.0, 0.60, "<60%"), (0.60, 0.70, "60-69%"),
                                  (0.70, 1.01, "70%+")):
                cell = [b for b in with_prob if lo <= b["prob"] < hi]
                row = hit_table(cell)
                if not row["n"]:
                    continue
                stated = st.mean(b["prob"] for b in cell)
                print(
                    f"{label:10s} {row['n']:4d} {row['hit']:7.1%} {stated:8.1%}"
                    f" {row['hit'] - stated:+7.1%} {pct(row['roi'])}"
                )

            print("\n-- model-minus-market disagreement (legs) " + "-" * 33)
            print(f"{'cell':20s} {'n':>4s} {'hit':>7s} {'ROI':>9s}")
            for lo, hi, label in ((0.05, 9.0, "model >= mkt+5pp"),
                                  (-0.05, 0.05, "within 5pp"),
                                  (-9.0, -0.05, "model <= mkt-5pp")):
                cell = [b for b in with_prob if lo <= b["prob"] - 1.0 / b["odds"] < hi]
                row = hit_table(cell)
                if not row["n"]:
                    continue
                print(f"{label:20s} {row['n']:4d} {row['hit']:7.1%} {pct(row['roi'])}")

    print("\n-- staking counterfactual, same recorded tickets " + "-" * 28)
    print(f"{'policy':34s} {'final':>9s} {'maxDD':>7s}")
    policies = [
        ("actual (recorded stakes)", {}),
        ("cap 12.5% of bank / bet-day", {"cap_frac": 0.125}),
        ("cap 6.25% of bank / bet-day", {"cap_frac": 0.0625}),
        ("top-2 accas only, actual stakes", {"top": 2}),
        ("top-2 only + cap 12.5%", {"top": 2, "cap_frac": 0.125}),
    ]
    sims = {}
    for label, kwargs in policies:
        res = staking_sim(history, **kwargs)
        sims[label] = res
        print(f"{label:34s} {res['final']:8.1f}% {res['max_drawdown']:7.1%}")

    print("\n-- risk of drawdown at the armed deployment (Monte Carlo) " + "-" * 18)
    print(f"{'true p':>7s} {'deploy':>7s} {'medFinal':>9s} {'p10':>7s}"
          f" {'medDD':>7s} {'p90DD':>7s} {'P(DD>=1/3)':>11s}")
    mc = []
    for row in mc_rows:
        res = monte_carlo(row["p"], row["deploy"], bet_days=max(len(history), 1))
        res["label"] = row["label"]
        mc.append(res)
        print(
            f"{res['p']:7.2f} {res['deploy']:7.3f} {res['median_final']:9.2f}"
            f" {res['p10_final']:7.2f} {res['median_max_drawdown']:7.0%}"
            f" {res['p90_max_drawdown']:7.0%} {res['p_dd_third']:11.1%}"
        )

    return {
        "lane": name,
        "path": path,
        "acca_roi": acca_roi,
        "leg_roi": leg_roi,
        "eras": era_table(history, eras),
        "weeks": week_table(history),
        "slots": slot_table(history),
        "bands": band_table(legs),
        "staking": sims,
        "monte_carlo": mc,
    }


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--lane", choices=("main", "enh", "both"), default="both")
    ap.add_argument("--json", metavar="PATH", help="write the report as JSON here")
    ap.add_argument("--md", metavar="PATH", help="write the CLV snapshot health note here")
    args = ap.parse_args()

    probs = load_stated_probs(SLICE_LEDGER)
    eras = [
        ("to 11-08", "2026-08-01", "2026-11-08"),
        ("11-09..11-14", "2026-11-09", "2026-11-14"),
        ("11-15..11-30", "2026-11-15", "2026-11-30"),
    ]
    mc_rows = [
        {"p": 0.49, "deploy": 0.250, "label": "lower-CI edge at armed stake"},
        {"p": 0.51, "deploy": 0.250, "label": "measured edge at armed stake"},
        {"p": 0.51, "deploy": 0.125, "label": "measured edge, half stake"},
        {"p": 0.45, "deploy": 0.250, "label": "ENH measured edge at armed stake"},
    ]

    out = []
    lanes = ("main", "enh") if args.lane == "both" else (args.lane,)
    for name in lanes:
        state = load_state(LANES[name])
        out.append(report_lane(name, state, probs, eras, mc_rows))

    print("\n" + "=" * 78)
    print("CLV INSTRUMENT HEALTH (are the two snapshots a real price move?)")
    print("=" * 78)
    health = clv_health(CLV_SNAPSHOTS)
    if health:
        print(
            f"pairs {health['pairs']} · identical quotes {health['identical']}"
            f" ({health['identical_share']:.1%}) · same provider {health['same_provider_share']:.1%}"
            f" · differing {health['differing']}"
        )
        print("A beat-rate computed over mostly-identical quotes is not closing-line value.")
    else:
        print("no CLV snapshot archive found")

    if args.json:
        Path(args.json).write_text(json.dumps({"lanes": out, "clv": health}, indent=2),
                                   encoding="utf-8")
        print(f"\nwrote {args.json}")
    if args.md:
        lines = ["# CLV instrument health", ""]
        lines.append(f"- snapshot pairs: {health.get('pairs', 0)}")
        lines.append(f"- identical quotes: {health.get('identical', 0)}"
                     f" ({health.get('identical_share', 0):.1%})")
        lines.append(f"- same provider both ends: {health.get('same_provider_share', 0):.1%}")
        Path(args.md).write_text("\n".join(lines) + "\n", encoding="utf-8")
        print(f"wrote {args.md}")


if __name__ == "__main__":
    main()
