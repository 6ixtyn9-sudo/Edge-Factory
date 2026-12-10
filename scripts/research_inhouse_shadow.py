#!/usr/bin/env python3
"""RESEARCH-ONLY in-house predictor shadow evaluation (no serving connection).

Task: start an independent prediction model from retained settled results and
the existing no-lookahead features in ``edgefactory.form_intel``. This script

  * builds strictly pre-kickoff features (form_intel enforces "matches dated
    strictly before the fixture"; the archive is read-only),
  * uses actual settled FT outcomes as labels only,
  * enforces chronological, exclusive splits (train -> calibration -> test),
  * fits a multinomial logistic model on those features, calibrates it with a
    single temperature fitted on the calibration segment (monotone, ranking-
    preserving, leakage-safe), and compares against the same model fitted
    without the H2H features (isolates the H2H contribution),
  * reports multiclass Brier, log loss, argmax accuracy, a reliability table,
    coverage and - only where a committed BetExplorer average 1X2 price exists
    - a flat-stake research ROI that is explicitly NOT execution-safe ROI
    (docs/operator/RESEARCH.md: historical donor-price ROI is not execution
    ROI; newly selected rows must pass the existing live quote gates).

It writes nothing inside the repository, never touches the registry, picks,
stakes or finance, and is not an activation or promotion of anything.
"""
from __future__ import annotations

import csv
import gzip
import json
import sys
from bisect import bisect_left
from collections import defaultdict
from datetime import date
from pathlib import Path

import numpy as np

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))
from edgefactory.form_intel import _pair_matches, load_archive

OUT = Path("/tmp/edgefactory_audit")
OUT.mkdir(parents=True, exist_ok=True)

TRAIN_END = "2026-04-30"   # inclusive
CAL_END = "2026-05-31"     # inclusive; temperature fitted here only
TEST_START = "2026-06-01"  # informational; test = everything after CAL_END

CLASSES = ("home", "draw", "away")
FEATURES = (
    "home_ppg", "away_ppg", "home_gf_rate", "away_gf_rate",
    "home_ga_rate", "away_ga_rate", "home_win_rate", "away_win_rate",
    "h2h_n", "h2h_home_share",
)
WINDOW = 10


def outcome(hs: int, gs: int) -> str:
    return "home" if hs > gs else ("draw" if hs == gs else "away")


class LeanForm:
    """Semantics-preserving cache over ResultsArchive.team_rows/prior_rows.

    team_form recomputes the collapsed team history and its date index on every
    call, which is quadratic over a 147k-row season. Here the collapsed rows,
    their date index and each row's oriented keys are computed once per team/row
    and reused; prior_rows is then a bisect, and the last-window loop touches
    only ints. The rows handed out are the same objects team_form would see,
    so the no-lookahead guarantee (strictly-before ``as_of``) is inherited
    unchanged from the archive.
    """

    def __init__(self, archive):
        self._key = archive._key
        self._teams = {}
        for key in list(archive.by_team):
            collapsed = archive.team_rows(key)
            self._teams[key] = (
                collapsed,
                [r["date"] for r in collapsed],
            )
        self._row_keys = {}
        self._pair_cache = {}
        self._archive = archive

    def row_keys(self, row):
        rid = id(row)
        got = self._row_keys.get(rid)
        if got is None:
            got = (self._key(row["home"]), self._key(row["away"]))
            self._row_keys[rid] = got
        return got

    def prior(self, team: str, as_of: str) -> list[dict]:
        rows, days = self._teams[self._key(team)]
        return rows[:bisect_left(days, as_of)]

    def pair(self, home: str, away: str, as_of: str) -> list[dict]:
        archive = self._archive
        hk, ak = self._key(home), self._key(away)
        cache_key = (hk, ak, home, away)
        rows = self._pair_cache.get(cache_key)
        if rows is None:
            rows = [r for r in archive.by_pair.get(tuple(sorted((hk, ak))), [])
                    if _pair_matches(r, hk, ak, home, away, key_of=self._key)]
            self._pair_cache[cache_key] = rows
        days = [r["date"] for r in rows]
        return rows[:bisect_left(days, as_of)]

    def form_stats(self, team: str, as_of: str, window: int = WINDOW) -> dict | None:
        prior = self.prior(team, as_of)[-window:]
        n = len(prior)
        if n < 5:  # MIN_HISTORY - identical gate to team_form.insufficient_history
            return None
        key = self._key(team)
        wins = draws = gf = ga = 0
        for row in prior:
            hk_row, _ak_row = self.row_keys(row)
            scored = int(row["hs"]) if hk_row == key else int(row["gs"])
            conceded = int(row["gs"]) if hk_row == key else int(row["hs"])
            gf += scored
            ga += conceded
            if scored > conceded:
                wins += 1
            elif scored == conceded:
                draws += 1
        pts = wins * 3 + draws
        return {"n": n, "wins": wins, "draws": draws,
                "ppg": pts / n, "gf_rate": gf / n, "ga_rate": ga / n,
                "win_rate": wins / n}


def fixture_features(lean: LeanForm, archive, row: dict) -> dict | None:
    """Strictly pre-fixture features; None when either side lacks history."""
    as_of = row["date"]
    home = lean.form_stats(row["home"], as_of)
    away = lean.form_stats(row["away"], as_of)
    if home is None or away is None:
        return None
    pair = lean.pair(row["home"], row["away"], as_of)
    hk = lean._key(row["home"])
    h2h_home = 0
    for prior in pair:
        ph = lean._key(prior["home"])
        # Orient the historical meeting to today's home side before scoring it.
        scored, conceded = ((prior["hs"], prior["gs"]) if ph == hk
                            else (prior["gs"], prior["hs"]))
        if scored > conceded:
            h2h_home += 1
    feats = {
        "home_ppg": home["ppg"], "away_ppg": away["ppg"],
        "home_gf_rate": home["gf_rate"], "away_gf_rate": away["gf_rate"],
        "home_ga_rate": home["ga_rate"], "away_ga_rate": away["ga_rate"],
        "home_win_rate": home["win_rate"], "away_win_rate": away["win_rate"],
        "h2h_n": len(pair),
        "h2h_home_share": (h2h_home / len(pair)) if pair else 0.5,
    }
    return {k: (0.0 if feats[k] is None else float(feats[k])) for k in FEATURES}


def load_event_ids() -> dict[tuple[str, str, str], str]:
    """(date, home, away) -> BetExplorer event_id from the committed results CSVs.

    ResultsArchive rows intentionally keep only identity/score fields, so the
    price join is rebuilt here from the same committed files.
    """
    index: dict[tuple[str, str, str], str] = {}
    for path in sorted((REPO / "localdata").glob("betexplorer_results_*.csv.gz")):
        with gzip.open(path, "rt") as f:
            for r in csv.DictReader(f):
                eid = (r.get("event_id") or "").strip()
                if eid:
                    index[(r["date"], r["home"], r["away"])] = eid
    return index


def load_price_index() -> dict[str, tuple[float, float, float]]:
    """event_id -> (odd1, oddx, odd2) committed BetExplorer average 1X2 prices."""
    index: dict[str, tuple[float, float, float]] = {}
    for path in sorted((REPO / "localdata").glob("betexplorer_odds_*.csv.gz")):
        with gzip.open(path, "rt") as f:
            for r in csv.DictReader(f):
                try:
                    triple = tuple(float(r[k]) for k in ("odd1", "oddx", "odd2"))
                except (TypeError, ValueError):
                    continue
                if all(p > 1.0 for p in triple):
                    index[r["event_id"]] = triple
    return index


def softmax(z: np.ndarray) -> np.ndarray:
    e = np.exp(z - z.max(axis=1, keepdims=True))
    return e / e.sum(axis=1, keepdims=True)


def nll_at(temperature: float, z: np.ndarray, y: np.ndarray) -> float:
    p = softmax(z / temperature)
    return float(-np.mean(np.log(np.clip(p[np.arange(len(y)), y], 1e-15, 1.0))))


def fit_temperature(z: np.ndarray, y: np.ndarray) -> float:
    """Minimize NLL over T on [0.05, 20]: coarse log-scan then golden refine."""
    grid = [0.05 * (20 / 0.05) ** (i / 79) for i in range(80)]
    scores = [nll_at(t, z, y) for t in grid]
    i_best = min(range(len(grid)), key=lambda i: scores[i])
    lo = grid[max(0, i_best - 1)]
    hi = grid[min(len(grid) - 1, i_best + 1)]
    for _ in range(60):
        m1, m2 = lo + (hi - lo) / 3, hi - (hi - lo) / 3
        if nll_at(m1, z, y) < nll_at(m2, z, y):
            hi = m2
        else:
            lo = m1
    return (lo + hi) / 2


def main() -> None:
    from sklearn.linear_model import LogisticRegression
    from sklearn.pipeline import make_pipeline
    from sklearn.preprocessing import StandardScaler

    print("=== RESEARCH-ONLY shadow evaluation - not connected to serving ===")
    archive = load_archive(REPO / "localdata")
    lean = LeanForm(archive)
    prices = load_price_index()
    event_ids = load_event_ids()
    print(f"archive rows: {len(archive.rows)}; priced fixtures indexed: {len(prices)}")

    seen: set = set()
    segments: dict[str, list] = {"train": [], "cal": [], "test": []}
    skipped_thin = 0
    featured = 0
    for row in sorted(archive.rows, key=lambda r: (r["date"], r["home"], r["away"])):
        if (row["date"], row["home"], row["away"]) in seen:
            continue
        seen.add((row["date"], row["home"], row["away"]))
        try:
            hs, gs = int(row["hs"]), int(row["gs"])
        except (TypeError, ValueError):
            continue
        feats = fixture_features(lean, archive, row)
        if feats is None:
            skipped_thin += 1
            continue
        day = row["date"]
        seg = "train" if day <= TRAIN_END else ("cal" if day <= CAL_END else "test")
        segments[seg].append((day, feats, outcome(hs, gs),
                              event_ids.get((day, row["home"], row["away"]))))
        featured += 1
        if featured % 20000 == 0:
            print(f"  ... {featured} fixtures featured", flush=True)

    counts = {name: len(rows) for name, rows in segments.items()}
    print(f"covered fixtures by segment: {counts} "
          f"(skipped insufficient_history: {skipped_thin})")
    if not all(segments.values()):
        print("FATAL: a segment is empty; aborting evaluation", file=sys.stderr)
        sys.exit(1)

    def mat(seg_rows):
        X = np.array([[f[k] for k in FEATURES] for _, f, _, _ in seg_rows])
        y = np.array([CLASSES.index(o) for _, _, o, _ in seg_rows])
        return X, y

    X_tr, y_tr = mat(segments["train"])
    X_cal, y_cal = mat(segments["cal"])
    X_te, y_te = mat(segments["test"])

    def fitted(cols):
        pipe = make_pipeline(StandardScaler(), LogisticRegression(max_iter=2000))
        pipe.fit(X_tr[:, cols], y_tr)
        t = fit_temperature(pipe.decision_function(X_cal[:, cols]), y_cal)
        return pipe, t

    model, temperature = fitted(range(len(FEATURES)))
    h2h_cols = [i for i, k in enumerate(FEATURES) if k.startswith("h2h")]
    form_cols = [i for i in range(len(FEATURES)) if i not in h2h_cols]
    baseline, t_base = fitted(form_cols)
    print(f"calibration temperature (cal segment only): model T={temperature:.3f}, "
          f"no-h2h baseline T={t_base:.3f}")

    P = softmax(model.decision_function(X_te) / temperature)
    Pb = softmax(baseline.decision_function(X_te[:, form_cols]) / t_base)

    def evaluate(Pm):
        n = len(y_te)
        onehot = np.eye(len(CLASSES))[y_te]
        brier_mc = float(np.mean(np.sum((Pm - onehot) ** 2, axis=1)))
        ll = float(-np.mean(np.log(np.clip(Pm[np.arange(n), y_te], 1e-15, 1.0))))
        acc = float(np.mean(Pm.argmax(axis=1) == y_te))
        buckets: dict[int, list] = defaultdict(lambda: [0.0, 0, 0])
        for prow, yrow in zip(Pm, y_te):
            k = min(int(prow.max() * 10), 9)
            b = buckets[k]
            b[0] += float(prow.max())
            b[1] += 1
            b[2] += int(prow.argmax() == yrow)
        reliability = [
            {"bucket": f"{k / 10:.1f}-{(k + 1) / 10:.1f}", "n": b[1],
             "mean_predicted": round(b[0] / b[1], 4),
             "empirical": round(b[2] / b[1], 4)}
            for k, b in sorted(buckets.items()) if b[1]
        ]
        class_counts = {CLASSES[i]: int((y_te == i).sum()) for i in range(len(CLASSES))}
        return {"n": n, "label_mix": class_counts,
                "brier_multiclass": round(brier_mc, 4), "log_loss": round(ll, 4),
                "argmax_accuracy": round(acc, 4), "reliability": reliability}

    def research_roi(Pm, seg_rows):
        bets = []
        for i, (_day, _f, _o, event_id) in enumerate(seg_rows):
            if event_id is None or event_id not in prices:
                continue
            side = int(Pm[i].argmax())
            bets.append((prices[event_id][side], 1 if int(y_te[i]) == side else 0))
        if not bets:
            return {"n_bets": 0, "roi": None,
                    "note": "no committed BetExplorer price joined the test segment"}
        ret = sum((p - 1.0) if w else -1.0 for p, w in bets) / len(bets)
        return {"n_bets": len(bets),
                "hit_rate": round(sum(w for _, w in bets) / len(bets), 4),
                "roi_flat_stake": round(ret, 4),
                "note": "RESEARCH-ONLY: BetExplorer family AVERAGE price, historical; "
                        "not execution-safe ROI (RESEARCH.md)"}

    results = {
        "generated": date.today().isoformat(),
        "mode": "research-only shadow; no registry/serving/finance contact",
        "splits": {"train_through": TRAIN_END, "calibration_through": CAL_END,
                   "test_from": TEST_START, "counts": counts,
                   "skipped_insufficient_history": skipped_thin},
        "temperature": round(temperature, 4),
        "model": evaluate(P),
        "baseline_no_h2h": evaluate(Pb),
        "research_roi_shadow": research_roi(P, segments["test"]),
        "leakage_guarantees": "features use only matches strictly before the "
                              "fixture date (form_intel prior_rows); splits "
                              "chronological and exclusive; temperature fitted "
                              "on the calibration segment only",
    }
    out = OUT / "shadow_model_eval.json"
    out.write_text(json.dumps(results, indent=2))
    print(json.dumps({k: results[k] for k in ("splits", "temperature", "model",
                                              "baseline_no_h2h", "research_roi_shadow")},
                     indent=2))
    print(f"wrote {out}")


if __name__ == "__main__":
    main()
