"""Smoke tests for the research-only in-house shadow model script.

The script is a research artifact: it must stay read-only, inherit the
form_intel no-lookahead guarantee, and keep its leakage-safe structure. These
tests pin the pure parts without touching the network or the repository state.
"""
from __future__ import annotations

import csv
import gzip
import importlib.util
from pathlib import Path

import numpy as np
import pytest

SPEC = importlib.util.spec_from_file_location(
    "research_inhouse_shadow",
    Path(__file__).resolve().parents[1] / "scripts" / "research_inhouse_shadow.py")
shadow = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(shadow)


def _write_csv_gz(path: Path, header: list[str], rows: list[list]) -> None:
    with gzip.open(path, "wt", newline="") as f:
        w = csv.writer(f)
        w.writerow(header)
        w.writerows(rows)


@pytest.fixture
def env():
    from edgefactory.form_intel import ResultsArchive

    def row(day, home, away, hs, gs):
        return {"date": day, "home": home, "away": away, "hs": hs, "gs": gs,
                "league": "L", "source": "test"}

    # 5 home wins + 1 draw for Alpha, 6 away wins for Alpha: >= MIN_HISTORY
    # on 2026-01-12+ and ppg strictly below the max so the fixture's own row
    # is provably excluded.
    rows = [row(f"2026-01-{d:02d}", "Alpha FC", "Omega FC", 2, 0) for d in range(1, 6)]
    rows.append(row("2026-01-06", "Alpha FC", "Omega FC", 1, 1))
    rows += [row(f"2026-01-{d:02d}", "Beta United", "Alpha FC", 0, 1) for d in range(7, 13)]
    archive = ResultsArchive(rows=rows)
    return archive, shadow.LeanForm(archive)


def test_fixture_features_use_only_strictly_prior_matches(env):
    archive, lean = env
    # The fixture under test is ON the archive (dated 2026-01-20): a real
    # pre-kickoff builder would read features before its result exists.
    fixture = {"date": "2026-01-20", "home": "Alpha FC", "away": "Omega FC",
               "hs": 3, "gs": 0, "league": "L", "source": "test"}
    feats = shadow.fixture_features(lean, archive, fixture)
    flipped = shadow.fixture_features(lean, archive, {**fixture, "hs": 0, "gs": 5})
    assert feats is not None and feats == flipped
    # And the fixture's own heavy home win must NOT appear in its own form.
    assert feats["home_ppg"] < 3.0


def test_fixture_features_require_history_on_both_sides(env):
    archive, lean = env
    early = {"date": "2026-01-03", "home": "Alpha FC", "away": "Omega FC",
             "hs": 1, "gs": 0, "league": "L", "source": "test"}
    assert shadow.fixture_features(lean, archive, early) is None


def test_temperature_fit_is_bounded_and_never_worse_than_t1():
    z = np.array([[2.0, 0.0, -2.0], [0.1, 0.0, -0.1], [0.2, 1.0, -0.5]])
    y = np.array([0, 1, 1])
    t = shadow.fit_temperature(z, y)
    assert 0.05 <= t <= 20.0
    assert shadow.nll_at(t, z, y) <= shadow.nll_at(1.0, z, y) + 1e-9


def test_price_and_event_indexes_join(tmp_path, monkeypatch):
    results_hdr = ["date", "kickoff", "country", "league", "home", "away",
                   "hs", "gs", "ht_hs", "ht_gs", "match_url", "event_id", "fetched_at"]
    odds_hdr = ["date", "event_id", "match_url", "odd1", "oddx", "odd2",
                "bookmaker_rows", "n_odd1", "n_oddx", "n_odd2",
                "dec1", "inc1", "page_param", "fetched_at"]
    local = tmp_path / "localdata"
    local.mkdir()
    _write_csv_gz(local / "betexplorer_results_2026-06.csv.gz", results_hdr,
                  [["2026-06-01", "16:00", "X", "L", "Alpha FC", "Omega FC",
                    2, 1, 1, 0, "u", "ev1", "t"]])
    _write_csv_gz(local / "betexplorer_odds_2026-06.csv.gz", odds_hdr,
                  [["2026-06-01", "ev1", "u", "1.90", "3.40", "4.00", 5, 5, 5, 5,
                    "0", "5", "", "t"]])
    monkeypatch.setattr(shadow, "REPO", Path(tmp_path))
    assert shadow.load_event_ids()[("2026-06-01", "Alpha FC", "Omega FC")] == "ev1"
    assert shadow.load_price_index()["ev1"] == (1.90, 3.40, 4.00)
    # Rows without a usable full price vector are not indexed.
    _write_csv_gz(local / "betexplorer_odds_2026-07.csv.gz", odds_hdr,
                  [["2026-07-01", "ev2", "u", "", "", "", 0, 0, 0, 0, "0", "0", "", "t"]])
    assert "ev2" not in shadow.load_price_index()


def test_script_documentation_keeps_the_shadow_boundaries():
    doc = shadow.__doc__.lower()
    assert "research-only" in doc
    assert "no serving connection" in doc or "not connected to serving" in doc
    assert "not execution-safe" in doc or "is not execution-safe roi" in doc
    assert "writes nothing inside the repository" in doc
