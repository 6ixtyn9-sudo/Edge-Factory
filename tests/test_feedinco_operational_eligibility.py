from __future__ import annotations

import csv
import gzip

from edgefactory import consensus_contracts as cc
from edgefactory import warehouse
from edgefactory.source_health import build_daily_source_health


def test_feedinco_is_candidate_gated_categorical_1x2_vote_not_a_price_source():
    row = {
        "pick": "home", "p_pick": 0.69, "chance": 69,
        "tip": "Arsenal Win", "tip_odds": 1.90,
    }

    assert "feedinco" in cc.REMINE_SOURCES
    side, probabilities = cc._remine_signal(row, "1x2")
    assert side == "home"
    assert probabilities == {"home": 0.69}
    assert cc._remine_odds([row], "1x2", side) is None

    contract = cc.contract_spec({
        "market": "1x2", "sources": ["feedinco"],
        "strategy": "single", "follow_source": None, "threshold": 65,
    })
    assert contract["sources"] == ["feedinco"]

    key = cc._remine_key({**row, "date": "2026-12-09", "home": "Arsenal", "away": "Chelsea"})
    observation = {
        (key, "1x2"): {
            "feedinco": {
                "side": side, "probs": probabilities,
                "row": {**row, "date": "2026-12-09", "home": "Arsenal", "away": "Chelsea"},
            },
        },
    }
    resolved = {key: {"ft": (2, 0)}}
    recipe = {**contract, "mining_window": {"start": "2026-06-13"}}
    emitted = list(cc.contract_rows(observation, set(), resolved, recipe))
    assert len(emitted) == 1
    assert (emitted[0]["pick"], emitted[0]["avg_p"], emitted[0]["pick_odds"]) == (
        "home", 69.0, None)

    recipe["threshold"] = 70
    stats = {}
    assert list(cc.contract_rows(observation, set(), resolved, recipe, stats=stats)) == []
    assert stats["threshold_failed"] == 1


def test_feed_inco_double_chance_and_totals_are_not_1x2_votes():
    assert cc._remine_signal({"pick": None, "tip": "X2", "p_pick": 0.79}, "1x2") is None
    assert cc._remine_signal({"pick": None, "tip": "Under 2.5", "p_pick": 0.62}, "1x2") is None


def test_feedinco_warehouse_view_keeps_tip_confidence_and_odds_separate(monkeypatch, tmp_path):
    path = tmp_path / "feedinco_2026-12.csv.gz"
    fields = ["date", "kickoff", "league", "home", "away", "tip", "pick",
              "tip_odds", "chance", "p_pick", "hs", "gs"]
    with gzip.open(path, "wt", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields)
        writer.writeheader()
        writer.writerow({
            "date": "2026-12-09", "kickoff": "23:00", "league": "LaLiga",
            "home": "Arsenal", "away": "Chelsea", "tip": "Arsenal Win",
            "pick": "home", "tip_odds": "1.90", "chance": "69",
            "p_pick": "0.69", "hs": "2", "gs": "0",
        })
    monkeypatch.setattr(warehouse, "LOCALDATA", tmp_path)
    con = warehouse.connect()
    try:
        row = con.execute(
            "SELECT pick, p_pick, tip_odds, hs, gs FROM feedinco"
        ).fetchone()
        columns = {record[0] for record in con.execute("DESCRIBE feedinco").fetchall()}
    finally:
        con.close()

    assert row == ("home", 0.69, 1.9, 2, 0)
    assert not {"p1", "px", "p2", "odd1", "oddx", "odd2"}.intersection(columns)


def test_feed_inco_candidate_confidence_never_becomes_1x2_price_or_price_health():
    payload = build_daily_source_health("2026-12-10", {
        "feedinco": {
            "fetched": True, "rows": 12, "can_fetch_today": True,
            "can_vote": True, "can_price": True,
        },
    })
    row = payload["sources"]["feedinco"]
    assert row["can_vote"] is True
    assert row["can_price"] is False
    assert row["blocker"] is None
