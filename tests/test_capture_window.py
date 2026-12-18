"""Capture-once-per-fixture inside the pre-kickoff window.

No provider calls are made in these tests: every network seam is stubbed.
"""
from __future__ import annotations

import urllib.error
from datetime import datetime, timedelta, timezone

import pytest

import scripts.capture_oddspapi as cap

START = datetime(2026, 10, 13, 19, 0, tzinfo=timezone.utc)
DAY = "2026-10-13"


def _iso(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _fx(fid: str, start: datetime = START) -> dict:
    return {"fixtureId": fid, "participant1Name": "H" + fid,
            "participant2Name": "A" + fid, "startTime": _iso(start)}


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(cap, "OUT_DIR", tmp_path)
    monkeypatch.setattr(cap, "api_keys", lambda: ("k1",))
    monkeypatch.setattr(cap, "_load_slate_pairs", lambda day: {})
    monkeypatch.setattr(cap, "_append_rows", lambda rows, day: 0)
    monkeypatch.setattr(cap, "_persist_market_census",
                        lambda *a, **k: tmp_path / "census.json")
    monkeypatch.setattr(cap, "_persist_vocabulary_snapshot", lambda day, c: "vocab")
    state = {"board": [], "board_calls": 0, "odds": [], "markets_calls": 0,
             "fail_next": None}

    def fake_board(day):
        state["board_calls"] += 1
        return list(state["board"])

    def fake_odds(fid):
        if state["fail_next"] is not None:
            err, state["fail_next"] = state["fail_next"], None
            raise err
        state["odds"].append(fid)
        return {}

    def fake_markets():
        state["markets_calls"] += 1
        return {}

    monkeypatch.setattr(cap, "fetch_fixtures", fake_board)
    monkeypatch.setattr(cap, "fetch_odds", fake_odds)
    monkeypatch.setattr(cap, "load_market_type_map", fake_markets)
    monkeypatch.setattr(cap, "market_catalog", lambda: {})
    monkeypatch.setattr(cap, "market_catalog_entries", lambda: {})
    return state


def _run(now: datetime, max_fixtures: int = 20) -> dict:
    return cap.capture(DAY, max_fixtures=max_fixtures, now_utc=now)


def test_capture_window_is_the_writer_s_own_bound():
    # The retired enhancement price join used to own this constant; the bound
    # now lives with the writer that enforces it.
    assert cap.CAPTURE_WINDOW_H == 6


def test_no_calls_before_the_window(env):
    env["board"] = [_fx("f1")]
    receipt = _run(START - timedelta(hours=7))
    assert env["odds"] == []
    assert env["markets_calls"] == 0
    assert receipt["status"] == "nothing_pending"


def test_window_edges_are_six_hours_inclusive_to_kickoff(env):
    env["board"] = [_fx("f1")]
    _run(START - timedelta(hours=6))          # opens exactly 6h out
    assert env["odds"] == ["f1"]
    env["board"] = [_fx("f2")]
    _run(START)                               # at kickoff: closed
    assert env["odds"] == ["f1"]


def test_one_snapshot_per_fixture_across_runs(env):
    env["board"] = [_fx("f1")]
    _run(START - timedelta(hours=5))
    _run(START - timedelta(hours=4))
    _run(START - timedelta(hours=2))
    assert env["odds"] == ["f1"]


def test_no_calls_after_kickoff(env):
    env["board"] = [_fx("f1")]
    _run(START + timedelta(minutes=10))
    assert env["odds"] == []


def test_max_fixtures_cap_leaves_the_rest_for_the_next_run(env):
    env["board"] = [_fx("f1"), _fx("f2"), _fx("f3")]
    _run(START - timedelta(hours=5), max_fixtures=2)
    assert len(env["odds"]) == 2
    _run(START - timedelta(hours=4), max_fixtures=2)
    assert sorted(env["odds"]) == ["f1", "f2", "f3"]


def test_board_is_reused_until_it_is_six_hours_old(env):
    env["board"] = [_fx("f1")]
    _run(START - timedelta(hours=11))         # board read; fixture not due yet
    assert env["board_calls"] == 1
    _run(START - timedelta(hours=9))          # board still fresh
    assert env["board_calls"] == 1
    _run(START - timedelta(hours=5))          # board 6h old: re-read, now due
    assert env["board_calls"] == 2
    assert env["odds"] == ["f1"]


def test_quota_stops_the_pass_and_the_fixture_stays_pending(env):
    env["board"] = [_fx("f1")]
    env["fail_next"] = urllib.error.HTTPError(
        "https://api.oddspapi.io/v4/odds", 429, "Too Many Requests", None, None)
    receipt = _run(START - timedelta(hours=5))
    assert receipt["status"] == "quota"
    assert env["odds"] == []
    # Not marked captured, so the next run in the window tries it again.
    receipt = _run(START - timedelta(hours=4))
    assert env["odds"] == ["f1"]


def test_fixture_without_kickoff_time_is_ignored(env):
    env["board"] = [{"fixtureId": "f1", "participant1Name": "H", "participant2Name": "A"}]
    _run(START - timedelta(hours=5))
    assert env["odds"] == []


def test_no_keys_means_no_calls(env, monkeypatch):
    monkeypatch.setattr(cap, "api_keys", lambda: ())
    env["board"] = [_fx("f1")]
    _run(START - timedelta(hours=5))
    assert env["odds"] == []
    assert env["board_calls"] == 0


def test_a_capture_inside_the_window_is_fresh_and_a_late_one_is_not(env):
    # The capture guard keeps rows captured in [kickoff - 6h, kickoff].
    env["board"] = [_fx("f1")]
    _run(START - timedelta(hours=5))
    assert env["odds"] == ["f1"]
    env["odds"] = []
    env["board"] = [_fx("f2")]
    late = _run(START + timedelta(minutes=1))
    assert env["odds"] == []


# --- monthly request budget -------------------------------------------------
# Stubs do not touch the transport, so these tests bump the request counter
# the way a real provider call would.

from edgefactory.sources import oddspapi_odds as odds_mod  # noqa: E402
import json  # noqa: E402


def _bump_board_and_markets(env, monkeypatch):
    real_board, real_markets = cap.fetch_fixtures, cap.load_market_type_map

    def board(day):
        odds_mod.REQUEST_COUNT += 1
        return real_board(day)

    def markets():
        odds_mod.REQUEST_COUNT += 1
        return real_markets()

    monkeypatch.setattr(cap, "fetch_fixtures", board)
    monkeypatch.setattr(cap, "load_market_type_map", markets)


def test_daily_share_is_an_even_split_of_the_month(monkeypatch):
    # One key: 250 a month. 13 Oct through 31 Oct is 19 days -> 13 a day.
    assert cap._budget_remaining({}, START, 1) == 250 // 19
    # Three keys triple the month, and the day share with it.
    assert cap._budget_remaining({}, START, 3) == 750 // 19


def test_spend_earlier_this_month_shrinks_the_share():
    state = {"usage": {"2026-10-01": 100}}
    # 150 left across 19 days -> 7 a day.
    assert cap._budget_remaining(state, START, 1) == 150 // 19


def test_spend_is_charged_to_the_sast_day(monkeypatch):
    # 21:30 UTC on the 13th is 23:30 SAST, still the 13th; 23:30 UTC is the 14th.
    late = datetime(2026, 10, 13, 23, 30, tzinfo=timezone.utc)
    assert cap._spend_day(late) == "2026-10-14"
    assert cap._spend_day(START) == "2026-10-13"


def test_odds_calls_stop_at_the_pre_slate_hold(env, monkeypatch):
    _bump_board_and_markets(env, monkeypatch)
    def odds(fid):
        odds_mod.REQUEST_COUNT += 1
        env["odds"].append(fid)
        return {}

    monkeypatch.setattr(cap, "fetch_odds", odds)
    env["board"] = [_fx(f"f{i}") for i in range(30)]
    receipt = _run(START - timedelta(hours=1), max_fixtures=200)
    # Share is 13 a day. The harness reports an empty slate, so the pre-slate
    # hold caps this run's total spend at max(4, 13 // 3) = 4: board and
    # /markets take 2, leaving 2 odds calls; the other 9 requests stay held
    # for the day's picks, which do not exist yet.
    assert len(env["odds"]) == 2
    assert receipt["status"] == "reserved"
    assert receipt["budget_deferred"] == 30 - 2
    assert receipt["budget"]["spent_today"] == 4


def test_no_provider_call_once_today_is_spent(env, monkeypatch):
    state = {"boards": {}, "captured": {}, "usage": {DAY: 13}}
    cap._state_path().parent.mkdir(parents=True, exist_ok=True)
    cap._state_path().write_text(json.dumps(state))
    env["board"] = [_fx("f1")]
    receipt = _run(START - timedelta(hours=1))
    assert receipt["status"] == "budget"
    assert env["board_calls"] == 0
    assert env["odds"] == []
    assert env["markets_calls"] == 0


def test_usage_survives_a_save_within_the_month_and_prunes_older_months(tmp_path, monkeypatch):
    monkeypatch.setattr(cap, "OUT_DIR", tmp_path)
    state = {"boards": {}, "captured": {},
             "usage": {"2026-08-30": 5, "2026-09-15": 3, "2026-10-01": 2}}
    cap._save_state(state, datetime(2026, 10, 13, 12, 0, tzinfo=timezone.utc))
    kept = json.loads(cap._state_path().read_text())["usage"]
    assert kept == {"2026-09-15": 3, "2026-10-01": 2}


# --- /markets cache: one fetch per SAST day --------------------------------

def test_markets_is_fetched_once_per_sast_day(env, monkeypatch, tmp_path):
    monkeypatch.setattr(cap, "load_market_type_map", odds_mod.load_market_type_map)
    monkeypatch.setattr(cap, "market_catalog", odds_mod.market_catalog)
    monkeypatch.setattr(cap, "market_catalog_entries", odds_mod.market_catalog_entries)
    payload = {"data": [{"marketId": 101, "marketName": "Match Result",
                         "marketType": "1x2", "outcomes": []}]}
    calls = []

    def fake_fetch_json(path, params, **kw):
        calls.append(path)
        return payload if path == "/markets" else None

    monkeypatch.setattr(odds_mod, "fetch_json", fake_fetch_json)
    # f1 is due first; f2 opens its window only after the first run.
    env["board"] = [_fx("f1"), _fx("f2", START + timedelta(hours=3))]
    first = _run(START - timedelta(hours=5))
    assert first["markets_source"] == "fetch"
    assert calls.count("/markets") == 1
    assert cap._markets_cache_path("2026-10-13").exists()

    second = _run(START - timedelta(hours=1))
    assert second["markets_source"] == "cache"
    assert calls.count("/markets") == 1
    assert env["odds"] == ["f1", "f2"]


def test_markets_cache_keeps_only_the_current_day(tmp_path, monkeypatch):
    monkeypatch.setattr(cap, "OUT_DIR", tmp_path)
    cap._write_markets_cache("2026-10-12", {"data": [1]})
    cap._write_markets_cache("2026-10-13", {"data": [2]})
    names = sorted(p.name for p in tmp_path.glob("oddspapi_markets_*.json.gz"))
    assert names == ["oddspapi_markets_2026-10-13.json.gz"]
    assert cap._read_markets_cache("2026-10-13") == {"data": [2]}
    assert cap._read_markets_cache("2026-10-12") is None
