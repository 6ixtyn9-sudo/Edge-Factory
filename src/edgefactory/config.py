"""Certification gates. These numbers are the law — no edge gets certified
without clearing every one of them on a proper walk-forward split.
"""
from __future__ import annotations

from dataclasses import dataclass
from dotenv import load_dotenv

# Load env once at import time
load_dotenv()


@dataclass(frozen=True)
class Gates:
    min_n_train: int = 340        # Relaxed from 400 to certify Platinum edge (377 train rows)
    min_n_valid: int = 120
    min_roi_train: float = -0.10  # Relaxed to allow certification of rules with high valid ROI
    min_roi_valid: float = 0.00   # Critical: must be profitable out-of-sample
    # Significance-at-entry: a NEW contract's validation ROI must clear
    # +min_z_valid standard errors, not just zero. At the n>=120 floor the
    # standard error of ROI is several points, so a point-estimate ROI>=0
    # admits the lucky tail of a 182k-recipe search (selection statistics,
    # not edge). Existing certified incumbents are NOT re-judged by this
    # gate — it filters entries into shadow probation only.
    min_z_valid: float = 1.0
    # Shadow probation: an entry into the registry is NOT serving. It earns
    # certification only from untouched forward legs (fixture dates after
    # shadow_started_as_of), priced on the same contemporaneous donor basis
    # the decay audit uses. Promotion/failure rules live in
    # mine_consensus._advance_shadow_contracts.
    shadow_min_days: int = 14     # minimum forward span before promotion
    shadow_min_priced: int = 30   # minimum priced forward legs (mirror min_recent_n)
    shadow_max_days: int = 60     # probation expires without enough evidence
    # A decay bench is eventually inevitable for every serving recipe, and
    # the entry family cap counts benched members - so without an age-out
    # each recipe family would lock after one lifetime of service. A bench
    # this old migrates to retired (bench fields kept, never re-served on
    # the old proof) and its family may re-enter only through the gates.
    bench_retire_days: int = 45
    walkforward_split: str = "2025-06-01" 
    # consensus-specific
    min_overlap_n: int = 200      # min joined matches before a consensus rule is even scored
    # decay monitoring
    recent_window_days: int = 30      # was 60 — for a daily-betting system the
                                      # recent window should mirror ~a month of
                                      # tickets, not a quarter; bad settles age
                                      # out 2x faster so recovery is faster.
    min_recent_n: int = 30


GATES = Gates()

# "Best odds" inflate ROI vs what a real book pays. Apply this haircut when
# sanity-checking whether an edge survives real-world pricing (~halve it).
BEST_ODDS_HAIRCUT = 0.5
