"""BetExplorer schema-2 detail-ledger fixtures.

Shared by the price-admission and board tests. These used to live in the
enhancement-lane pricing tests; the lane is retired but the ledger reader is
not, so the builders live here and say nothing about the lane.
"""
from __future__ import annotations

import csv
import gzip
import json

import pytest

class _StubCon:
    """Connection stub: every lookup returns nothing (no network, no local data)."""

    def execute(self, *a, **k):
        class _R:
            def fetchone(self_inner):
                return None

            def fetchall(self_inner):
                return []

        return _R()


BE_DAY = "2026-10-12"
BE_HOME, BE_AWAY = "Coventry", "Newcastle Utd"


def _be_key():
    from edgefactory.util import norm_team
    return (norm_team(BE_HOME), norm_team(BE_AWAY))


def _be_row(book, line, odds, *, best=False, created=None):
    return {"bookmaker": book, "bookmaker_id": None, "line": line, "source": "table",
            "odds": list(odds), "pos": [None] * len(odds),
            "created": list(created or [None] * len(odds)),
            "movement": [None] * len(odds), "best": best}


def _be_block(columns, lines, rows):
    return {"columns": list(columns), "lines": list(lines), "rows": list(rows),
            "rows_count": len(rows), "named_rows": len(rows),
            "bookmakers": sorted({row["bookmaker"] for row in rows}),
            "average": None, "average_by_line": None}


def _be_fixture(markets, *, home=BE_HOME, away=BE_AWAY, league="England: Premier League"):
    return {"event_id": "tW4rOkzg", "match_url": "https://www.betexplorer.com/x/",
            "kickoff": "21:00", "data_dt": [12, 10, 2026, 21, 0], "home": home, "away": away, "league": league,
            "captured_at": f"{BE_DAY}T06:00:00+00:00", "page_param": "1",
            "best_1x2": {"odd1": 3.10, "oddx": 3.60, "odd2": 2.20},
            "markets": markets, "market_failures": [], "page": None}


def _write_be_ledger(root, fixtures, *, day=BE_DAY, schema=2):
    ld = root / "localdata"
    ld.mkdir(parents=True, exist_ok=True)
    path = ld / f"betexplorer_match_detail_{day}.json"
    path.write_text(json.dumps({"schema": schema, "date": day,
                                "captured_at": f"{day}T09:05:00+00:00",
                                "fixtures": fixtures}))
    _write_be_witness(root, fixtures.values())
    return path


def _write_be_witness(root, fixtures):
    # Synthetic provider observations, deliberately separate from BE's page.
    rows = [{"source": "oddspapi", "source_type": "odds", "sport": "soccer",
             "home": f["home"], "away": f["away"], "kickoff": f"{BE_DAY}T20:00:00Z",
             "captured_at": f"{BE_DAY}T05:30:00Z"} for f in fixtures]
    if rows:
        with gzip.open(root / "localdata" / "oddspapi_odds_2026-10.csv.gz", "wt", newline="") as fh:
            writer = csv.DictWriter(fh, fieldnames=list(rows[0]))
            writer.writeheader()
            writer.writerows(rows)


def _be_pick(market, **kw):
    base = {"home": BE_HOME, "away": BE_AWAY, "date": BE_DAY,
            "match": f"{BE_HOME} vs {BE_AWAY}", "recommended_enhancement": market,
            "enhancement_probability": 0.62, "kickoff_utc": f"{BE_DAY}T20:00:00Z",
            "as_of": f"{BE_DAY}T06:30:00Z"}
    base.update(kw)
    return base


FULL_BE_MARKETS = {
    "1x2": _be_block(["1", "X", "2"], ["0"], [_be_row("Stake.com", "0", [3.10, 3.60, 2.20])]),
    "ou": _be_block(["Over", "Under"], ["2.50"], [_be_row("Stake.com", "2.50", [3.40, 1.30],
                                                          best=True)]),
    "bts": _be_block(["Yes", "No"], ["0"], [_be_row("bet365.us", "0", [1.57, 2.25])]),
    "dc": _be_block(["1X", "12", "X2"], ["0"], [_be_row("bet365.us", "0", [1.26, 1.36, 2.05])]),
}


