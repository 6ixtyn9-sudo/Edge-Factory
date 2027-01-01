from __future__ import annotations

import gzip
import hashlib
import json
import math
from collections import Counter
from datetime import date, timedelta
from pathlib import Path

import pytest

from edgefactory.sources import cffi_http
from edgefactory.sources import feedinco as source

FIXTURES = Path(__file__).parent / "fixtures" / "feedinco"
DAY_PAGE = FIXTURES / "feedinco_day.html"
GAP_PAGE = FIXTURES / "feedinco_gap.html"
DAY_SHA256 = "e4bdcbd3bf90a47c994e7a209572b4cf85ade6475bda2c1441f9c4030d9e4e7f"
GAP_SHA256 = "86e3e15d9a66599511af4bab658c1808676d3484005b194733488437865def41"


def _pin_source_today(monkeypatch, day: date) -> None:
    """Keep the adapter and its 2026 fixtures on the same reviewed clock."""
    class FixedDate(date):
        @classmethod
        def today(cls):
            return cls(day.year, day.month, day.day)

    monkeypatch.setattr(source, "_date", FixedDate)


def _fixture_rows(path: Path, day: str) -> list[dict]:
    return source.parse_page(path.read_text(encoding="utf-8"), day)


def _assert_real_page_invariants(rows: list[dict], expected_day: str) -> None:
    assert all(all(row.get(field) for field in
                   ("date", "event_id", "home", "away", "tip", "tip_class")) for row in rows)
    assert all(row["date"] == expected_day for row in rows)
    # Every class with a bettable market carries the published Chance%; the
    # probability is always the provider's own number, never a complement.
    assert all((row["p_pick"] is not None)
               == (row["tip_class"] in ("1x2", "totals", "btts")) for row in rows)
    assert all(row["p_pick"] is None or row["p_pick"] == row["chance"] for row in rows)
    assert all((row["hs"] is None) == (row["gs"] is None) for row in rows)
    assert all(isinstance(row["tip_odds"], (int, float)) and math.isfinite(row["tip_odds"])
               for row in rows)


def test_real_page_fixtures_are_checksum_pinned():
    assert hashlib.sha256(DAY_PAGE.read_bytes()).hexdigest() == DAY_SHA256
    assert hashlib.sha256(GAP_PAGE.read_bytes()).hexdigest() == GAP_SHA256


def test_parse_real_settled_page_matches_card_and_tip_ground_truth():
    rows = _fixture_rows(DAY_PAGE, "2026-12-09")

    assert len(rows) == 35
    assert Counter(row["tip_class"] for row in rows) == {
        "1x2": 8, "double_chance": 8, "totals": 15, "btts": 4,
    }
    assert Counter(row["tip"] for row in rows) == {
        "1": 6, "2": 2, "X2": 4, "1X": 4,
        "O2.5": 10, "U2.5": 3, "U3.5": 2, "btts": 4,
    }
    _assert_real_page_invariants(rows, "2026-12-09")

    rayo = next(row for row in rows if row["event_id"] == "Rayo-Vallecano-vs-Ath-Bilbao")
    assert (rayo["league"], rayo["kickoff"], rayo["home"], rayo["away"]) == (
        "Spain - LaLiga", "23:00", "Rayo Vallecano", "Ath Bilbao")
    assert (rayo["tip"], rayo["tip_class"], rayo["tip_odds"], rayo["hs"], rayo["gs"]) == (
        "X2", "double_chance", 1.42, 0, 5)
    assert rayo["p_pick"] is None

    sporting = next(row for row in rows if row["event_id"] == "Sporting-Lagos-vs-Rangers-Int'l")
    assert (sporting["home"], sporting["away"], sporting["tip"]) == (
        "Sporting Lagos", "Rangers Int'l", "1X")
    assert (sporting["hs"], sporting["gs"], sporting["p_pick"]) == (None, None, None)


def test_parse_real_mid_gap_page_preserves_published_confidence_per_tip():
    rows = _fixture_rows(GAP_PAGE, "2026-06-20")

    assert len(rows) == 25
    assert Counter(row["tip_class"] for row in rows) == {
        "1x2": 6, "double_chance": 5, "totals": 12, "btts": 2,
    }
    assert Counter(row["tip"] for row in rows) == {
        "1": 5, "2": 1, "1X": 4, "X2": 1,
        "U2.5": 12, "btts": 1, "btts_No": 1,
    }
    _assert_real_page_invariants(rows, "2026-06-20")

    brazil = next(row for row in rows if row["event_id"] == "Brazil-vs-Haiti")
    assert (brazil["home"], brazil["away"], brazil["tip"], brazil["tip_class"]) == (
        "Brazil", "Haiti", "1", "1x2")
    assert (brazil["p_pick"], brazil["tip_odds"], brazil["hs"], brazil["gs"]) == (
        88.0, 1.26, 3, 0)

    germany = next(row for row in rows if row["event_id"] == "Germany-vs-Ivory-Coast")
    assert (germany["p_pick"], germany["tip_odds"], germany["hs"], germany["gs"]) == (
        82.0, 1.7, 2, 1)

    acassuso = next(row for row in rows if row["event_id"] == "Acassuso-vs-San-Miguel")
    # Totals tips now carry their published Chance% for their own side.
    assert (acassuso["tip"], acassuso["tip_class"], acassuso["p_pick"]) == (
        "U2.5", "totals", 76.0)
    assert (acassuso["tip_odds"], acassuso["hs"], acassuso["gs"]) == (1.47, 0, 2)


def test_score_parser_requires_both_scores_and_preserves_digit_bearing_clubs():
    assert source._home_score("Schalke 04") == ("Schalke", 4)
    assert source._away_score("Mainz") == ("Mainz", None)
    # The row parser applies the both-present rule; one apparent score cannot
    # trim a digit-bearing club name or create a partial result.
    home_raw, away_raw = "Schalke 04", "Mainz"
    home_scored, hs = source._home_score(home_raw)
    away_scored, gs = source._away_score(away_raw)
    if hs is None or gs is None:
        home, away, hs, gs = home_raw, away_raw, None, None
    else:
        home, away = home_scored, away_scored
    assert (home, away, hs, gs) == ("Schalke 04", "Mainz", None, None)


def test_malformed_or_partial_cards_fail_closed():
    with pytest.raises(RuntimeError, match="broadcastOfEvent card marker missing"):
        source.parse_page("<html><body>challenge page</body></html>", "2026-12-09")
    malformed = '<div itemprop="broadcastOfEvent"><meta itemprop="url" content="/predictions/2026-12-09/x-vs-y-prediction"></div>'
    with pytest.raises(RuntimeError, match="incomplete Feedinco event card identity"):
        source.parse_page(malformed, "2026-12-09")
    with pytest.raises(RuntimeError, match="does not match requested day"):
        source.parse_page(DAY_PAGE.read_text(encoding="utf-8"), "2026-12-08")


def test_fetch_day_uses_one_page_archives_raw_and_marks_410_empty(monkeypatch, tmp_path):
    seen = []
    pinned_today = date(2026, 12, 10)
    _pin_source_today(monkeypatch, pinned_today)
    monkeypatch.setattr(source, "ROBOTS_REVIEWED_YEAR", pinned_today.year)
    monkeypatch.setattr(source, "LAST_REQUEST_MONOTONIC", None)
    monkeypatch.setattr(source, "RAW_DIR", tmp_path / "raw_feedinco")
    monkeypatch.setattr(source, "_get", lambda url: seen.append(url) or (200, DAY_PAGE.read_text()))

    rows = source.fetch_day("2026-12-09")

    assert len(rows) == 35
    assert seen == [source.ARCHIVE.format("2026-12-09")]
    with gzip.open(tmp_path / "raw_feedinco" / "2026-12-09.html.gz", "rt") as handle:
        assert hashlib.sha256(handle.read().encode()).hexdigest() == DAY_SHA256
    assert source.diagnostics()["status"] == "ok"

    monkeypatch.setattr(source, "_get", lambda url: seen.append(url) or (410, ""))
    assert source.fetch_day(pinned_today.isoformat()) == []
    assert seen[-1] == source.ARCHIVE.format(pinned_today.isoformat())
    assert source.diagnostics()["status"] == "empty"


def test_past_year_outside_window_and_unreviewed_year_make_no_request(monkeypatch):
    today = date(2026, 12, 10)
    _pin_source_today(monkeypatch, today)
    seen = []
    monkeypatch.setattr(source, "_get", lambda url: seen.append(url) or (200, ""))
    monkeypatch.setattr(source, "ROBOTS_REVIEWED_YEAR", today.year - 1)
    with pytest.raises(RuntimeError, match="must be reviewed for the current calendar year"):
        source.fetch_day(today.isoformat())
    assert seen == []

    monkeypatch.setattr(source, "ROBOTS_REVIEWED_YEAR", today.year)
    with pytest.raises(RuntimeError, match="limited to the robots-reviewed"):
        source.fetch_day((today - timedelta(days=366)).isoformat())
    with pytest.raises(RuntimeError, match="before the operator-approved"):
        source.fetch_day(f"{today.year}-06-12")
    assert seen == []


def test_future_day_is_no_network_request(monkeypatch):
    monkeypatch.setattr(source, "_get", lambda _url: pytest.fail("unexpected request"))
    assert source.fetch_day((date.today() + timedelta(days=1)).isoformat()) == []


def test_backfill_requests_are_sequentially_spaced(monkeypatch):
    clock = [10.0]
    waits = []
    monkeypatch.setattr(source, "LAST_REQUEST_MONOTONIC", None)
    monkeypatch.setattr(source.time, "monotonic", lambda: clock[0])

    def sleep(seconds):
        waits.append(seconds)
        clock[0] += seconds

    monkeypatch.setattr(source.time, "sleep", sleep)
    monkeypatch.setattr(source, "_get", lambda _url: (410, ""))
    monkeypatch.setattr(source, "ROBOTS_REVIEWED_YEAR", date.today().year)
    source.fetch_day(date.today().isoformat())
    source.fetch_day(date.today().isoformat())

    assert waits == [source.MIN_REQUEST_INTERVAL_SECONDS]


def test_429_retries_same_page_and_honors_retry_after(monkeypatch, tmp_path):
    calls = []
    waits = []
    clock = [10.0]
    monkeypatch.setattr(source, "LAST_REQUEST_MONOTONIC", None)
    monkeypatch.setattr(source, "_BLOCKED_STATUS", None)
    monkeypatch.setattr(source, "ROBOTS_REVIEWED_YEAR", date.today().year)
    monkeypatch.setattr(source, "RAW_DIR", tmp_path / "raw_feedinco")
    monkeypatch.setattr(source.time, "monotonic", lambda: clock[0])

    def sleep(seconds):
        waits.append(seconds)
        clock[0] += seconds

    monkeypatch.setattr(source.time, "sleep", sleep)

    def rate_limit_then_empty(_url):
        calls.append(1)
        if len(calls) == 1:
            raise source._RateLimited(5.0)
        return 410, ""

    monkeypatch.setattr(source, "_get", rate_limit_then_empty)
    assert source.fetch_day(date.today().isoformat()) == []
    assert len(calls) == 2
    assert waits == [5.0]
    assert source.diagnostics()["http_statuses"] == [429, 410]
    assert source.diagnostics()["rate_limit_retries"] == 1
    assert source._BLOCKED_STATUS is None


def test_429_exhaustion_stops_and_leaves_date_retryable(monkeypatch):
    calls = []
    waits = []
    clock = [10.0]
    monkeypatch.setattr(source, "LAST_REQUEST_MONOTONIC", None)
    monkeypatch.setattr(source, "_BLOCKED_STATUS", None)
    monkeypatch.setattr(source, "ROBOTS_REVIEWED_YEAR", date.today().year)
    monkeypatch.setattr(source.time, "monotonic", lambda: clock[0])

    def sleep(seconds):
        waits.append(seconds)
        clock[0] += seconds

    monkeypatch.setattr(source.time, "sleep", sleep)

    def always_rate_limited(_url):
        calls.append(1)
        raise source._RateLimited(None)

    monkeypatch.setattr(source, "_get", always_rate_limited)
    with pytest.raises(cffi_http.SourceDenied) as exc:
        source.fetch_day(date.today().isoformat())

    assert exc.value.status == 429
    assert len(calls) == source.RATE_LIMIT_MAX_RETRIES + 1
    assert waits == [source.RATE_LIMIT_FALLBACK_SECONDS] * source.RATE_LIMIT_MAX_RETRIES
    assert source.diagnostics()["status"] == "rate_limited_retryable"
    assert source.diagnostics()["http_statuses"] == [429, 429, 429]
    assert source._BLOCKED_STATUS == 429


def test_explicit_denial_latches_without_a_second_request(monkeypatch):
    calls = []
    monkeypatch.setattr(source, "LAST_REQUEST_MONOTONIC", None)
    monkeypatch.setattr(source, "_BLOCKED_STATUS", None)
    monkeypatch.setattr(source, "ROBOTS_REVIEWED_YEAR", date.today().year)

    def deny(_url):
        calls.append(1)
        raise cffi_http.SourceDenied(403)

    monkeypatch.setattr(source, "_get", deny)
    with pytest.raises(cffi_http.SourceDenied):
        source.fetch_day(date.today().isoformat())
    with pytest.raises(cffi_http.SourceDenied):
        source.fetch_day(date.today().isoformat())
    assert calls == [1]
    assert source.diagnostics()["status"] == "blocked"
