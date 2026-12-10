from __future__ import annotations

from datetime import date, timedelta

import pytest

from edgefactory.sources import cffi_http
from edgefactory.sources import feedinco as source

PAGE = """<!doctype html><html><body>
<div class="league">
  <div class="match-card">
    <span>12-09 | 23:00</span>
    <span>Rayo Vallecano 0 vs 5 Ath Bilbao</span>
    <span>Tip: X2</span><span>Odds: 1.42</span><span>Chance: 79%</span>
    <a href="/predictions/2026-12-09/Rayo-Vallecano-vs-Ath-Bilbao-prediction">Preview</a>
  </div>
  <div class="match-card">
    <span>12-09 | 22:30</span>
    <span>Arsenal 2 vs 0 Chelsea</span>
    <span>Tip: Arsenal Win</span><span>Odds: 1.90</span><span>Chance: 69%</span>
    <a href="/predictions/2026-12-09/Arsenal-vs-Chelsea-prediction">Preview</a>
  </div>
</div></body></html>"""


def test_parse_grid_captures_pick_confidence_and_tip_odds_without_making_a_triple():
    rows = source.parse_page(PAGE, "2026-12-09")

    assert len(rows) == 2
    double_chance, single = rows
    assert (double_chance["home"], double_chance["away"]) == ("Rayo Vallecano", "Ath Bilbao")
    assert double_chance["pick"] is None
    assert (double_chance["chance"], double_chance["p_pick"], double_chance["tip_odds"]) == (
        79, 0.79, 1.42)
    assert (double_chance["hs"], double_chance["gs"]) == (0, 5)
    assert (single["home"], single["away"], single["pick"]) == (
        "Arsenal", "Chelsea", "home")
    assert (single["chance"], single["p_pick"], single["tip_odds"]) == (69, 0.69, 1.9)
    assert not {"p1", "px", "p2", "odd1", "oddx", "odd2"}.intersection(single)


def test_unparseable_full_grid_raises_instead_of_claiming_empty():
    with pytest.raises(RuntimeError, match="no complete prediction cards"):
        source.parse_page(
            '<a href="/predictions/2026-12-09/Arsenal-vs-Chelsea-prediction">Preview</a>',
            "2026-12-09",
        )


def test_fetch_day_uses_only_current_year_dated_page_and_marks_410_empty(monkeypatch):
    seen = []
    monkeypatch.setattr(source, "ROBOTS_REVIEWED_YEAR", date.today().year)
    monkeypatch.setattr(source, "_get", lambda url: seen.append(url) or (410, ""))

    assert source.fetch_day(date.today().isoformat()) == []
    assert seen == [source.ARCHIVE.format(date.today().isoformat())]
    assert source.diagnostics()["status"] == "empty"


def test_past_year_and_unreviewed_year_are_refused_without_network(monkeypatch):
    today = date.today()
    seen = []
    monkeypatch.setattr(source, "_get", lambda url: seen.append(url) or (200, PAGE))
    monkeypatch.setattr(source, "ROBOTS_REVIEWED_YEAR", today.year - 1)
    with pytest.raises(RuntimeError, match="must be reviewed for the current calendar year"):
        source.fetch_day(today.isoformat())
    assert seen == []

    if today.year > 1:
        monkeypatch.setattr(source, "ROBOTS_REVIEWED_YEAR", today.year)
        with pytest.raises(RuntimeError, match="limited to the robots-reviewed"):
            source.fetch_day((today - timedelta(days=366)).isoformat())
        assert seen == []

    monkeypatch.setattr(source, "AUTHORIZED_BACKFILL_START", f"{today.year}-06-13")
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


def test_explicit_denial_is_terminal(monkeypatch):
    calls = []

    def deny(_url):
        calls.append(1)
        raise cffi_http.SourceDenied(403)

    monkeypatch.setattr(source, "_get", deny)
    monkeypatch.setattr(source, "ROBOTS_REVIEWED_YEAR", date.today().year)
    with pytest.raises(cffi_http.SourceDenied):
        source.fetch_day(date.today().isoformat())
    assert calls == [1]
    assert source.diagnostics()["status"] == "blocked"
