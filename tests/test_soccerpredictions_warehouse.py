from __future__ import annotations

import csv
import gzip
from pathlib import Path

from edgefactory import warehouse


def _write(path: Path, fields: list[str], row: dict) -> None:
    with gzip.open(path, "wt", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields)
        writer.writeheader()
        writer.writerow(row)


def test_probabilities_are_scaled_tip_odds_not_mislabelled_as_1x2_price_and_settlement_is_independent(
    monkeypatch, tmp_path
):
    _write(
        tmp_path / "soccerpredictions_2026-12.csv.gz",
        ["date", "kickoff", "league", "home", "away", "event_id", "p1", "px", "p2",
         "tip", "tip_odds", "hs", "gs"],
        {"date": "2026-12-09", "kickoff": "12:00", "league": "League",
         "home": "Alpha FC", "away": "Beta FC", "event_id": "12345",
         "p1": "51", "px": "26", "p2": "23", "tip": "Under 2.5",
         "tip_odds": "1.75", "hs": "0", "gs": "1"},
    )
    _write(
        tmp_path / "statarea_2026-12.csv.gz",
        ["date", "home", "away", "hs", "gs", "p1", "px", "p2", "ht_hs", "ht_gs",
         "p1_ht", "px_ht", "p2_ht", "p_o15", "p_o25", "p_o35", "tip", "league"],
        {"date": "2026-12-09", "home": "Alpha FC", "away": "Beta FC",
         "hs": "2", "gs": "1", "p1": "60", "px": "25", "p2": "15",
         "ht_hs": "1", "ht_gs": "0", "p1_ht": "50", "px_ht": "30", "p2_ht": "20",
         "p_o15": "70", "p_o25": "55", "p_o35": "30", "tip": "1", "league": "League"},
    )
    monkeypatch.setattr(warehouse, "LOCALDATA", tmp_path)
    con = warehouse.connect()
    try:
        raw = con.execute(
            "SELECT p1, px, p2, pick, tip, tip_odds, provider_hs, provider_gs "
            "FROM soccerpredictions"
        ).fetchone()
        settled = con.execute(
            "SELECT hs, gs, outcome, result_source FROM soccerpredictions_settled"
        ).fetchone()
        columns = {row[0] for row in con.execute("DESCRIBE soccerpredictions").fetchall()}
    finally:
        con.close()

    assert raw == (0.51, 0.26, 0.23, "home", "under 2.5", 1.75, 0, 1)
    assert settled == (2, 1, "home", "statarea")
    assert "odd1" not in columns
