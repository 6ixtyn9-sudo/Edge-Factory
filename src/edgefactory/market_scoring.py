"""What counts as a HIT for a settled market, from the regulation score.

One definition, shared: an operator-verified result is re-graded from it, and
the research audits price a market from it. Score-only — no prices, no
registry, no lane. Extracted 2026-11-30 from the retired registry, whose
floors/pricing/board are gone.
"""
from __future__ import annotations


def market_hit(market: str, selection: str, hs: int, gs: int) -> bool | None:
    if hs is None or gs is None:
        return None
    sel = selection.lower()
    if market == "match_over_15":
        # FIX-2 (2026-08-03, Addendum 12): plain-market scoring. The promised %
        # rendered for this market and the price captured for it are both the
        # PLAIN total, so the hit must be selection-independent. The removed
        # Win+Over combo branches measured a different market than the one
        # priced, deflating every hit-rate (and any future registry
        # certification) built on them.
        return (hs + gs) >= 2
    elif market == "match_over_25":
        # FIX-2: plain-market scoring (see match_over_15).
        return (hs + gs) >= 3
    elif market == "match_under_15":
        return (hs + gs) <= 1
    elif market == "match_under_25":
        return (hs + gs) <= 2
    elif market == "match_under_35":
        return (hs + gs) <= 3
    elif market == "btts_yes":
        # FIX-2: plain-market scoring (see match_over_15).
        return hs > 0 and gs > 0
    elif market == "btts_no":
        return hs == 0 or gs == 0
    elif market in ("team_over_05", "home_over_05"):
        return hs >= 1 if (market == "home_over_05" or sel == "home") else gs >= 1
    elif market in ("team_over_15", "home_over_15"):
        return hs >= 2 if (market == "home_over_15" or sel == "home") else gs >= 2
    elif market == "home_over_25":
        return hs >= 3
    elif market == "home_over_35":
        return hs >= 4
    elif market == "home_over_45":
        return hs >= 5
    elif market == "home_under_05":
        return hs == 0
    elif market == "home_under_15":
        return hs <= 1
    elif market == "home_under_25":
        return hs <= 2
    elif market == "home_under_35":
        return hs <= 3
    elif market == "home_under_45":
        return hs <= 4
    elif market == "away_over_05":
        return gs >= 1
    elif market == "away_over_15":
        return gs >= 2
    elif market == "away_over_25":
        return gs >= 3
    elif market == "away_over_35":
        return gs >= 4
    elif market == "away_over_45":
        return gs >= 5
    elif market == "away_under_05":
        return gs == 0
    elif market == "away_under_15":
        return gs <= 1
    elif market == "away_under_25":
        return gs <= 2
    elif market == "away_under_35":
        return gs <= 3
    elif market == "away_under_45":
        return gs <= 4
    elif market == "goal_range_0_1":
        return (hs + gs) in [0, 1]
    elif market == "goal_range_2_3":
        return (hs + gs) in [2, 3]
    elif market == "goal_range_4_5":
        return (hs + gs) in [4, 5]
    elif market == "goal_range_4_6":
        return (hs + gs) in [4, 5, 6]
    elif market == "goal_range_6_plus":
        return (hs + gs) >= 6
    elif market == "goal_range_7_plus":
        return (hs + gs) >= 7
    elif market == "exact_0":
        return (hs + gs) == 0
    elif market == "exact_1":
        return (hs + gs) == 1
    elif market == "exact_2":
        return (hs + gs) == 2
    elif market == "exact_3":
        return (hs + gs) == 3
    elif market == "exact_4":
        return (hs + gs) == 4
    elif market == "exact_5":
        return (hs + gs) == 5
    elif market == "match_over_05":
        return (hs + gs) >= 1
    elif market == "match_over_35":
        return (hs + gs) >= 4
    elif market == "match_over_45":
        return (hs + gs) >= 5
    elif market == "match_over_55":
        return (hs + gs) >= 6
    elif market == "match_under_05":
        return (hs + gs) == 0
    elif market == "match_under_45":
        return (hs + gs) <= 4
    elif market == "match_under_55":
        return (hs + gs) <= 5
    elif market == "double_chance":
        if sel == "home": # 1X
            return hs >= gs
        elif sel == "away": # X2
            return gs >= hs
        elif sel == "draw": # 12
            return hs != gs
    return None

