from __future__ import annotations

from datetime import date, timedelta

import pytest

from edgefactory.sources import cffi_http
from edgefactory.sources import soccerpredictions as source

PAGE = """<!doctype html><html><head><title>SoccerPredictions fixtures</title></head><body>
<a class="comp-h" href="/league"><span class="flag">PER</span>
  Peru Primera Division <small>Peru · 1 match</small></a>
<ul class="fx"><li data-odds="1.75"><span class="ko">00:00</span>
<a class="teams" href="/universitario-vs-alianza-prediction-1654321">
<span>Universitario</span><span>Alianza Lima</span></a><span class="probs">
<span class="p hi">1 <b>51%</b></span><span class="p">X <b>26%</b></span>
<span class="p">2 <b>23%</b></span><span class="tip">Under 2.5</span>
<span class="res w">0-1 · Won</span></span></li></ul></body></html>"""


def test_parse_annotated_probability_row_and_provider_score():
    rows = source.parse_page(PAGE, "2026-12-09")

    assert len(rows) == 1
    row = rows[0]
    assert (row["date"], row["home"], row["away"]) == (
        "2026-12-09", "Universitario", "Alianza Lima")
    assert row["event_id"] == "1654321"
    assert (row["p1"], row["px"], row["p2"]) == (51, 26, 23)
    assert (row["tip"], row["tip_odds"]) == ("Under 2.5", 1.75)
    assert (row["hs"], row["gs"]) == (0, 1)


def test_fetch_day_uses_one_archive_page_and_marks_410_absent(monkeypatch):
    seen = []
    def get(url):
        seen.append(url)
        return 410, ""

    monkeypatch.setattr(source, "_get", get)
    assert source.fetch_day("2020-01-01") == []
    assert seen == [source.ARCHIVE.format("2020-01-01")]
    assert source.diagnostics()["status"] == "empty"


def test_future_day_is_no_network_request(monkeypatch):
    today = date.today()
    monkeypatch.setattr(source, "_get", lambda _url: pytest.fail("unexpected request"))

    assert source.fetch_day((today + timedelta(days=1)).isoformat()) == []


def test_explicit_denial_is_terminal(monkeypatch):
    seen = []

    def deny(_url):
        seen.append("request")
        raise cffi_http.SourceDenied(403)

    monkeypatch.setattr(source, "_get", deny)
    with pytest.raises(cffi_http.SourceDenied):
        source.fetch_day((date.today() - timedelta(days=1)).isoformat())

    assert seen == ["request"]
    assert source.diagnostics()["status"] == "blocked"
