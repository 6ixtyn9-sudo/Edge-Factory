from __future__ import annotations

import csv
import gzip

import duckdb

from edgefactory import consensus_contracts as cc
from edgefactory import warehouse
from edgefactory.source_health import build_daily_source_health


def test_feedinco_tip_odds_price_certification_math_not_operational_price_source():
    row = {
        "tip": "1", "tip_class": "1x2", "p_pick": 69.0,
        "tip_odds": 1.90,
    }

    assert "feedinco" in cc.REMINE_SOURCES
    side, probabilities = cc._remine_signal(row, "1x2")
    assert side == "home"
    assert probabilities == {"home": 0.69}
    # Operator-approved certification math may use the row's same-side FT tip quote.
    assert cc._remine_odds([row], "1x2", side) == 1.90

    contract = cc.contract_spec({
        "market": "1x2", "sources": ["feedinco"],
        "strategy": "single", "follow_source": None, "threshold": 65,
    })
    assert contract["sources"] == ["feedinco"]

    event = {**row, "date": "2026-12-09", "home": "Arsenal", "away": "Chelsea"}
    key = cc._remine_key(event)
    observation = {
        (key, "1x2"): {
            "feedinco": {"side": side, "probs": probabilities, "row": event},
        },
    }
    resolved = {key: {"ft": (2, 0)}}
    recipe = {**contract, "mining_window": {"start": "2026-06-13"}}
    emitted = list(cc.contract_rows(observation, set(), resolved, recipe))
    assert len(emitted) == 1
    # This is a miner/certification observation, not an execution-price quote.
    assert (emitted[0]["pick"], emitted[0]["avg_p"], emitted[0]["pick_odds"]) == (
        "home", 69.0, 1.90)

    recipe["threshold"] = 70
    stats = {}
    assert list(cc.contract_rows(observation, set(), resolved, recipe, stats=stats)) == []
    assert stats["threshold_failed"] == 1


def test_collect_observations_routes_feedinco_through_candidate_contract_voters(tmp_path):
    con = duckdb.connect(str(tmp_path / "candidate-contracts.duckdb"))
    try:
        con.execute("""
            CREATE TABLE feedinco (
                date VARCHAR, home VARCHAR, away VARCHAR, tip VARCHAR,
                tip_class VARCHAR, p_pick DOUBLE, tip_odds DOUBLE
            )
        """)
        con.execute("""
            INSERT INTO feedinco VALUES
            ('2026-12-09', 'Arsenal', 'Chelsea', '1', '1x2', 69, 1.90)
        """)
        con.execute("""
            CREATE TABLE soccerpredictions (
                date VARCHAR, home VARCHAR, away VARCHAR,
                p1 DOUBLE, px DOUBLE, p2 DOUBLE, tip_odds DOUBLE
            )
        """)
        con.execute("""
            INSERT INTO soccerpredictions VALUES
            ('2026-12-09', 'Liverpool', 'Everton', 0.55, 0.25, 0.20, 1.80)
        """)
        coverage, observations, ambiguous, _, _ = cc.collect_observations(
            con, start="2026-06-13", as_of="2026-12-10")
    finally:
        con.close()

    assert coverage["feedinco"]["rows"] == 1
    assert coverage["soccerpredictions"]["rows"] == 1
    assert not ambiguous
    feed_votes = next(votes for (key, market), votes in observations.items()
                      if market == "1x2" and key[1] == "arsenal")
    assert feed_votes["feedinco"]["side"] == "home"
    assert feed_votes["feedinco"]["probs"] == {"home": 0.69}
    assert feed_votes["feedinco"]["row"]["tip_odds"] == 1.90
    spn_votes = next(votes for (key, market), votes in observations.items()
                     if market == "1x2" and key[1] == "liverpool")
    assert spn_votes["soccerpredictions"]["side"] == "home"
    assert spn_votes["soccerpredictions"]["probs"] == {
        "home": 0.55, "draw": 0.25, "away": 0.20}
    assert cc._remine_odds([spn_votes["soccerpredictions"]["row"]], "1x2", "home") is None


def test_double_chance_totals_and_btts_are_not_1x2_votes():
    for tip, tip_class, confidence in (
        ("X2", "double_chance", 79.0),
        ("U2.5", "totals", None),
        ("btts_No", "btts", None),
    ):
        assert cc._remine_signal(
            {"tip": tip, "tip_class": tip_class, "p_pick": confidence}, "1x2") is None


def test_feedinco_warehouse_view_keeps_categorical_confidence_separate(monkeypatch, tmp_path):
    path = tmp_path / "feedinco_2026-12.csv.gz"
    fields = ["date", "kickoff", "league", "home", "away", "event_id", "tip",
              "tip_class", "chance", "p_pick", "tip_odds", "hs", "gs"]
    with gzip.open(path, "wt", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields)
        writer.writeheader()
        writer.writerow({
            "date": "2026-12-09", "kickoff": "23:00", "league": "LaLiga",
            "home": "Arsenal", "away": "Chelsea", "event_id": "Arsenal-vs-Chelsea",
            "tip": "1", "tip_class": "1x2", "chance": "69", "p_pick": "69",
            "tip_odds": "1.90", "hs": "2", "gs": "0",
        })
    monkeypatch.setattr(warehouse, "LOCALDATA", tmp_path)
    con = warehouse.connect()
    try:
        row = con.execute(
            "SELECT tip, tip_class, chance, p_pick, tip_odds, hs, gs FROM feedinco"
        ).fetchone()
        columns = {record[0] for record in con.execute("DESCRIBE feedinco").fetchall()}
    finally:
        con.close()

    assert row == ("1", "1x2", 69.0, 69.0, 1.9, 2, 0)
    assert not {"p1", "px", "p2", "odd1", "oddx", "odd2", "pick"}.intersection(columns)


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


def test_feed_inco_and_spn_do_not_become_settlement_donors():
    # Guard the independent-result boundary in collect_observations itself.
    import inspect

    body = inspect.getsource(cc.collect_observations)
    donor_block = body.split("donors = {", 1)[1].split("}", 1)[0]
    assert "feedinco" not in donor_block
    assert "soccerpredictions" not in donor_block
