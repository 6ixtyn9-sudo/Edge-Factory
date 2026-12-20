#!/usr/bin/env python3
"""Walk-forward re-mining of retained non-Forebet sources and markets.

The existing daily entry point now scans explicit current electorates, singles,
unanimity, strict-majority and disagreement-follow strategies. It writes the
existing research report; a statistical pass alone never serves. New recipes
enter shadow probation (status=shadow) and are promoted to certified only
from untouched forward legs; the retro sliding window is selection
statistics, not forward proof. Legacy helpers remain for frozen model
protection and historical receipts, not as the current default mining
electorate.

    python3 scripts/mine_consensus.py --as-of 2026-10-19 --split 2026-09-21
"""
from __future__ import annotations

import argparse
import json
import os
import math
import zlib
from collections import Counter, defaultdict
from datetime import date, timedelta
from itertools import combinations
import subprocess
import sys
import numpy as np
import pandas as pd
from pathlib import Path
from sklearn.linear_model import LogisticRegression

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

import duckdb  # noqa: E402

from edgefactory.assay import roi_stderr, weighted_consensus_score, wilson_lb  # noqa: E402
from edgefactory.identity import source_team_key
from edgefactory.market_registry import get_bettable_markets
from edgefactory.entities import classify_competition  # noqa: E402
from edgefactory.config import GATES  # noqa: E402
from edgefactory.fade import (  # noqa: E402
    FADE_VIEW, fade_edge_metadata, ml_fade_settled_sql,
)
from edgefactory.phase5_registry_guard import (  # noqa: E402
    inspect_operational_registry,
    preserve_live_ml_payload,
)
from edgefactory.ml_fade_research import model_key  # noqa: E402

DB = ROOT / "localdata" / "warehouse.duckdb"
OUT = ROOT / "localdata" / "edges_consensus.json"
RESEARCH_OUT = ROOT / "localdata" / "edges_consensus_research.json"
ML_PREDS_PATH = ROOT / "localdata" / "ml_meta_predictions.csv.gz"
ML_RESEARCH_PREDS_PATH = ROOT / "localdata" / "ml_meta_predictions_research.csv.gz"
ACTIVATION_ROOT = ROOT / "localdata" / "phase5_activation"

# Cold-cache guard: certification must never silently run on a warehouse with
# insufficient PRE-SPLIT settled history (the L9 cold-cache trap). The file may
# exist (or be a fresh build) while the settled tables are nearly empty — the
# old code only checked DB.exists(), so a cold cache certified nothing and the
# write_registry regression guard then PRESERVED stale edges as if re-validated.
MIN_PRE_SPLIT_SETTLED = 500   # well above min_n_train (340); trains on this

# Certification window (Fix #1, 2026-12): the sliding validation window was
# 28 days - only ~120-170 priced legs at the observed volume - so every gate
# verdict rode a small sample and contracts churned in and out of
# certification on sampling noise (2026-12: certified fleet collapsed
# 11 -> 2 while 73 demoted contracts still passed every gate on stored
# stats). Doubling the window roughly doubles n behind each verdict - cutting
# sampling error ~30% (1/sqrt(2)) - with every threshold unchanged. The
# recent-stats decay bench stays the fast demotion layer; this only slows the
# revalidation layer's reaction to brand-new decay.
DEFAULT_VALIDATION_WINDOW_DAYS = 56


def _count_pre_split_settled(con, view: str, split: str) -> int:
    try:
        n = con.sql(
            f"SELECT count(*) FROM {view} WHERE date < CAST('{split}' AS DATE)"
        ).fetchone()[0]
        return int(n or 0)
    except Exception:
        return -1


def _cold_cache_check(con, split: str) -> bool:
    """Return True if the cache is too cold to certify; prints loudly."""
    tables = [
        ("forebet_settled", "forebet"),
        ("zulubet_settled", "zulubet"),
        ("statarea_settled", "statarea"),
        ("scoutingstats_settled", "scoutingstats"),
        ("vitibet_settled", "vitibet"),
    ]
    cold = False
    for view, name in tables:
        if not _table_exists(con, view):
            continue
        n = _count_pre_split_settled(con, view, split)
        if n < 0:
            continue
        if n < MIN_PRE_SPLIT_SETTLED:
            cold = True
            print(f"⚠️  COLD-CACHE: {name} settled pre-split rows = {n} "
                  f"(< {MIN_PRE_SPLIT_SETTLED}) — cannot certify on this cache.")
    return cold


def _count_certified(edges: list[dict]) -> int:
    return sum(1 for e in edges if e.get("status") == "certified")


def _existing_certified_count() -> int:
    """Count certified edges already present in OUT, or 0 if missing/invalid."""
    if not OUT.exists():
        return 0
    try:
        data = json.loads(OUT.read_text())
        return _count_certified(data.get("edges", []))
    except Exception:
        return 0


def _atomic_registry_write(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    with temporary.open("w", encoding="utf-8") as handle:
        json.dump(payload, handle, indent=2, sort_keys=True)
        handle.write("\n")
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, path)


def _score_live_model(df, live_model: object) -> list[float] | None:
    """Score the warehouse rows with the model currently in the live registry.

    The fresh training fit is research-only for decay purposes; decay and
    bench monitoring must use predictions from the current live scorer.

    The incumbent is scored on ITS OWN feature contract, never the
    candidate's: retraining the candidate (e.g. dropping the leaking
    ht_diff/ht_total features) must not silently stop the incumbent
    prediction export and send the decay monitor fail-closed on every ML
    edge. The live payload's own feature_cols drive the matrix, and the
    columns must exist on the frame (they are still computed even when the
    candidate no longer trains on them).
    """
    if not isinstance(live_model, dict):
        return None
    live_cols = live_model.get("feature_cols")
    if not isinstance(live_cols, list) or not live_cols:
        return None
    if any(col not in df.columns for col in live_cols):
        return None
    try:
        coefficients = np.asarray(live_model.get("coef"), dtype=float)
        matrix = df[live_cols].to_numpy(dtype=float)
        intercept = float(live_model["intercept"])
        if coefficients.ndim != 1 or coefficients.shape[0] != matrix.shape[1]:
            return None
        logits = matrix @ coefficients + intercept
        if not np.isfinite(logits).all():
            return None
        probabilities = 1.0 / (1.0 + np.exp(-np.clip(logits, -700.0, 700.0)))
        if not np.isfinite(probabilities).all():
            return None
        return probabilities.tolist()
    except (KeyError, TypeError, ValueError, OverflowError):
        return None


def write_registry(payload: dict) -> bool:
    """Write research output separately and merge only safe operational edges.

    The legacy fit still runs unchanged for diagnostics, and its full candidate
    payload is written to ``edges_consensus_research.json``. The operational
    registry accepts the newly mined non-ML edges while carrying forward the
    *current* model and ML rule entries byte-for-value. It never copies the
    Phase 5 baseline over a mismatch, nor adopts a new legacy model/cut set.

    A missing or unreadable live registry is not reconstructed from the
    candidate or baseline: the write is refused so a missing incumbent or
    existing bench cannot be silently cleared. The existing cold-cache
    regression-to-zero guard remains in force.

    Returns True if the safe operational registry was written, False if it was
    kept unchanged.
    """
    try:
        _atomic_registry_write(RESEARCH_OUT, payload)
        print(f"\nlegacy candidate kept research-only -> {RESEARCH_OUT}")
    except Exception as exc:  # research output must not disrupt the safe path
        print(f"WARNING: could not persist separate legacy research payload ({type(exc).__name__})")

    new_certified = _count_certified(payload.get("edges", []))
    existing_certified = _existing_certified_count()

    if new_certified == 0 and existing_certified > 0:
        print(
            "\n⚠️  REGRESSION GUARD: this run certified 0 edges, but the existing "
            f"registry already holds {existing_certified} certified edge(s)."
        )
        print("    Keeping the existing registry to avoid clobbering certified edges.")
        print(f"    Preserved file: {OUT}")
        return False

    if not OUT.exists():
        print(
            f"\nPHASE5_REGISTRY_GUARD blocked operational write: live registry is missing; "
            f"candidate model/cuts remain research-only ({RESEARCH_OUT})."
        )
        return False
    try:
        current = json.loads(OUT.read_text(encoding="utf-8"))
        if not isinstance(current, dict) or not isinstance(current.get("edges"), list):
            raise ValueError("live registry must contain an edge list")
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
        print(
            f"\nPHASE5_REGISTRY_GUARD blocked operational write: live registry unreadable "
            f"({type(exc).__name__}); candidate remains research-only."
        )
        return False

    safe_payload, merge = preserve_live_ml_payload(payload, current)
    guard = inspect_operational_registry(current, ACTIVATION_ROOT)
    if guard["ok"]:
        print(
            "PHASE5_REGISTRY_GUARD incumbent verified; "
            f"preserving model_key={merge['preserved_model_key']} and "
            f"{merge['preserved_ml_edge_count']} current ML edge(s)."
        )
    else:
        print(
            "PHASE5_REGISTRY_GUARD BASELINE MISMATCH; no model/cut repair or adoption. "
            "The current ML payload is preserved verbatim, ML scoring remains blocked, "
            f"and unrelated non-ML edges may update. reason={guard['reason']}"
        )

    _atomic_registry_write(OUT, safe_payload)
    print(
        f"\nwritten -> {OUT} (candidate_certified={new_certified}; "
        f"operational_non_ml={merge['accepted_non_ml_edge_count']}; "
        f"preserved_ml={merge['preserved_ml_edge_count']})"
    )
    return True


def _table_exists(con, name: str) -> bool:
    try:
        con.execute(f"SELECT 1 FROM {name} LIMIT 0")
        return True
    except Exception:
        return False


def _table_columns(con, name: str) -> set[str]:
    try:
        return {str(row[1]) for row in con.execute(f"PRAGMA table_info('{name}')").fetchall()}
    except Exception:
        return set()


def get_scale(con, view):
    try:
        max_p = con.sql(f"SELECT max(p1) FROM {view}").fetchone()[0]
        if max_p is not None and float(max_p) > 1.5:
            return 100.0
        return 1.0
    except Exception:
        return 1.0

def stats(con, view, where, split, period):
    cmp = "<" if period == "train" else ">="
    q = f"""
        SELECT count(*) n,
               sum(CASE WHEN pick = outcome THEN 1 ELSE 0 END) wins,
               avg(pick_odds) avg_odds,
               sum(CASE WHEN pick_odds IS NOT NULL THEN
                     CASE WHEN pick = outcome THEN pick_odds - 1 ELSE -1 END
                   ELSE 0 END) pnl,
               sum(CASE WHEN pick_odds IS NOT NULL THEN 1 ELSE 0 END) n_priced
        FROM {view} WHERE ({where}) AND date {cmp} '{split}'
    """
    n, wins, avg_odds, pnl, n_priced = con.sql(q).fetchone()
    n, wins = int(n or 0), int(wins or 0)
    hit = wins / n if n else 0.0
    roi = (pnl / n_priced) if n_priced else None
    return {
        "n": n, "wins": wins, "hit": round(hit, 4),
        "wilson_lb": round(wilson_lb(wins, n), 4),
        "avg_odds": round(avg_odds, 3) if avg_odds else None,
        "roi": round(roi, 4) if roi is not None else None,
        "n_priced": int(n_priced or 0),
    }


def evaluate(con, name, view, where, split, market="1x2"):
    tr = stats(con, view, where, split, "train")
    va = stats(con, view, where, split, "valid")
    certified = (
        tr["n"] >= GATES.min_n_train
        and va["n"] >= GATES.min_n_valid
        and (tr["roi"] is None or tr["roi"] >= GATES.min_roi_train)
        and (va["roi"] is None or va["roi"] >= GATES.min_roi_valid)
        and va["wilson_lb"] >= 0.5
    )
    return {"rule": name, "view": view, "where": where, "market": market,
            "sport": "soccer",
            "train": tr, "valid": va,
            "status": "certified" if certified else "candidate"}


def _edge_preference(edge: dict) -> tuple[int, int, int]:
    """Higher is better when two certified edges have identical realized stats.

    This keeps the more general/canonical rule when a stricter description adds
    no rows or performance difference, e.g. `2way-unanimous avg_p>=70` vs
    `2way-unanimous no-draw avg_p>=70` when the threshold already removes draws.
    """
    rule = edge.get("rule", "").lower()
    return (
        0 if "no-draw" in rule else 1,
        0 if "veto-check" in rule else 1,
        -len(rule),
    )


def _equivalence_signature(edge: dict) -> tuple | None:
    """Signature for certified-edge de-duplication.

    Only certified edges are collapsed, and only when the same view/market has
    exactly the same walk-forward accounting. Candidate scans remain visible.
    """
    if edge.get("status") != "certified":
        return None
    return (
        edge.get("sport", "soccer"),
        edge.get("market", "1x2"),
        edge.get("view"),
        json.dumps(edge.get("train", {}), sort_keys=True),
        json.dumps(edge.get("valid", {}), sort_keys=True),
    )


def dedupe_equivalent_certified_edges(results: list[dict]) -> tuple[list[dict], list[dict]]:
    """Remove duplicate certified edges with identical realized train/valid stats.

    Returns (deduped_results, removed_edges). Order is stable except when a later
    canonical rule replaces an earlier duplicate with the same signature.
    """
    out: list[dict] = []
    sig_to_pos: dict[tuple, int] = {}
    removed: list[dict] = []
    for edge in results:
        sig = _equivalence_signature(edge)
        if sig is None:
            out.append(edge)
            continue
        if sig not in sig_to_pos:
            sig_to_pos[sig] = len(out)
            out.append(edge)
            continue
        pos = sig_to_pos[sig]
        incumbent = out[pos]
        if _edge_preference(edge) > _edge_preference(incumbent):
            removed.append(incumbent)
            out[pos] = edge
        else:
            removed.append(edge)
    return out, removed


def _source_wilson_lbs(con, split: str) -> dict[str, dict[str, float]]:
    """Compute Wilson LB for each source on each market using the TRAINING period.

    Returns a nested dict:  source_name -> market -> wilson_lb
    Only includes sources/markets with >= GATES.min_n_train rows in training.

    The LB is measured on the source's own picks (no cross-joining).  This is
    used as the per-source vote weight in weighted consensus mining.
    """
    # (view_name, source_key, market, pick_col, outcome_col, scale_divisor)
    SINGLE_SOURCE_SPECS = []

    for view, key, mkt in [
        ("forebet_settled",    "forebet",    "1x2"),
        ("zulubet_settled",    "zulubet",    "1x2"),
        ("statarea_settled",   "statarea",   "1x2"),
        ("vitibet_settled",    "vitibet",    "1x2"),
        ("scoutingstats_settled", "scoutingstats", "1x2"),
        ("prosoccer_settled",  "prosoccer",  "1x2"),
    ]:
        if _table_exists(con, view):
            SINGLE_SOURCE_SPECS.append((view, key, mkt, "pick", "outcome", 1.0))

    # OU 2.5
    if _table_exists(con, "forebet_settled"):
        SINGLE_SOURCE_SPECS.append(("forebet_settled", "forebet", "ou_2.5",
                                    "CASE WHEN p_over/1.0 >= 0.5 THEN 'over' ELSE 'under' END",
                                    "CASE WHEN hs+gs >= 3 THEN 'over' ELSE 'under' END", 1.0))
    if _table_exists(con, "statarea_settled"):
        SINGLE_SOURCE_SPECS.append(("statarea_settled", "statarea", "ou_2.5",
                                    "CASE WHEN p_o25/1.0 >= 0.5 THEN 'over' ELSE 'under' END",
                                    "CASE WHEN hs+gs >= 3 THEN 'over' ELSE 'under' END", 1.0))
    if _table_exists(con, "scoutingstats_settled"):
        SINGLE_SOURCE_SPECS.append(("scoutingstats_settled", "scoutingstats", "ou_2.5",
                                    "CASE WHEN p_o25/1.0 >= 0.5 THEN 'over' ELSE 'under' END",
                                    "CASE WHEN hs+gs >= 3 THEN 'over' ELSE 'under' END", 1.0))
    if _table_exists(con, "prosoccer_settled"):
        SINGLE_SOURCE_SPECS.append(("prosoccer_settled", "prosoccer", "ou_2.5",
                                    "CASE WHEN p_o25/1.0 >= 0.5 THEN 'over' ELSE 'under' END",
                                    "CASE WHEN hs+gs >= 3 THEN 'over' ELSE 'under' END", 1.0))

    # BTTS
    if _table_exists(con, "forebet_settled"):
        SINGLE_SOURCE_SPECS.append(("forebet_settled", "forebet", "btts",
                                    "CASE WHEN p_gg/1.0 >= 0.5 THEN 'yes' ELSE 'no' END",
                                    "CASE WHEN hs > 0 AND gs > 0 THEN 'yes' ELSE 'no' END", 1.0))
    if _table_exists(con, "scoutingstats_settled"):
        SINGLE_SOURCE_SPECS.append(("scoutingstats_settled", "scoutingstats", "btts",
                                    "CASE WHEN p_gg/1.0 >= 0.5 THEN 'yes' ELSE 'no' END",
                                    "CASE WHEN hs > 0 AND gs > 0 THEN 'yes' ELSE 'no' END", 1.0))

    out: dict[str, dict[str, float]] = {}

    for view, key, mkt, pick_expr, outcome_expr, _ in SINGLE_SOURCE_SPECS:
        try:
            row = con.execute(f"""
                SELECT count(*) AS n,
                       sum(CASE WHEN ({pick_expr}) = ({outcome_expr}) THEN 1 ELSE 0 END) AS wins
                FROM {view}
                WHERE date < '{split}'
                  AND hs IS NOT NULL AND gs IS NOT NULL
            """).fetchone()
            n, wins = int(row[0] or 0), int(row[1] or 0)
            if n >= GATES.min_n_train:
                lb = wilson_lb(wins, n)
                out.setdefault(key, {})[mkt] = round(lb, 4)
        except Exception:
            pass

    return out


# Source weight table used in pick-time weighted consensus (also exported via
# mine so that picks_today.py can read it from edges_consensus.json).
# NOTE: capture-forward sources (prosoccer) can only join after their settled
# history satisfies the same walk-forward gates as every other source; until
# then the weighted rules surface as shadow candidates and never fire live.
_WEIGHTED_SOURCES_1X2   = ["forebet", "zulubet", "statarea", "vitibet", "scoutingstats",
                           "prosoccer"]
_WEIGHTED_SOURCES_OU25  = ["forebet", "statarea", "scoutingstats", "prosoccer"]
_WEIGHTED_SOURCES_BTTS  = ["forebet", "scoutingstats"]


def _run_weighted_consensus(con, split: str, source_lbs: dict[str, dict[str, float]],
                             results: list[dict], scales: dict[str, float]) -> None:
    """Mine weighted consensus rules and append to results."""
    avail_1x2 = [s for s in _WEIGHTED_SOURCES_1X2 if s in source_lbs
                 and "1x2" in source_lbs[s]]
    if len(avail_1x2) >= 2:
        unions = []
        for src in avail_1x2:
            view = f"{src}_settled"
            if not _table_exists(con, view):
                continue
            scale = scales.get(view, 1.0)
            columns = _table_columns(con, view)
            if {"odd1", "oddx", "odd2"}.issubset(columns):
                odds_expr = (
                    "CASE pick WHEN 'home' THEN odd1 "
                    "WHEN 'draw' THEN oddx ELSE odd2 END"
                )
            else:
                # Probability-only sources (notably Statarea and Vitibet) are
                # valid voters. Missing source odds must reduce price coverage,
                # not make the entire weighted consensus query disappear.
                odds_expr = "NULL::DOUBLE"
            unions.append(f"""
                SELECT date, hkey, akey, home, away, outcome, league,
                       pick, pmax/{scale} AS prob,
                       {odds_expr} AS pick_odds,
                       '{src}' AS source
                FROM (SELECT DISTINCT ON (date, hkey, akey) * FROM {view})
            """)
        if len(unions) >= 2:
            unioned = " UNION ALL ".join(unions)
            try:
                rows = con.execute(f"""
                    WITH base AS ({unioned})
                    SELECT date, hkey, akey, home, away, outcome, league,
                           source, pick, prob, pick_odds,
                           MIN(pick_odds) FILTER (WHERE pick_odds IS NOT NULL) OVER
                               (PARTITION BY date, hkey, akey) AS best_pick_odds
                    FROM base
                    WHERE outcome IS NOT NULL
                    ORDER BY date, hkey, akey, source
                """).fetchall()
            except Exception:
                try:
                    rows = con.execute(f"""
                        WITH base AS ({unioned})
                        SELECT date, hkey, akey, home, away, outcome, league,
                               source, pick, prob, pick_odds, pick_odds AS best_pick_odds
                        FROM base
                        ORDER BY date, hkey, akey, source
                    """).fetchall()
                except Exception:
                    rows = []

            matches: dict[tuple, dict] = {}
            for date_, hkey, akey, home, away, outcome, league, source, pick, prob, pick_odds, best_odds in rows:
                key = (date_, hkey, akey)
                if key not in matches:
                    matches[key] = {
                        "date": date_, "home": home, "away": away,
                        "outcome": outcome, "league": league,
                        "pick_odds": None, "votes": []
                    }
                if best_odds is not None and matches[key]["pick_odds"] is None:
                    matches[key]["pick_odds"] = best_odds
                if source in avail_1x2:
                    lb = source_lbs[source]["1x2"]
                    matches[key]["votes"].append((pick, lb))

            # ONE rung, not six. `weighted_consensus_score` returns exactly
            # 1.0 whenever the contributing sources agree, and the loop only
            # keeps unanimous matches, so every threshold from 0.55 upward
            # selected the byte-identical match set: the six
            # `weighted-1x2 w_score>=0.55..0.80` entries were the same rule
            # six times (44,728 rows / 50.3% / +9.3% each). 0.55 is kept as
            # the single threshold because it is the rung that actually
            # describes the selection; higher w_score rungs only become
            # meaningful if non-unanimous scoring is ever admitted.
            for w_thr in (0.55,):
                rule_name = f"weighted-1x2 w_score>={w_thr:.2f}"
                qualifying: list[dict] = []
                for match in matches.values():
                    # Global source availability is not per-fixture consensus:
                    # require at least two independent votes on this match.
                    if len(match["votes"]) < 2:
                        continue
                    winning_pick, w_score, is_unanimous = weighted_consensus_score(match["votes"])
                    if not is_unanimous:
                        continue
                    if w_score < w_thr:
                        continue
                    qualifying.append({
                        "date": match["date"],
                        "pick": winning_pick,
                        "outcome": match["outcome"],
                        "pick_odds": match["pick_odds"],
                        "w_score": w_score,
                    })

                def _stats_from_list(rows_list: list[dict], split_: str, period: str) -> dict:
                    subset = [r for r in rows_list
                              if (r["date"] < split_) == (period == "train")]
                    n = len(subset)
                    wins_ = sum(1 for r in subset if r["pick"] == r["outcome"])
                    priced = [r for r in subset if r["pick_odds"] is not None]
                    pnl = sum((r["pick_odds"] - 1) if r["pick"] == r["outcome"] else -1
                              for r in priced)
                    roi_ = pnl / len(priced) if priced else None
                    return {
                        "n": n, "wins": wins_,
                        "hit": round(wins_ / n, 4) if n else 0.0,
                        "wilson_lb": round(wilson_lb(wins_, n), 4),
                        # Same definition as stats(): mean over priced rows,
                        # so significance-at-entry can price this path too.
                        "avg_odds": (round(sum(r["pick_odds"] for r in priced) / len(priced), 3)
                                     if priced else None),
                        "roi": round(roi_, 4) if roi_ is not None else None,
                        "n_priced": len(priced),
                    }

                tr = _stats_from_list(qualifying, split, "train")
                va = _stats_from_list(qualifying, split, "valid")
                if tr["n"] < GATES.min_overlap_n:
                    continue
                certified = (
                    tr["n"] >= GATES.min_n_train
                    and va["n"] >= GATES.min_n_valid
                    and (tr["roi"] is None or tr["roi"] >= GATES.min_roi_train)
                    and (va["roi"] is None or va["roi"] >= GATES.min_roi_valid)
                    and va["wilson_lb"] >= 0.5
                )
                results.append({
                    "rule": rule_name,
                    "view": "weighted_1x2",
                    "where": f"w_score >= {w_thr}",
                    "market": "1x2",
                    "sport": "soccer",
                    "weighted": True,
                    "source_weights": {s: source_lbs[s]["1x2"] for s in avail_1x2},
                    "sources": avail_1x2,
                    "train": tr, "valid": va,
                    "status": "certified" if certified else "candidate",
                })


# ---- Machine Learning Meta-Classifier (The Level-2 Miner) ----------------

def train_ml_meta_classifier(con, split: str) -> tuple[dict, LogisticRegression] | tuple[None, None]:
    """Train walking-forward Logistic Regression model on consensus3.

    Saves weights/intercepts inside the edges_consensus.json registry itself.
    """
    if not _table_exists(con, "consensus3"):
        return None, None

    q = """
        SELECT date, home, away, outcome, league,
               fb_pick, zb_pick, sa_pick,
               fb_p, zb_p, sa_p,
               pick_odds,
               -- orphaned-data harvest (consensus3 carries these now)
               ht_hs, ht_gs, p1_ht, px_ht, p2_ht,
               kelly, pred_hs, pred_gs, goalsavg,
               p_ng, p_under, p_gg,
               sa_p1_ht, sa_px_ht, sa_p2_ht
        FROM consensus3
        WHERE outcome IS NOT NULL AND fb_p IS NOT NULL AND zb_p IS NOT NULL AND sa_p IS NOT NULL
        ORDER BY date
    """
    try:
        df = con.execute(q).df()
    except Exception as exc:
        print(f"ML Meta training skipped (failed query): {exc}")
        return None, None

    if len(df) < 500:
        print(f"ML Meta training skipped (insufficient rows: {len(df)} < 500)")
        return None, None

    def get_majority_pick(row):
        p1, p2, p3 = row['fb_pick'], row['zb_pick'], row['sa_pick']
        if p1 == p2 or p1 == p3:
            return p1
        if p2 == p3:
            return p2
        return p1

    df['pick'] = df.apply(get_majority_pick, axis=1)
    df['y'] = (df['pick'] == df['outcome']).astype(int)

    # Scale fix (2026-08-10): warehouse consensus probs are PERCENT (0-100);
    # the live path feeds 0-1. Normalize to 0-1 here so train == inference.
    # Without this the certified model could never fire live (max ml_p ~7%).
    for col in ('fb_p', 'zb_p', 'sa_p'):
        df[col] = np.where(df[col] > 1.5, df[col] / 100.0, df[col])
    for col in ('p1_ht', 'px_ht', 'p2_ht', 'p_ng', 'p_under', 'p_gg'):
        if col in df.columns:
            df[col] = np.where(df[col] > 1.5, df[col] / 100.0, df[col])
    for col in ('sa_p1_ht', 'sa_px_ht', 'sa_p2_ht'):
        if col in df.columns:
            df[col] = np.where(df[col] > 1.5, df[col] / 100.0, df[col])

    probs = df[['fb_p', 'zb_p', 'sa_p']].values
    df['avg_p'] = np.mean(probs, axis=1)
    df['min_p'] = np.min(probs, axis=1)
    df['std_p'] = np.std(probs, axis=1)

    df['is_home'] = (df['pick'] == 'home').astype(int)
    df['is_away'] = (df['pick'] == 'away').astype(int)

    df['cat'] = df['league'].apply(classify_competition)
    for cat in ['friendly', 'youth', 'women', 'cup', 'league']:
        df[f'cat_{cat}'] = (df['cat'] == cat).astype(int)

    # --- orphaned-data features (eyes-open harvest) ---
    # HT win prob of the majority pick (forebet HT probs, 0-1)
    def _ht_pick_prob(row):
        p1h, pxh, p2h = row.get('p1_ht'), row.get('px_ht'), row.get('p2_ht')
        if p1h is None or pxh is None or p2h is None:
            return None
        idx = {'home': 0, 'draw': 1, 'away': 2}.get(row['pick'], 1)
        v = (p1h, pxh, p2h)[idx]
        return float(v) if v == v else None  # NaN stays unavailable
    df['ht_p'] = df.apply(_ht_pick_prob, axis=1)

    # Phase A (2026-08-10): statarea half-time win prob of the majority pick
    def _sa_ht_pick_prob(row):
        p1h, pxh, p2h = row.get('sa_p1_ht'), row.get('sa_px_ht'), row.get('sa_p2_ht')
        if p1h is None or pxh is None or p2h is None:
            return None
        idx = {'home': 0, 'draw': 1, 'away': 2}.get(row['pick'], 1)
        v = (p1h, pxh, p2h)[idx]
        return float(v) if v == v else None
    df['sa_ht_p'] = df.apply(_sa_ht_pick_prob, axis=1)

    # HT score state
    df['ht_diff'] = pd.to_numeric(df['ht_hs'], errors='coerce') - pd.to_numeric(df['ht_gs'], errors='coerce')
    df['ht_total'] = pd.to_numeric(df['ht_hs'], errors='coerce') + pd.to_numeric(df['ht_gs'], errors='coerce')

    # Kelly (forebet staking signal; raw, can be negative)
    df['kelly'] = pd.to_numeric(df['kelly'], errors='coerce')

    # predicted score totals/diff (forebet)
    df['pred_total'] = pd.to_numeric(df['pred_hs'], errors='coerce') + pd.to_numeric(df['pred_gs'], errors='coerce')
    df['pred_diff'] = pd.to_numeric(df['pred_hs'], errors='coerce') - pd.to_numeric(df['pred_gs'], errors='coerce')

    # goalsavg, BTTS-no, under probs
    df['goalsavg'] = pd.to_numeric(df['goalsavg'], errors='coerce')
    df['p_ng'] = pd.to_numeric(df['p_ng'], errors='coerce')
    df['p_under'] = pd.to_numeric(df['p_under'], errors='coerce')
    df['p_gg'] = pd.to_numeric(df['p_gg'], errors='coerce')

    df['date_dt'] = pd.to_datetime(df['date'])
    daily = df.groupby('date_dt').agg(wins=('y', 'sum'), total=('y', 'count')).reset_index()
    daily = daily.sort_values('date_dt')
    daily['shift_wins'] = daily['wins'].shift(1)
    daily['shift_total'] = daily['total'].shift(1)
    daily['rolling_wins'] = daily.rolling('14D', on='date_dt')['shift_wins'].sum()
    daily['rolling_total'] = daily.rolling('14D', on='date_dt')['shift_total'].sum()
    daily['rolling_hit_rate'] = daily['rolling_wins'] / daily['rolling_total']

    df = df.merge(daily[['date_dt', 'rolling_hit_rate']], on='date_dt', how='left')
    df['pick_odds'] = pd.to_numeric(df['pick_odds'], errors='coerce')

    feature_cols = [
        'fb_p', 'zb_p', 'sa_p',
        'avg_p', 'min_p', 'std_p',
        'pick_odds',
        'is_home', 'is_away',
        'cat_friendly', 'cat_youth', 'cat_women', 'cat_cup', 'cat_league',
        'rolling_hit_rate',
        'ht_p',
        # ht_diff / ht_total are DROPPED (diagnosis_no_autobets_2026-10-06
        # §3.2 / fix #6): they are the actual half-time score, i.e. the
        # target leaking into training, and they are pinned to 0 at serve
        # (FROZEN_FEATURE_COLS / checkpoint ⑫), so they can only inflate the
        # research fit and are unreachable live. Any earlier certified number
        # that leaned on them was not reachable at bet time.
        'kelly', 'pred_total', 'pred_diff',
        'goalsavg', 'p_ng', 'p_under',
        'sa_ht_p', 'p_gg',
    ]

    # Complete measured rows only: legacy research must not fit on invented
    # 50%/75% rates, 1.50 odds, zero goals or zero staking signals.
    df = df.dropna(subset=feature_cols)
    train_df = df[df['date'] < split]
    if len(train_df) < 300:
        print(f"ML Meta training skipped (insufficient train size: {len(train_df)} < 300)")
        return None, None

    X_train = train_df[feature_cols].values
    y_train = train_df['y'].values

    model = LogisticRegression(max_iter=1000, random_state=42)
    model.fit(X_train, y_train)

    # Generate probabilities for ALL matches
    df['ml_p'] = model.predict_proba(df[feature_cols].values)[:, 1]

    # Register in DuckDB view
    con.register('ml_meta_raw_df', df[['date', 'home', 'away', 'ml_p', 'pick']])
    con.execute("""
        CREATE OR REPLACE TEMP VIEW ml_meta_settled AS
        WITH ml AS (SELECT DISTINCT ON (date, home, away) * FROM ml_meta_raw_df),
             c3 AS (SELECT DISTINCT ON (date, home, away) * FROM consensus3)
        SELECT c3.sport, c3.date, c3.home, c3.away, c3.outcome,
               ml.pick, ml.ml_p, c3.pick_odds, c3.league
        FROM c3 JOIN ml USING (date, home, away)
    """)

    payload = {
        "coef": list(model.coef_[0]),
        "intercept": float(model.intercept_[0]),
        "feature_cols": feature_cols,
    }
    
    # Keep the just-fitted candidate export separate from the operational
    # prediction file. Decay/bench monitoring reads only the latter and it must
    # be scored by the model that is still present in edges_consensus.json.
    candidate_predictions = df[['date', 'home', 'away', 'ml_p', 'pick']].copy()
    candidate_predictions['model_key'] = model_key(payload)
    try:
        ML_RESEARCH_PREDS_PATH.parent.mkdir(parents=True, exist_ok=True)
        candidate_predictions.to_csv(
            ML_RESEARCH_PREDS_PATH, index=False, compression="gzip"
        )
        print(
            f"Saved {len(df):,} candidate ML predictions (research-only) -> "
            f"{ML_RESEARCH_PREDS_PATH}"
        )
    except Exception as exc:
        print(f"Failed to save separate candidate ML predictions: {type(exc).__name__}")

    incumbent_registry = None
    try:
        incumbent_registry = json.loads(OUT.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        pass
    live_model = (
        incumbent_registry.get("ml_model")
        if isinstance(incumbent_registry, dict) else None
    )
    incumbent_probabilities = _score_live_model(df, live_model)
    if incumbent_probabilities is None:
        print(
            "Incumbent ML prediction export not refreshed: live model missing or "
            "incompatible; decay monitor will fail closed for ML edges."
        )
    else:
        incumbent_predictions = df[['date', 'home', 'away', 'pick']].copy()
        incumbent_predictions['ml_p'] = incumbent_probabilities
        incumbent_predictions['model_key'] = model_key(live_model)
        try:
            ML_PREDS_PATH.parent.mkdir(parents=True, exist_ok=True)
            incumbent_predictions.to_csv(
                ML_PREDS_PATH, index=False, compression="gzip"
            )
            print(
                f"Saved {len(df):,} live-incumbent ML predictions "
                f"(model_key={model_key(live_model)}) -> {ML_PREDS_PATH}"
            )
        except Exception as exc:
            print(f"Failed to save incumbent ML predictions: {type(exc).__name__}")

    print(f"ML Meta-Classifier trained successfully! coefficients={payload['coef']}, intercept={payload['intercept']}")
    return payload, model


def create_phase_a_confirmation_views(con) -> set[str]:
    """Create Phase A unused-source confirmation views."""
    made: set[str] = set()

    if _table_exists(con, "predictz_settled"):
        try:
            if _table_exists(con, "v_consensus2"):
                con.execute("""
                    CREATE OR REPLACE TEMP VIEW consensus2_predictz_confirm AS
                    WITH c2 AS (SELECT DISTINCT ON (date, home, away) * FROM v_consensus2),
                         pz AS (SELECT DISTINCT ON (date, home, away)
                                      date, home, away, pick AS pz_pick
                                FROM predictz_settled
                                WHERE pick IN ('home','draw','away'))
                    SELECT c2.*, pz.pz_pick
                    FROM c2 JOIN pz USING (date, home, away)
                """)
                made.add("consensus2_predictz_confirm")
            if _table_exists(con, "v_consensus3"):
                con.execute("""
                    CREATE OR REPLACE TEMP VIEW consensus3_predictz_confirm AS
                    WITH c3 AS (SELECT DISTINCT ON (date, home, away) * FROM v_consensus3),
                         pz AS (SELECT DISTINCT ON (date, home, away)
                                      date, home, away, pick AS pz_pick
                                FROM predictz_settled
                                WHERE pick IN ('home','draw','away'))
                    SELECT c3.*, pz.pz_pick
                    FROM c3 JOIN pz USING (date, home, away)
                """)
                made.add("consensus3_predictz_confirm")
        except Exception as exc:
            print(f"skipped predictz confirmation views: {exc}")

    if _table_exists(con, "windrawwin") and _table_exists(con, "results_donor"):
        try:
            con.execute("""
                CREATE OR REPLACE TEMP VIEW windrawwin_settled AS
                WITH ww AS (SELECT DISTINCT ON (date, hkey, akey) * FROM windrawwin
                            WHERE pick IN ('home','draw','away')),
                     rd AS (SELECT DISTINCT ON (date, hkey, akey) * FROM results_donor)
                SELECT ww.*, rd.hs, rd.gs, rd.result_source,
                       ww.pick AS ww_pick,
                       CASE WHEN rd.hs > rd.gs THEN 'home'
                            WHEN rd.hs < rd.gs THEN 'away' ELSE 'draw' END AS outcome
                FROM ww JOIN rd USING (date, hkey, akey)
            """)
            made.add("windrawwin_settled")
            if _table_exists(con, "v_consensus2"):
                con.execute("""
                    CREATE OR REPLACE TEMP VIEW consensus2_windrawwin_confirm AS
                    WITH c2 AS (SELECT DISTINCT ON (date, home, away) * FROM v_consensus2),
                         ww AS (SELECT DISTINCT ON (date, home, away)
                                      date, home, away, ww_pick
                                FROM windrawwin_settled)
                    SELECT c2.*, ww.ww_pick
                    FROM c2 JOIN ww USING (date, home, away)
                """)
                made.add("consensus2_windrawwin_confirm")
            if _table_exists(con, "v_consensus3"):
                con.execute("""
                    CREATE OR REPLACE TEMP VIEW consensus3_windrawwin_confirm AS
                    WITH c3 AS (SELECT DISTINCT ON (date, home, away) * FROM v_consensus3),
                         ww AS (SELECT DISTINCT ON (date, home, away)
                                      date, home, away, ww_pick
                                FROM windrawwin_settled)
                    SELECT c3.*, ww.ww_pick
                    FROM c3 JOIN ww USING (date, home, away)
                """)
                made.add("consensus3_windrawwin_confirm")
        except Exception as exc:
            print(f"skipped windrawwin confirmation views: {exc}")

    # soccervista: same categorical profile as windrawwin (1X2 pick, no probs,
    # no scores). Settle against the prioritized multi-source donor so current
    # evidence can mature while Forebet is unavailable.
    if _table_exists(con, "soccervista") and _table_exists(con, "results_donor"):
        try:
            con.execute("""
                CREATE OR REPLACE TEMP VIEW soccervista_settled AS
                WITH sv AS (SELECT DISTINCT ON (date, hkey, akey) * FROM soccervista
                            WHERE pick IN ('home','draw','away')),
                     rd AS (SELECT DISTINCT ON (date, hkey, akey) * FROM results_donor)
                SELECT sv.*, rd.hs, rd.gs, rd.result_source,
                       sv.pick AS sv_pick,
                       CASE WHEN rd.hs > rd.gs THEN 'home'
                            WHEN rd.hs < rd.gs THEN 'away' ELSE 'draw' END AS outcome
                FROM sv JOIN rd USING (date, hkey, akey)
            """)
            made.add("soccervista_settled")
            if _table_exists(con, "v_consensus2"):
                con.execute("""
                    CREATE OR REPLACE TEMP VIEW consensus2_soccervista_confirm AS
                    WITH c2 AS (SELECT DISTINCT ON (date, home, away) * FROM v_consensus2),
                         sv AS (SELECT DISTINCT ON (date, home, away)
                                      date, home, away, sv_pick
                                FROM soccervista_settled)
                    SELECT c2.*, sv.sv_pick
                    FROM c2 JOIN sv USING (date, home, away)
                """)
                made.add("consensus2_soccervista_confirm")
            if _table_exists(con, "v_consensus3"):
                con.execute("""
                    CREATE OR REPLACE TEMP VIEW consensus3_soccervista_confirm AS
                    WITH c3 AS (SELECT DISTINCT ON (date, home, away) * FROM v_consensus3),
                         sv AS (SELECT DISTINCT ON (date, home, away)
                                      date, home, away, sv_pick
                                FROM soccervista_settled)
                    SELECT c3.*, sv.sv_pick
                    FROM c3 JOIN sv USING (date, home, away)
                """)
                made.add("consensus3_soccervista_confirm")
        except Exception as exc:
            print(f"skipped soccervista confirmation views: {exc}")

    return made


def run_phase_a_confirmation_levers(con, results: list[dict], split: str,
                                    scales: dict[str, float]) -> None:
    """Mine Phase A additive confirmation levers for unused 1x2 sources."""
    made = create_phase_a_confirmation_views(con)
    sfb = scales.get("forebet_settled", 1.0)
    szb = scales.get("zulubet_settled", 1.0)
    ssa = scales.get("statarea_settled", 1.0)

    if "consensus2_predictz_confirm" in made:
        for thr in (60, 65, 70, 75):
            results.append(evaluate(
                con, f"2way+predictz-confirms avg_p>={thr}", "consensus2_predictz_confirm",
                f"fb_pick = zb_pick AND fb_pick = pz_pick "
                f"AND ((fb_p/{sfb} + zb_p/{szb})/2)*100 >= {thr}",
                split,
            ))
    else:
        if not _table_exists(con, "predictz_settled"):
            print("skipped predictz confirmation: no predictz_settled data")

    if "consensus3_predictz_confirm" in made:
        for thr in (60, 65, 70):
            results.append(evaluate(
                con, f"3way+predictz-confirms avg_p>={thr}", "consensus3_predictz_confirm",
                f"fb_pick = zb_pick AND zb_pick = sa_pick AND fb_pick = pz_pick "
                f"AND ((fb_p/{sfb} + zb_p/{szb} + sa_p/{ssa})/3)*100 >= {thr}",
                split,
            ))

    if "consensus2_windrawwin_confirm" in made:
        for thr in (60, 65, 70, 75):
            results.append(evaluate(
                con, f"2way+windrawwin-confirms avg_p>={thr}", "consensus2_windrawwin_confirm",
                f"fb_pick = zb_pick AND fb_pick = ww_pick "
                f"AND ((fb_p/{sfb} + zb_p/{szb})/2)*100 >= {thr}",
                split,
            ))
    else:
        if not _table_exists(con, "windrawwin"):
            print("skipped windrawwin confirmation: no windrawwin data")

    if "consensus3_windrawwin_confirm" in made:
        for thr in (60, 65, 70):
            results.append(evaluate(
                con, f"3way+windrawwin-confirms avg_p>={thr}", "consensus3_windrawwin_confirm",
                f"fb_pick = zb_pick AND zb_pick = sa_pick AND fb_pick = ww_pick "
                f"AND ((fb_p/{sfb} + zb_p/{szb} + sa_p/{ssa})/3)*100 >= {thr}",
                split,
            ))

    if "consensus2_soccervista_confirm" in made:
        for thr in (60, 65, 70, 75):
            results.append(evaluate(
                con, f"2way+soccervista-confirms avg_p>={thr}", "consensus2_soccervista_confirm",
                f"fb_pick = zb_pick AND fb_pick = sv_pick "
                f"AND ((fb_p/{sfb} + zb_p/{szb})/2)*100 >= {thr}",
                split,
            ))
    else:
        if not _table_exists(con, "soccervista"):
            print("skipped soccervista confirmation: no soccervista data")

    if "consensus3_soccervista_confirm" in made:
        for thr in (60, 65, 70):
            results.append(evaluate(
                con, f"3way+soccervista-confirms avg_p>={thr}", "consensus3_soccervista_confirm",
                f"fb_pick = zb_pick AND zb_pick = sa_pick AND fb_pick = sv_pick "
                f"AND ((fb_p/{sfb} + zb_p/{szb} + sa_p/{ssa})/3)*100 >= {thr}",
                split,
            ))


# Current-source re-mine. Keep the legacy statistical/ML helpers above for
# historical receipts and frozen-incumbent consumers; the daily entry point
# below no longer fits Forebet electorates or the Forebet-feature ML model.
from edgefactory.consensus_contracts import (
    POST_FOREBET_START, REMINE_SOURCES, REMINE_MARKETS, REMINE_THRESHOLDS,
    _number, _score_pair, _remine_key, _remine_signal, _remine_outcome, _remine_odds,
    collect_observations, project_votes,
)


_CERTIFIED_SINGLE_SOURCE_PARTNERS = {"statarea": "zulubet", "zulubet": "statarea"}


def _single_source_cohort_audit(observations, ambiguous, resolved, split):
    """Describe source-only 1X2 performance without changing operational rules.

    Cohorts are based on *valid, non-ambiguous* source votes at the same exact
    production fixture key. Settled labels must have a score witness other than
    the source whose prediction is being evaluated (or an operator-verified
    result). Historical source odds are descriptive donor prices, not live
    execution prices. These metrics are never passed to contract activation.
    """
    records = defaultdict(list)
    omitted = defaultdict(Counter)
    for (key, market), all_votes in observations.items():
        if market != "1x2":
            continue
        votes = {source: vote for source, vote in all_votes.items()
                 if (key, market, source) not in ambiguous}
        if not votes:
            continue
        result = resolved.get(key, {})
        outcome = _remine_outcome(result, market)
        result_sources = set((result.get("_score_sources") or {}).get("ft", ()))
        for source, vote in votes.items():
            cohorts = ["no_other_valid_source_vote" if len(votes) == 1
                       else "other_valid_source_vote"]
            partner = _CERTIFIED_SINGLE_SOURCE_PARTNERS.get(source)
            if partner:
                cohorts.append("certified_partner_present" if partner in votes
                               else "certified_partner_missing")
            for cohort in cohorts:
                if outcome is None:
                    omitted[(source, cohort)]["no_resolved_outcome"] += 1
                    continue
                if "verified_results" not in result_sources:
                    if not result_sources:
                        omitted[(source, cohort)]["missing_score_source_provenance"] += 1
                        continue
                    if source in result_sources and not (result_sources - {source}):
                        omitted[(source, cohort)]["self_only_result_witness"] += 1
                        continue
                side, probability = project_votes(votes, [source], "single")
                records[(source, cohort)].append({
                    "date": key[0], "pick": side, "outcome": outcome,
                    "avg_p": probability,
                    "odds": _remine_odds([vote["row"]], market, side),
                })

    def metrics(rows, period):
        selected = [r for r in rows if (r["date"] < split if period == "train"
                                       else r["date"] >= split)]
        n = len(selected)
        wins = sum(r["pick"] == r["outcome"] for r in selected)
        priced = [r for r in selected if r["odds"] is not None]
        pnl = sum((r["odds"] - 1) if r["pick"] == r["outcome"] else -1
                  for r in priced)
        return {
            "n": n, "wins": wins, "hit": round(wins / n, 4) if n else 0.0,
            "wilson_lb": round(wilson_lb(wins, n), 4),
            "n_priced": len(priced),
            "avg_odds": round(sum(r["odds"] for r in priced) / len(priced), 3)
                        if priced else None,
            "roi": round(pnl / len(priced), 4) if priced else None,
        }

    source_names = sorted({source for source, _ in records} |
                          {source for source, _ in omitted})
    report = {}
    for source in source_names:
        cohorts = sorted({cohort for src, cohort in records if src == source} |
                         {cohort for src, cohort in omitted if src == source})
        report[source] = {}
        for cohort in cohorts:
            rows = records[(source, cohort)]
            thresholds = {}
            for threshold in REMINE_THRESHOLDS:
                eligible = [r for r in rows if threshold == 0 or
                            (r["avg_p"] is not None and r["avg_p"] >= threshold)]
                thresholds[str(threshold)] = {
                    "train": metrics(eligible, "train"),
                    "valid": metrics(eligible, "valid"),
                }
            report[source][cohort] = {
                "labeled_rows": len(rows),
                "omitted": dict(sorted(omitted[(source, cohort)].items())),
                "thresholds": thresholds,
            }
    return {
        "mode": "research_only_descriptive_no_activation",
        "market": "1x2",
        "split": split,
        "partner_pair": ["statarea", "zulubet"],
        "cohort_definitions": {
            "no_other_valid_source_vote": "this source was the sole unambiguous 1X2 voter at the exact production key",
            "other_valid_source_vote": "at least one other unambiguous source had a valid 1X2 vote",
            "certified_partner_missing": "for Statarea/ZuluBet only, the other certified partner had no valid vote",
            "certified_partner_present": "for Statarea/ZuluBet only, the other certified partner had a valid vote",
        },
        "label_policy": "exclude outcomes supported only by the predictor source; allow an independent score-source witness or verified result",
        "price_policy": "same-source historical donor quote only; not execution-safe ROI",
        "selection_bias_warning": "threshold grid is exploratory; metrics are not promotion authorization",
        "sources": report,
    }


def remine_current_sources(con, *, start, split, as_of):
    """All observed non-Forebet subsets, including single and dissent tests.

    Results are candidate research, not automatically served authorization.
    The same train/validation statistics and gates are used, but absent ROI
    cannot pass. Full source keys and scores replace legacy nine-char joins.
    """
    for value in (start, split, as_of):
        if date.fromisoformat(value).isoformat() != value:
            raise ValueError("dates must be ISO YYYY-MM-DD")
    if not POST_FOREBET_START <= start < split < as_of:
        raise ValueError("require 2026-06-13 <= start < split < as_of")
    coverage, observations, ambiguous, resolved, scores = collect_observations(
        con, start=start, as_of=as_of, include_snapshot=True)
    candidates = defaultdict(list)
    recipes = {}
    for (key, market), all_votes in observations.items():
        votes = {source: vote for source, vote in all_votes.items()
                 if (key, market, source) not in ambiguous}
        for source in votes:
            coverage[source]["market_votes"][market] += 1
        outcome = _remine_outcome(resolved.get(key, {}), market)
        if outcome is None:
            continue
        names = sorted(votes)
        for size in range(1, len(names) + 1):
            for subset in combinations(names, size):
                electorate = [votes[source] for source in subset]
                counts = Counter(v["side"] for v in electorate)
                strategies = []
                if size == 1 or len(counts) == 1:
                    strategies.append(("single" if size == 1 else "unanimous", None, electorate[0]["side"]))
                else:
                    side, n = counts.most_common(1)[0]
                    if n > size / 2:
                        strategies.append(("majority", None, side))
                    strategies.extend(("disagree_follow", source, votes[source]["side"]) for source in subset)
                for strategy, follow, side in strategies:
                    recipe = (market, subset, strategy, follow)
                    recipes[recipe] = True
                    projected = project_votes(votes, subset, strategy, follow)
                    if projected is None:
                        continue
                    side, probability = projected
                    row0 = electorate[0]["row"]
                    candidates[recipe].append({"date": key[0], "home": row0["home"], "away": row0["away"],
                                               "pick": side, "outcome": outcome,
                                               "pick_odds": _remine_odds([v["row"] for v in electorate], market, side),
                                               "avg_p": probability, "league": row0.get("league")})
    results = []
    for recipe in sorted(recipes, key=str):
        market, subset, strategy, follow = recipe
        frame = pd.DataFrame(candidates[recipe])
        con.register("post_forebet_slice", frame)
        for threshold in REMINE_THRESHOLDS:
            where = "1=1" if threshold == 0 else f"avg_p >= {threshold}"
            name = f"{market} {strategy}[{'+'.join(subset)}]" + (f" follow={follow}" if follow else "") + f" avg_p>={threshold}"
            edge = evaluate(con, name, "post_forebet_slice", where, split, market)
            holds = []
            for period, minimum in (("train", GATES.min_n_train), ("valid", GATES.min_n_valid)):
                st = edge[period]
                if st["n"] < minimum:
                    holds.append(f"{period}_sample_below_{minimum}")
                # Requiring priced samples prevents None ROI (or one quote)
                # from masquerading as validated betting profitability.
                if st["n_priced"] < minimum:
                    holds.append(f"{period}_priced_sample_below_{minimum}")
                if st["roi"] is None:
                    holds.append(f"{period}_roi_unavailable")
            if edge["status"] != "certified":
                holds.append("statistical_gates_not_met")
            edge.update({"status": "candidate", "statistical_gates_passed": not holds,
                         "holds": holds + ["new_predicate_requires_serving_validation"],
                         "sources": list(subset), "strategy": strategy, "follow_source": follow,
                         "threshold": threshold, "view": None, "where": None})
            # post_forebet_slice is a transient evaluation relation, NOT a
            # persisted operational view. Never publish an un-recreatable rule.
            results.append(edge)
        con.unregister("post_forebet_slice")
    market_coverage = {m: {"usable_votes": sum(c.get("market_votes", {}).get(m, 0) for c in coverage.values()),
                           "tested_rules": sum(e["market"] == m for e in results)} for m in REMINE_MARKETS}
    for cell in market_coverage.values():
        cell["status"] = ("tested" if cell["tested_rules"] else
                          "no_unconflicted_results" if cell["usable_votes"] else "no_usable_signals")
    return {"status": "mined_candidates" if results else "no_gradeable_prediction_history",
            "mining_era": "post_forebet", "start": start, "split": split, "as_of_exclusive": as_of,
            "gates": vars(GATES), "excluded_voters": ["forebet"], "excluded_result_donors": ["forebet"],
            "sources": coverage, "markets": market_coverage, "edges": results,
            "single_source_cohort_audit": _single_source_cohort_audit(
                observations, ambiguous, resolved, split),
            "input_snapshot": {"start": start, "as_of_exclusive": as_of,
                               "sources": coverage,
                               "hash_basis": "sorted_query_rows_in_exclusive_mining_window"},
            "ambiguous_source_market_observations": len(ambiguous),
            "conflicting_result_periods": sum(len(v) > 1 for p in scores.values() for v in p.values()),
            "settled_fixture_markets": len({(key, market) for key, market in observations
                                            if _remine_outcome(resolved.get(key, {}), market) is not None}),
            "activation": "research_only; existing live registry and frozen model unchanged",
            "limitations": ["Threshold grid is model selection, not untouched forward evidence.",
                            "Source quotes are retrospective donor prices, not execution-safe ROI.",
                            "No probability is inferred from categorical tips or streak percentages."]}


def _revalidation_grace_days() -> int:
    """Consecutive failed daily revalidations tolerated before demotion.

    The sliding validation window (split = as-of minus 56 days) moves every
    run, so a hairline-ROI contract can cross the zero line on one bad settle
    day and cross back the next. Demoting on the first sub-zero day turns that
    coin flip into a serving outage (2026-12: the certified fleet collapsed
    from 11 to 2 while 73 demoted contracts still passed every gate on their
    stored stats). The grace window keeps a failing incumbent served for a few
    consecutive bad days before demotion; the decay monitor remains the
    immediate risk control over everything served.
    """
    raw = (os.environ.get("EDGE_FACTORY_REVALIDATION_GRACE_DAYS") or "").strip()
    try:
        value = int(raw) if raw else 3
    except ValueError:
        value = 3
    return max(1, value)


def _family_key(edge):
    """Recipe identity without threshold.

    Threshold variants of one recipe vote the same signal on the same
    fixtures; certifying them side by side triple-counts one edge and makes
    the fleet's benches move in lockstep. One family, one contract.
    """
    return (edge.get("market"), tuple(edge.get("sources") or ()),
            edge.get("strategy"), edge.get("follow_source"))


def _entry_significant(edge):
    """Significance-at-entry: validation ROI must clear +min_z_valid standard errors.

    At the n>=120 floor the standard error of ROI is several points, so a
    point-estimate ROI>=0 admits the lucky tail of a 182k-recipe search.
    This filters ENTRIES into shadow probation only; certified incumbents
    keep the original revalidation gates (the grace window is untouched).
    """
    va = edge.get("valid") or {}
    se = roi_stderr(va.get("roi"), va.get("hit"), va.get("avg_odds"), va.get("n_priced"))
    try:
        return se is not None and float(va["roi"]) >= GATES.min_z_valid * se
    except (KeyError, TypeError, ValueError):
        return False


def _bench_age_due(entry, today):
    """True when a benched operating contract has aged past its cooldown.

    Wall-clock only: the bench stamp and today's date, nothing else - so
    this may run on systemic no-pass days under the same principle that
    lets shadow probation advance. Unstamped/legacy benches are never
    guessed: they do not age out.
    """
    from edgefactory.consensus_contracts import SCHEMA
    if entry.get("contract_schema") != SCHEMA or entry.get("status") != "benched":
        return False
    stamp = str(entry.get("benched_at") or "")[:10]
    try:
        age = (date.fromisoformat(today) - date.fromisoformat(stamp)).days
    except ValueError:
        return False
    return age >= GATES.bench_retire_days


def _forward_stats(con, view, where, since, until_exclusive):
    """Forward-leg accounting for shadow probation.

    Same accounting as stats() and decay recent_stats: n over settled legs,
    ROI over priced legs, Wilson over settled hits. The window is fixture
    dates in [since, until_exclusive) — untouched rows after probation
    started, priced on the contemporaneous donor basis the decay audit uses.
    """
    start = date.fromisoformat(str(since)[:10]).isoformat()
    end = date.fromisoformat(str(until_exclusive)[:10]).isoformat()
    q = f"""
        SELECT count(*) n,
               sum(CASE WHEN pick = outcome THEN 1 ELSE 0 END) wins,
               avg(pick_odds) avg_odds,
               sum(CASE WHEN pick_odds IS NOT NULL THEN
                     CASE WHEN pick = outcome THEN pick_odds - 1 ELSE -1 END
                   ELSE 0 END) pnl,
               sum(CASE WHEN pick_odds IS NOT NULL THEN 1 ELSE 0 END) n_priced
        FROM {view} WHERE ({where}) AND date >= '{start}' AND date < '{end}'
    """
    n, wins, avg_odds, pnl, n_priced = con.sql(q).fetchone()
    n, wins = int(n or 0), int(wins or 0)
    hit = wins / n if n else 0.0
    roi = (pnl / n_priced) if n_priced else None
    if roi is not None and not math.isfinite(float(roi)):
        roi = None
    return {
        "n": n, "wins": wins, "hit": round(hit, 4),
        "wilson_lb": round(wilson_lb(wins, n), 4),
        "avg_odds": round(avg_odds, 3) if avg_odds else None,
        "roi": round(float(roi), 4) if roi is not None else None,
        "n_priced": int(n_priced or 0),
    }


def _advance_shadow_contracts(con, edges, *, as_of, today):
    """Forward-evidence decisions for every shadow contract in ``edges``.

    Probation is decided ONLY by untouched forward legs (fixture dates in
    [shadow_started_as_of, as_of)), never by re-reading the retro window
    that got the recipe in:

      promote: n_priced >= shadow_min_priced, roi >= 0, wilson_lb >= 0.5
               and span >= shadow_min_days  -> status certified
      fail:    n_priced >= shadow_min_priced, roi < 0 and span >= shadow_min_days
                                                           -> back to candidate
      expire:  span >= shadow_max_days without enough evidence -> candidate

    Fail waits for the same span as promotion on purpose: at the 30-leg
    floor (day 3-7 for real volumes) the ROI standard error is 10-18%, so
    an early negative verdict kills genuinely positive recipes as often as
    bad ones. Both verdicts are therefore decided at the same evidence
    point (~day 14, SE 6-10%), where the sample can actually tell them
    apart.

    A view that cannot be rebuilt leaves the contract in shadow untouched
    (never crash, never guess). Returns (counts, changed).
    """
    from edgefactory.consensus_contracts import SCHEMA, recreate_contract_views, validate_contract
    counts = {"promoted": 0, "failed": 0, "expired": 0}
    shadows = [e for e in edges
               if e.get("status") == "shadow" and e.get("contract_schema") == SCHEMA]
    if not shadows:
        return counts, False
    available = recreate_contract_views(con, shadows, as_of=as_of)
    changed = False
    for edge in shadows:
        if edge.get("view") not in available:
            continue
        # Probation's clock is part of the shadow contract: entry always
        # stamps it, so a missing/malformed one is registry corruption and
        # must not be papered over (this raises before any write).
        start = date.fromisoformat(str(edge["shadow_started_as_of"])[:10]).isoformat()
        end = date.fromisoformat(str(as_of)[:10]).isoformat()
        if start >= end:
            continue
        try:
            st = _forward_stats(con, edge["view"], edge.get("where") or "1=1", start, end)
        except (TypeError, ValueError, duckdb.Error):
            # Unreadable forward window: hold like a cold-cache gap.
            continue
        span = (date.fromisoformat(end) - date.fromisoformat(start)).days
        if (st["n_priced"] >= GATES.shadow_min_priced
                and st["roi"] is not None and st["roi"] >= GATES.min_roi_valid
                and st["wilson_lb"] >= .5 and span >= GATES.shadow_min_days):
            edge.update(
                status="certified", holds=[], activated_as_of=today,
                decay={"verdict": "WATCH", "reason": "awaiting untouched forward observations"},
                price_basis="retrospective_same_side_donor; live prices require existing evidence gates",
                shadow_forward={"started_as_of": start, "promoted_as_of": today,
                                "span_days": span, "forward": st},
            )
            # Promotion starts a fresh revalidation streak: the probation
            # record, not a failure count, is the audit trail from here.
            edge.pop("revalidation_failures", None)
            edge.pop("revalidation_grace_days", None)
            edge.pop("last_revalidation_check", None)
            validate_contract(edge)
            counts["promoted"] += 1
            changed = True
        elif (st["n_priced"] >= GATES.shadow_min_priced
              and st["roi"] is not None and st["roi"] < 0
              and span >= GATES.shadow_min_days):
            edge.update(status="candidate", holds=["shadow_forward_failed"],
                        shadow_forward={"started_as_of": start, "ended_as_of": today,
                                        "span_days": span, "forward": st})
            counts["failed"] += 1
            changed = True
        elif span >= GATES.shadow_max_days:
            edge.update(status="candidate", holds=["shadow_forward_insufficient"],
                        shadow_forward={"started_as_of": start, "ended_as_of": today,
                                        "span_days": span, "forward": st})
            counts["expired"] += 1
            changed = True
    return counts, changed


def activate_post_forebet_contracts(con, report):
    """Run shadow-first promotion: probation entries, then forward promotion.

    Existing registry/model is required. A fresh statistical passer NEVER
    serves off its retro sliding window: it enters ``status="shadow"``
    (probation) and earns certification only from untouched forward legs
    (see _advance_shadow_contracts). Every accepted incumbent keeps its
    original baseline, activation boundary, decay and bench; daily
    threshold searches cannot unbench it or reset its forward clock. No
    ticket is touched.
    """
    from copy import deepcopy
    from edgefactory.consensus_contracts import (
        SCHEMA, contract_identity, validate_contract, recreate_contract_views,
    )
    def passed(edge):
        try:
            tr, va = edge["train"], edge["valid"]
            return (edge.get("statistical_gates_passed") is True and not
                    any(not math.isfinite(float(v)) for v in
                        (tr["roi"], va["roi"], va["wilson_lb"]))
                    and tr["n"] >= GATES.min_n_train and va["n"] >= GATES.min_n_valid
                    and tr["n_priced"] >= GATES.min_n_train
                    and va["n_priced"] >= GATES.min_n_valid
                    and tr["roi"] >= GATES.min_roi_train and va["roi"] >= GATES.min_roi_valid
                    and va["wilson_lb"] >= .5)
        except (KeyError, TypeError, ValueError):
            return False

    if (report.get("status") != "mined_candidates" or report.get("mining_era") != "post_forebet"
            or report["as_of_exclusive"] > date.today().isoformat()):
        print("POST_FOREBET_ACTIVATION held: no completed-era candidate history")
        return False
    try:
        current = json.loads(OUT.read_text())
        if not isinstance(current, dict) or not isinstance(current.get("edges"), list):
            raise ValueError("registry has no edges")
    except (OSError, ValueError, TypeError):
        print("POST_FOREBET_ACTIVATION held: incumbent registry missing/unreadable")
        return False
    accepted = []
    for edge in report["edges"]:
        if not passed(edge):
            continue
        edge = deepcopy(edge)
        identity = contract_identity(edge)
        # Status is decided in the merge below: preserved incumbents keep
        # theirs, new entries become shadow (probation) — never instant
        # certifications off a retro sliding window.
        edge.update(contract_schema=SCHEMA, contract_id=identity, rule=identity, view=identity,
                    where="1=1", research_rule=edge["rule"],
                    mining_window={k: report[k] for k in ("start", "split", "as_of_exclusive")},
                    activated_as_of=date.today().isoformat())
        validate_contract(edge)
        accepted.append(edge)
    incumbents = {e.get("contract_id"): e for e in current["edges"]
                  if e.get("contract_schema") == SCHEMA}
    shadow_incumbents = [e for e in incumbents.values() if e.get("status") == "shadow"]
    today = date.today().isoformat()
    # An aged bench is a reason to write even with nothing else to do:
    # age-out must not stall through a no-pass drought (it is wall-clock
    # evidence, not a retro-window verdict).
    if (not accepted and not shadow_incumbents
            and not any(_bench_age_due(e, today) for e in current["edges"])):
        print("POST_FOREBET_ACTIVATION held: zero priced statistical passes; incumbent preserved")
        return False
    if accepted:
        # Refuse the whole write on a predicate/statistics mismatch, not partial
        # publication that could disguise a migration bug as missing coverage.
        available = recreate_contract_views(con, accepted, as_of=report["as_of_exclusive"])
        for edge in accepted:
            if edge["view"] not in available:
                raise RuntimeError("post-Forebet contract recreation unavailable")
            check = evaluate(con, edge["rule"], edge["view"], edge["where"], report["split"], edge["market"])
            if any(check[p] != edge[p] for p in ("train", "valid")) or check["status"] != "certified":
                raise RuntimeError("post-Forebet contract recreation statistics mismatch")
    merged = []
    revalidations = {}
    grace_days = _revalidation_grace_days()
    grace_kept = grace_demoted = 0
    if not accepted:
        # Systemic no-pass day: preserve the registry exactly as-is (no
        # grace accounting, no contract migration). Shadow probation and
        # the wall-clock bench age-out below are the only things that may
        # still change, because neither depends on today's retro window.
        merged = [deepcopy(e) for e in current["edges"]]
    else:
        # Significance-at-entry plus one probation slot per recipe family:
        # among fresh passers with no serving/probation incumbent in the
        # family, only the highest-threshold variant may enter shadow.
        entry_champions = {}
        for edge in accepted:
            incumbent = incumbents.get(edge["contract_id"])
            if incumbent and incumbent.get("status") in ("certified", "benched", "shadow"):
                continue  # preservation path, not a new entry
            if not _entry_significant(edge):
                continue
            family = _family_key(edge)
            if any(_family_key(other) == family
                   and other.get("contract_schema") == SCHEMA
                   and other.get("status") in ("certified", "shadow", "benched")
                   for other in incumbents.values()):
                continue  # family already represented in the serving/probation fleet
            champion = entry_champions.get(family)
            if champion is None or edge["threshold"] > champion["threshold"]:
                entry_champions[family] = edge
        for edge in accepted:
            incumbent = incumbents.get(edge["contract_id"])
            snapshot = report.get("input_snapshot")
            if snapshot:
                import hashlib
                identity = hashlib.sha256(json.dumps(snapshot, sort_keys=True).encode()).hexdigest()
                edge["input_snapshot_id"] = identity
                edge["input_verification_status"] = "reproduced_at_activation"
            if incumbent and incumbent.get("status") in ("certified", "benched", "shadow"):
                validate_contract(incumbent)
                if snapshot:
                    # Today's rows reproduce today's check, not an incumbent's
                    # preserved historical training baseline or activation clock.
                    revalidations[edge["contract_id"]] = {
                        "input_snapshot_id": identity, "train": edge["train"], "valid": edge["valid"],
                        "mining_window": edge["mining_window"], "status": "reproduced_at_revalidation"}
                edge = deepcopy(incumbent)
                # A passing day ends any revalidation grace streak cleanly. The
                # streak is stored by absence: popping (never writing) keeps a
                # re-accepted incumbent byte-identical to its preserved baseline,
                # and a benched incumbent is never touched at all. A shadow
                # incumbent keeps its probation clock and stored entry stats:
                # its decision comes from forward legs, not today's window.
                if edge.get("status") not in ("benched", "shadow"):
                    edge.pop("revalidation_failures", None)
                    edge.pop("revalidation_grace_days", None)
                    edge.pop("last_revalidation_check", None)
                    if edge.get("holds") == ["revalidation_grace_active"]:
                        edge["holds"] = []
            elif entry_champions.get(_family_key(edge)) is edge:
                # New entry: probation, never instant certification. The
                # recipe already cleared every retro gate plus
                # significance-at-entry; forward legs decide serving.
                edge.update(status="shadow", holds=["shadow_forward_pending"],
                            shadow_started_as_of=today,
                            decay={"verdict": "WATCH",
                                   "reason": "shadow probation; forward legs decide promotion"},
                            price_basis="retrospective_same_side_donor; "
                                        "live prices require existing evidence gates")
            else:
                # Entry withheld (insignificant validation ROI, a duplicate
                # threshold of the same recipe, or the family already
                # serving). Preserve any research entry exactly; a fresh
                # passer with no entry is simply not persisted.
                if incumbent:
                    edge = deepcopy(incumbent)
                else:
                    continue
            merged.append(edge)
        included = {e["contract_id"] for e in merged}
        for incumbent in current["edges"]:
            if incumbent.get("contract_schema") == SCHEMA and incumbent.get("contract_id") not in included:
                # Never erase a bench. A formerly accepted recipe that lost its
                # priced/sample gate is disabled, not served on yesterday's proof.
                held = deepcopy(incumbent)
                if held.get("status") == "benched":
                    merged.append(held)
                    continue
                if held.get("status") != "certified":
                    # Already-demoted/retired research entries (and shadow
                    # entries whose fresh passer failed today) are never
                    # revived here: re-certification happens only through
                    # today's gates or forward probation.
                    merged.append(held)
                    continue
                failures = int(held.get("revalidation_failures") or 0) + 1
                held["revalidation_failures"] = failures
                held["last_revalidation_check"] = today
                if failures < grace_days:
                    # One sub-zero sliding-window day must not silence a contract
                    # whose stored evidence still passes; keep it served under an
                    # explicit watch hold for this run.
                    held.update(status="certified",
                                holds=["revalidation_grace_active"],
                                revalidation_grace_days=grace_days)
                    grace_kept += 1
                else:
                    held.update(status="candidate",
                                holds=["current_revalidation_not_passed"])
                    held.pop("revalidation_grace_days", None)
                    grace_demoted += 1
                merged.append(held)
            elif incumbent.get("contract_schema") != SCHEMA:
                from edgefactory.phase5_registry_guard import is_ml_rule
                if not is_ml_rule(incumbent.get("rule")):
                    retired = deepcopy(incumbent)
                    if retired.get("status") != "benched":
                        retired.update(status="retired", retirement_reason="post_forebet_contract_migration")
                    merged.append(retired)
    # Age out benches so a recipe family is not locked for life: the entry
    # cap counts benched members, and a decay bench is eventually
    # inevitable for every serving recipe - without this, each family gets
    # one lifetime of service and then closes forever. The bench record
    # itself is never erased (benched_at/benched_reason/decay stay on the
    # entry); only the status migrates, and re-entry then happens only
    # through today's gates or forward probation, never on the old proof.
    # Runs on EVERY path, no-pass days included: age is wall-clock evidence,
    # never a retro-window verdict (same rule as shadow probation).
    bench_aged = False
    for entry in merged:
        if _bench_age_due(entry, today):
            entry.update(status="retired", retirement_reason="bench_aged_out")
            bench_aged = True
    # Forward probation decides shadow contracts, on forward legs only. This
    # runs even on a systemic no-pass day: untouched evidence must not stall
    # because the retro window had a bad day.
    shadow_counts, shadow_changed = _advance_shadow_contracts(
        con, merged, as_of=report["as_of_exclusive"], today=today)
    if not accepted and not shadow_changed and not bench_aged:
        print("POST_FOREBET_ACTIVATION held: zero priced statistical passes; "
              "shadow probation unchanged; incumbent preserved")
        return False
    payload = deepcopy(current)
    payload.update(operating_contract=SCHEMA, edges=merged,
                   post_forebet_validation={k: report[k] for k in
                       ("start", "split", "as_of_exclusive", "gates", "limitations")})
    if revalidations:
        payload.setdefault("contract_revalidations", {}).update(revalidations)
    if report.get("input_snapshot"):
        import hashlib
        snapshot = report["input_snapshot"]
        identity = hashlib.sha256(json.dumps(snapshot, sort_keys=True).encode()).hexdigest()
        payload.setdefault("input_snapshots", {})[identity] = snapshot
    safe, _ = preserve_live_ml_payload(payload, current)
    _atomic_registry_write(OUT, safe)
    operational = {e.get("contract_id"): e for e in safe["edges"] if e.get("contract_schema") == SCHEMA}
    for edge in report["edges"]:
        if not passed(edge):
            continue
        identity = contract_identity(edge)
        if identity in operational:
            live = operational[identity]
            edge["operational_contract_id"] = identity
            edge["activation_status"] = live["status"]
            edge["holds"] = ([] if live["status"] == "certified"
                             else ["operational_shadow_pending"] if live["status"] == "shadow"
                             else ["operational_contract_benched"])
    print(f"POST_FOREBET_ACTIVATION statistical_passers={len(accepted)}; "
          f"serving_certified={sum(e.get('status') == 'certified' for e in operational.values())}; "
          f"shadow: promoted={shadow_counts['promoted']} failed={shadow_counts['failed']} "
          f"expired={shadow_counts['expired']}; "
          f"revalidation_grace: kept={grace_kept} demoted={grace_demoted} "
          f"days={grace_days}; model/benches preserved")
    return True


def _publish_remine_results(payload):
    """Expose research passes without requiring an artifact download.

    Numbered notice batches are readable via the checks API; the human summary
    is a second view of the same report, never a serving/activation registry.
    """
    passed = [e for e in payload["edges"] if e["statistical_gates_passed"]]
    receipt = {key: value for key, value in payload.items() if key != "edges"}
    receipt.update(source_rows={s: c["rows"] for s, c in payload["sources"].items()},
                   tested_rules=len(payload["edges"]), statistical_gates_passed=len(passed))
    summary = ["## Post-Forebet re-mine — research only",
               "These passes are not approved live rules. Shared fixtures and searched "
               "thresholds are not independent forward evidence; donor-price ROI is retrospective.",
               "```json", json.dumps(receipt, sort_keys=True, indent=2), "```",
               "### Passing candidates",
               "Train/validation cells: n / priced n / hit / ROI / Wilson lower bound.",
               "| Rule | Train | Validation | Remaining holds |",
               "| --- | --- | --- | --- |"]
    summary_size = sum(len(line.encode("utf-8")) + 1 for line in summary)
    for edge in passed:
        cells = [str(edge["rule"])]
        for period in ("train", "valid"):
            stats = edge[period]
            cells.append(" / ".join(str(stats.get(k)) for k in
                                    ("n", "n_priced", "hit", "roi", "wilson_lb")))
        cells.append(", ".join(edge["holds"]))
        line = "| " + " | ".join(c.replace("|", "&#124;").replace("\n", " ").replace("\r", " ")
                                  for c in cells) + " |"
        summary_size += len(line.encode("utf-8")) + 1
        if summary_size > 900_000:  # GitHub caps a step summary at 1 MiB.
            summary.append("Summary table shortened; ALL passing candidates remain in the numbered check annotations.")
            break
        summary.append(line)
    if not passed:
        summary.append("No candidates passed the statistical and priced-sample gates.")
    summary.append("Full passing-candidate records, including electorates, strategies, thresholds "
                   "and holds, are in the numbered Post-Forebet passing candidates check annotations.")
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        try:
            with open(summary_path, "a", encoding="utf-8") as handle:
                handle.write("\n" + "\n\n".join(summary[:7]) + "\n" + "\n".join(summary[7:]) + "\n")
        except OSError as exc:
            print(f"Could not write GitHub step summary ({type(exc).__name__}); research report retained.")

    if os.environ.get("GITHUB_ACTIONS") != "true":
        for edge in passed:
            print("Passing research candidate: " + json.dumps(edge, sort_keys=True))
        return

    def notice(title, data):
        # Only research statistics enter this transport, never environment or
        # credentials. Production truncates messages at 4096 characters and
        # short numeric configuration secrets can mask ordinary metrics. Use
        # compressed uppercase A-P hex so those masks do not corrupt numbers.
        # Decode: A-P -> 0-f, bytes.fromhex, zlib.decompress, json.loads.
        raw = json.dumps(data, sort_keys=True, separators=(",", ":")).encode("utf-8")
        encoded = zlib.compress(raw).hex().translate(
            str.maketrans("0123456789abcdef", "ABCDEFGHIJKLMNOP"))
        chunks = [encoded[i:i + 2800] for i in range(0, len(encoded), 2800)]
        for index, chunk in enumerate(chunks, 1):
            packet = {"encoding": "zlib-base16-ap", "chunk": index,
                      "chunks": len(chunks), "data": chunk}
            print(f"::notice title={title} fragment {index}/{len(chunks)}::" + json.dumps(packet))

    notice("Post-Forebet re-mine", receipt)
    batches, batch, size = [], [], 0
    for edge in passed:
        length = len(json.dumps(edge, sort_keys=True).replace("%", "%25").encode("utf-8")) + 1
        if batch and size + length > 45_000:  # Bound intermediate records; notice() fragments the transport.
            batches.append(batch)
            batch, size = [], 0
        batch.append(edge)
        size += length
    if batch:
        batches.append(batch)
    for index, batch in enumerate(batches, 1):
        notice(f"Post-Forebet passing candidates {index}/{len(batches)}",
               {"part": index, "parts": len(batches), "research_only": True,
                "passing_candidates": batch})


def _default_split(as_of: str) -> str:
    """Sliding certification boundary: as-of minus DEFAULT_VALIDATION_WINDOW_DAYS."""
    return (date.fromisoformat(as_of)
            - timedelta(days=DEFAULT_VALIDATION_WINDOW_DAYS)).isoformat()


def main():
    ap = argparse.ArgumentParser(description="Re-mine current non-Forebet electorates using retained data only")
    ap.add_argument("--activate", action="store_true", help="publish re-created validated contracts to existing registry")
    ap.add_argument("--start", default=POST_FOREBET_START)
    ap.add_argument("--as-of", default=date.today().isoformat(), help="exclusive; never include the incomplete current day")
    ap.add_argument("--split", default=None, help=f"chronological train/validation boundary (default: as-of minus {DEFAULT_VALIDATION_WINDOW_DAYS} days)")
    ap.add_argument("--output", type=Path, default=RESEARCH_OUT)
    args = ap.parse_args()
    try:
        for value in (args.start, args.as_of, args.split or args.as_of):
            if date.fromisoformat(value).isoformat() != value:
                raise ValueError("dates must be ISO YYYY-MM-DD")
        split = args.split or _default_split(args.as_of)
    except ValueError as exc:
        ap.error(str(exc))
    if args.output.resolve() == OUT.resolve():
        ap.error("the re-mine output cannot overwrite the operational registry")
    if not POST_FOREBET_START <= args.start < split < args.as_of:
        ap.error("require 2026-06-13 <= start < split < as-of")
    if DB.exists():
        con = duckdb.connect(str(DB), read_only=True)
    else:
        from edgefactory.warehouse import connect
        con = connect()  # Existing CSV views; no fetch, rebuild or operational write.
    try:
        payload = remine_current_sources(con, start=args.start, split=split, as_of=args.as_of)
        if args.activate:
            activated = activate_post_forebet_contracts(con, payload)
            payload["activation"] = "validated_contracts_published" if activated else "held; incumbent preserved"
    finally:
        con.close()
    _atomic_registry_write(args.output, payload)
    print(f"Post-Forebet re-mine: {args.start} <= train < {split} <= validation < {args.as_of}")
    for source, coverage in payload["sources"].items():
        print(f"  {source}: {coverage['status']} rows={coverage['rows']}")
    for market, coverage in payload["markets"].items():
        print(f"  {market}: usable_votes={coverage['usable_votes']} tested_rules={coverage['tested_rules']}")
    print(f"Status: {payload['status']}")
    print(f"Candidate tests: {len(payload['edges'])}; statistical gates passed: "
          f"{sum(e['statistical_gates_passed'] for e in payload['edges'])}")
    print(f"Report: {args.output}. Activation: {payload['activation']}")
    _publish_remine_results(payload)


def _print_k_coverage_diagnostic() -> None:
    """Read-only Phase 5 K coverage report, printed in every miner run.

    The forward era's 32-column contract is fed by sources that are partly
    dark; this block says which ones, and when a candidate fit becomes due, so
    a returning feed is visible in the log the day it lands. It runs the same
    read-only explain path as ``fit_phase5_candidate.py --explain`` and can
    never affect the mine — diagnostics, not pipeline state.
    """
    script = Path(__file__).resolve().parent / "fit_phase5_candidate.py"
    if not script.exists():
        return
    print("\n--- Phase 5 K-contract coverage (read-only) ---")
    # Resolve imports and relative localdata paths from the repo root, not from
    # whatever cwd the miner happened to be launched in.
    root = script.parent.parent
    env = dict(os.environ)
    existing_path = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = str(root / "src") + (os.pathsep + existing_path if existing_path else "")
    try:
        proc = subprocess.run(
            [sys.executable, str(script), "--explain"],
            capture_output=True, text=True, timeout=180, cwd=str(root), env=env,
        )
    except Exception as exc:  # pragma: no cover - diagnostics must never gate
        print(f"(K coverage diagnostic skipped: {type(exc).__name__})")
        return
    output = (proc.stdout or "").strip()
    if output:
        print(output)
    if proc.returncode not in (0, 1, 2, 3, 4) and proc.stderr:
        print(f"(explain exited {proc.returncode}) {proc.stderr.strip()[:400]}")


if __name__ == "__main__":
    main()
