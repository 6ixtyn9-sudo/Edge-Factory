"""Tests for the first-seen bet-time price repair (existing-machinery backfill).

ZuluBet repairs read the tracked capture archives; Forebet repairs call the
existing source adapter for historical dates only, cached under localdata/.
"""

from __future__ import annotations

import csv
import gzip
from datetime import date
from pathlib import Path

import pytest

from edgefactory import ml_fade_price_backfill as bp
from edgefactory.fade import FADE_FAMILY, PARENT_FAMILY

TODAY = date(2026, 12, 18)
NOW = "2026-12-18T09:00:00+02:00"


def _row(day: str, *, home: str = "Chelsea", away: str = "Bournemouth",
         pick: str = "home", family: str = FADE_FAMILY,
         status: str = "settled", zb=None, fb=2.0) -> dict:
    return {
        "schema": 1,
        "family": family,
        "parent_family": PARENT_FAMILY if family == FADE_FAMILY else family,
        "date": day,
        "home": home,
        "away": away,
        "pick": pick,
        "status": status,
        "first_odds_zulubet": zb,
        "first_odds_forebet": fb,
    }


def _ledger(rows: list[dict]) -> dict:
    return {"schema": 1, "rows": rows}


def _write_zulubet_archive(root: Path, rows: list[dict],
                           name: str = "zulubet_2026-10.csv.gz") -> None:
    local = root / "localdata"
    local.mkdir(parents=True, exist_ok=True)
    cols = ["date", "kickoff", "league", "home", "away",
            "p1", "px", "p2", "tip", "odd1", "oddx", "odd2", "hs", "gs"]
    with gzip.open(local / name, "wt", encoding="utf-8", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=cols)
        w.writeheader()
        for r in rows:
            w.writerow({c: r.get(c, "") for c in cols})


def _run(ledger: dict, root: Path, **kw):
    return bp.run(ledger, today=TODAY, now=NOW, root=root, **kw)


# ---------------------------------------------------------------- zulubet


def test_zulubet_fills_from_tracked_archive(tmp_path):
    _write_zulubet_archive(tmp_path, [
        {"date": "2026-10-10", "home": "Chelsea", "away": "Bournemouth",
         "odd1": "1.70", "oddx": "4.25", "odd2": "4.50"},
    ])
    ledger = _ledger([_row("2026-10-10")])
    stats = _run(ledger, tmp_path)
    assert stats["changed"] is True
    assert ledger["rows"][0]["first_odds_zulubet"] == 1.70
    assert ledger["rows"][0][bp.BACKFILL_MARKER] == NOW
    assert stats["filled"]["zulubet"] == 1


def test_zulubet_late_kickoff_comes_from_next_day_page(tmp_path):
    # Page D serves [D-1 18:00, D 18:00): an evening fixture dated D is
    # archived under page date D+1.
    _write_zulubet_archive(tmp_path, [
        {"date": "2026-10-11", "home": "Chelsea", "away": "Bournemouth",
         "odd1": "1.80", "oddx": "4.00", "odd2": "4.20"},
    ])
    ledger = _ledger([_row("2026-10-10")])
    stats = _run(ledger, tmp_path)
    assert stats["changed"] is True
    assert ledger["rows"][0]["first_odds_zulubet"] == 1.80


def test_zulubet_never_overwrites_existing_first_seen(tmp_path):
    _write_zulubet_archive(tmp_path, [
        {"date": "2026-10-10", "home": "Chelsea", "away": "Bournemouth",
         "odd1": "1.70", "oddx": "4.25", "odd2": "4.50"},
    ])
    ledger = _ledger([_row("2026-10-10", zb=3.5)])
    stats = _run(ledger, tmp_path)
    assert stats["changed"] is False
    assert ledger["rows"][0]["first_odds_zulubet"] == 3.5
    assert bp.BACKFILL_MARKER not in ledger["rows"][0]


def test_zulubet_missing_fixture_counts_not_found(tmp_path):
    _write_zulubet_archive(tmp_path, [
        {"date": "2026-10-10", "home": "Arsenal", "away": "Leeds",
         "odd1": "1.41", "oddx": "4.76", "odd2": "7.54"},
    ])
    ledger = _ledger([_row("2026-10-10")])
    stats = _run(ledger, tmp_path)
    assert stats["changed"] is False
    assert stats["not_found"] == 1
    assert ledger["rows"][0]["first_odds_zulubet"] is None


def test_zulubet_draw_pick_uses_oddx(tmp_path):
    _write_zulubet_archive(tmp_path, [
        {"date": "2026-10-10", "home": "Chelsea", "away": "Bournemouth",
         "odd1": "1.70", "oddx": "4.25", "odd2": "4.50"},
    ])
    ledger = _ledger([_row("2026-10-10", family=PARENT_FAMILY, pick="draw")])
    _run(ledger, tmp_path)
    assert ledger["rows"][0]["first_odds_zulubet"] == 4.25


def test_zulubet_ambiguous_identity_fails_closed(tmp_path):
    # The same fixture spelled two ways that both keyset-match: skip loudly.
    _write_zulubet_archive(tmp_path, [
        {"date": "2026-10-10", "home": "Chelsea", "away": "Bournemouth",
         "odd1": "1.70", "oddx": "4.25", "odd2": "4.50"},
        {"date": "2026-10-11", "home": "Chelsea FC", "away": "Bournemouth",
         "odd1": "1.75", "oddx": "4.10", "odd2": "4.40"},
    ])
    ledger = _ledger([_row("2026-10-10")])
    stats = _run(ledger, tmp_path)
    assert stats["changed"] is False
    assert stats["ambiguous"] == 1
    assert ledger["rows"][0]["first_odds_zulubet"] is None


# ---------------------------------------------------------------- forebet


def _forebet_rows(day: str, *, teams=(("Chelsea", "Bournemouth"),)) -> list[dict]:
    return [
        {"date": day, "home": h, "away": a,
         "odd1": "1.70", "oddx": "4.25", "odd2": "4.50"}
        for h, a in teams
    ]


def test_forebet_fills_via_existing_adapter_and_caches(tmp_path):
    calls: list[str] = []

    def fetcher(day: str) -> list[dict]:
        calls.append(day)
        return _forebet_rows(day)

    ledger = _ledger([_row("2026-10-10", zb=2.0, fb=None)])
    stats = _run(ledger, tmp_path, fetchers={"forebet": fetcher})
    assert stats["changed"] is True
    assert ledger["rows"][0]["first_odds_forebet"] == 1.70
    assert calls == ["2026-10-10"]
    cache = tmp_path / bp.CACHE_DIRNAME / "forebet" / "2026-10-10.json"
    assert cache.exists()

    # Second run: cache serves the page — no fetch at all.
    ledger2 = _ledger([_row("2026-10-10", zb=2.0, fb=None)])
    stats2 = _run(ledger2, tmp_path,
                  fetchers={"forebet": lambda d: pytest.fail("refetched")})
    assert stats2["fetches"] == 0
    assert ledger2["rows"][0]["first_odds_forebet"] == 1.70


def test_forebet_future_dates_are_never_fetched(tmp_path):
    calls: list[str] = []
    ledger = _ledger([_row("2026-12-18", fb=None), _row("2026-12-19")])
    stats = _run(ledger, tmp_path,
                 fetchers={"forebet": lambda d: (calls.append(d) or [])})
    assert calls == []
    assert stats["deferred"] == 2
    assert stats["fetches"] == 0


def test_forebet_neighbour_days_only_for_residual_rows(tmp_path):
    calls: list[str] = []

    def fetcher(day: str) -> list[dict]:
        calls.append(day)
        # Primary day misses the fixture; the neighbouring day has it.
        if day != "2026-10-20":
            return []
        return _forebet_rows(day, teams=(("Chelsea", "Bournemouth"),))

    ledger = _ledger([_row("2026-10-21", zb=2.0, fb=None)])
    stats = _run(ledger, tmp_path, fetchers={"forebet": fetcher})
    assert stats["changed"] is True
    assert ledger["rows"][0]["first_odds_forebet"] == 1.70
    assert "2026-10-21" in calls and "2026-10-20" in calls
    # The far neighbour was fetched only because it is a neighbour of a
    # residual date — bounded, not every date in the ledger.
    assert set(calls) <= {"2026-10-21", "2026-10-20", "2026-10-22"}


def test_forebet_fetch_failure_is_visible_and_retried(tmp_path):
    def boom(day: str) -> list[dict]:
        raise RuntimeError("relay down")

    ledger = _ledger([_row("2026-10-10", zb=2.0, fb=None)])
    stats = _run(ledger, tmp_path, fetchers={"forebet": boom})
    assert stats["fetch_failures"] == 1
    assert stats["capped"] == 1
    assert stats["changed"] is False

    # Next run retries and succeeds.
    stats2 = _run(ledger, tmp_path,
                  fetchers={"forebet": lambda d: _forebet_rows(d)})
    assert stats2["fetch_failures"] == 0
    assert ledger["rows"][0]["first_odds_forebet"] == 1.70


def test_forebet_absent_fixture_counts_not_found_after_neighbours(tmp_path):
    ledger = _ledger([_row("2026-10-10", zb=2.0, fb=None)])
    stats = _run(ledger, tmp_path, fetchers={"forebet": lambda d: []})
    assert stats["not_found"] == 1
    assert stats["changed"] is False


# ------------------------------------------------------------------ stats


def test_coverage_counts_only_settled_fade_rows(tmp_path):
    _write_zulubet_archive(tmp_path, [
        {"date": "2026-10-10", "home": "Chelsea", "away": "Bournemouth",
         "odd1": "1.70", "oddx": "4.25", "odd2": "4.50"},
    ])
    ledger = _ledger([
        _row("2026-10-10"),                      # settled, will fill
        _row("2026-10-09", status="unmatched"),  # excluded from coverage
        _row("2026-10-08", zb=2.5),              # settled, already priced
        _row("2026-10-07", zb=3.5),              # settled, already priced
    ])
    stats = _run(ledger, tmp_path)
    # settled denominator = 3 (unmatched excluded): 2 -> 3 priced.
    assert stats["coverage"]["zulubet"]["before"] == (2, 3)
    assert stats["coverage"]["zulubet"]["after"] == (3, 3)


def test_format_line_reports_both_sources(tmp_path):
    ledger = _ledger([_row("2026-10-10")])
    stats = _run(ledger, tmp_path, fetchers={"forebet": lambda d: []})
    line = bp.format_line(stats)
    assert line.startswith("ml-fade price backfill:")
    assert "zulubet" in line and "forebet" in line
    assert "not_found=" in line


def test_bad_identity_rows_are_counted_not_crashed(tmp_path):
    _write_zulubet_archive(tmp_path, [
        {"date": "2026-10-10", "home": "Chelsea", "away": "Bournemouth",
         "odd1": "1.70", "oddx": "4.25", "odd2": "4.50"},
    ])
    row = _row("2026-10-10")
    row["home"] = ""
    ledger = _ledger([row])
    stats = _run(ledger, tmp_path)
    assert stats["bad_identity"] == 1
    assert stats["changed"] is False


def test_eval_wiring_present():
    """The eval maintenance step must expose the backfill band."""
    # scripts/ is not a package: assert the source wiring text instead.
    src = (Path(__file__).resolve().parent.parent
           / "scripts" / "ml_fade_research_eval.py").read_text(encoding="utf-8")
    assert "ml_fade_price_backfill" in src
    assert "price_backfill.run(" in src
