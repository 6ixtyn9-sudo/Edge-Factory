from __future__ import annotations

import duckdb

import scripts.picks_today as picker


DAY = "2026-12-09"


def test_daily_1x2_voter_lists_include_both_sources():
    assert {"soccerpredictions", "feedinco"} <= set(picker.SOURCES_1X2)
    assert {"soccerpredictions", "feedinco"} <= set(picker.ALL_SOURCES)
    assert {"soccerpredictions", "feedinco"} <= picker.CAPTURED_SNAPSHOT_SOURCES


def test_daily_vote_uses_feedinco_tip_confidence_without_inventing_a_triple():
    assert picker.daily_1x2_vote("feedinco", {
        "tip": "1", "tip_class": "1x2", "p_pick": 88.0,
    }) == ("home", 0.88)
    assert picker.daily_1x2_vote("feedinco", {
        "tip": "X", "tip_class": "1x2", "p_pick": 64.0,
    }) == ("draw", 0.64)
    assert picker.daily_1x2_vote("feedinco", {
        "tip": "X2", "tip_class": "double_chance", "p_pick": None,
    }) is None
    assert picker.daily_1x2_vote("feedinco", {
        "tip": "U2.5", "tip_class": "totals", "p_pick": None,
    }) is None


def test_daily_voters_read_the_official_warehouse_capture_not_a_second_fetch(monkeypatch, tmp_path):
    database = tmp_path / "warehouse.duckdb"
    with duckdb.connect(str(database)) as con:
        con.execute("""
            CREATE TABLE feedinco (
                date VARCHAR, kickoff VARCHAR, league VARCHAR, home VARCHAR, away VARCHAR,
                event_id VARCHAR, tip VARCHAR, tip_class VARCHAR, p_pick DOUBLE,
                tip_odds DOUBLE, hs INTEGER, gs INTEGER
            )
        """)
        con.execute("""
            INSERT INTO feedinco VALUES
            ('2026-12-09','18:00','England','Arsenal','Chelsea','Arsenal-vs-Chelsea','1','1x2',88,1.4,NULL,NULL),
            ('2026-12-09','19:00','England','Fulham','Everton','Fulham-vs-Everton','X2','double_chance',NULL,1.3,NULL,NULL)
        """)
        con.execute("""
            CREATE TABLE soccerpredictions (
                date VARCHAR, kickoff VARCHAR, league VARCHAR, home VARCHAR, away VARCHAR,
                p1 DOUBLE, px DOUBLE, p2 DOUBLE, pick VARCHAR, tip VARCHAR,
                tip_odds DOUBLE, event_id VARCHAR, provider_hs INTEGER, provider_gs INTEGER
            )
        """)
        con.execute("""
            INSERT INTO soccerpredictions VALUES
            ('2026-12-09','20:00','Spain','Real Madrid','Sevilla',.5,.3,.2,'home','Home Win',NULL,'spn-1',NULL,NULL),
            ('2026-12-09','21:00','Spain','Valencia','Betis',.4,.3,.3,'home','Home Win',NULL,'spn-2',2,0)
        """)
    monkeypatch.setattr(picker, "LOCALDATA", tmp_path)
    monkeypatch.setattr(picker, "ALL_SOURCES", ["soccerpredictions", "feedinco"])
    monkeypatch.setattr(
        picker.importlib, "import_module",
        lambda name: (_ for _ in ()).throw(AssertionError(f"unexpected source fetch: {name}")),
    )

    data = picker.fetch_all(DAY)

    assert len(data["feedinco"]) == 1
    feed_row = next(iter(data["feedinco"].values()))
    assert (feed_row["tip"], feed_row["tip_class"], feed_row["p_pick"]) == ("1", "1x2", 88.0)
    assert len(data["soccerpredictions"]) == 1
    spn_row = next(iter(data["soccerpredictions"].values()))
    assert picker.probs_1x2(spn_row) == (0.5, 0.3, 0.2)
    assert picker.daily_1x2_vote("soccerpredictions", spn_row) == ("home", 0.5)
    assert picker.daily_1x2_vote("feedinco", feed_row) == ("home", 0.88)
