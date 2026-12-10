from __future__ import annotations

import pytest

from edgefactory.sources import cffi_http, statarea

FULL_PAGE = '''<html><title>Statarea predictions</title><body>
<td width="35" align="center">12:00</td>&nbsp<b>League One</b>
<a href="results_t.php?team_host=home">North City</a>&nbsp;-
<a href="results_t.php?team_host=away">South Town</a></td>
<td align="center">60%</td><td align="center">25%</td><td align="center">15%</td>
<td align="center">50%</td><td align="center">30%</td><td align="center">20%</td>
<td align="center">40%</td><td align="center">60%</td><td align="center">70%</td>
<td><span class="tool">2:1<span class="tip">Half time results: 1:0</span></span></td>
</body></html>'''


def test_parser_extracts_expected_probability_and_score_fields():
    rows = statarea._validated_listing(FULL_PAGE, "2026-12-09")

    assert len(rows) == 1
    assert rows[0]["home"] == "North City"
    assert rows[0]["away"] == "South Town"
    assert rows[0]["p1"] == 60
    assert rows[0]["p2"] == 15
    assert (rows[0]["hs"], rows[0]["gs"]) == (2, 1)


def test_shell_200_advances_only_to_bounded_validating_transports(monkeypatch):
    calls = []
    shell = "<html><title>Statarea</title><body>site navigation only</body></html>"

    def urllib_get(_url):
        calls.append("urllib")
        return 200, shell

    def cffi_get(_url, identity):
        calls.append(identity)
        if identity == cffi_http.IMPERSONATE:
            return 200, FULL_PAGE
        pytest.fail("later transport must not be called after a validated page")

    monkeypatch.setattr(statarea, "_urllib_get", urllib_get)
    monkeypatch.setattr(statarea, "_cffi_get", cffi_get)

    rows = statarea.fetch_day("2026-12-09")

    assert len(rows) == 1
    assert calls == ["urllib", cffi_http.IMPERSONATE]
    assert statarea.diagnostics()["status"] == "ok"


def test_zero_row_shell_remains_retryable_not_successfully_empty(monkeypatch):
    shell = "<html><title>Statarea</title><body>site navigation only</body></html>"
    monkeypatch.setattr(statarea, "_urllib_get", lambda _url: (200, shell))
    monkeypatch.setattr(statarea, "_cffi_get", lambda _url, _identity: (200, shell))

    with pytest.raises(RuntimeError, match="unavailable or unvalidated"):
        statarea.fetch_day("2026-12-09")

    assert statarea.diagnostics()["status"] == "error"
    assert statarea.diagnostics()["http_statuses"] == [200, 200, 200]


def test_explicit_403_stops_before_other_transports(monkeypatch):
    calls = []

    def denied(_url):
        calls.append("urllib")
        raise cffi_http.SourceDenied(403)

    monkeypatch.setattr(statarea, "_urllib_get", denied)
    monkeypatch.setattr(statarea, "_cffi_get",
                        lambda *_: calls.append("curl") or (200, FULL_PAGE))

    with pytest.raises(cffi_http.SourceDenied) as error:
        statarea.fetch_day("2026-12-09")

    assert error.value.status == 403
    assert calls == ["urllib"]
    assert statarea.diagnostics()["status"] == "blocked"


def test_relay_upstream_denial_is_terminal_and_diagnosed(monkeypatch):
    shell = "<html><title>Statarea</title><body>site navigation only</body></html>"
    monkeypatch.setattr(statarea, "_urllib_get", lambda _url: (200, shell))
    monkeypatch.setattr(statarea, "_cffi_get", lambda _url, _identity: (200, shell))

    def denied(_url, *, diagnostics, stop_on_denial, max_relays):
        assert stop_on_denial is True
        assert max_relays == 2
        diagnostics.append("relay_1=upstream_403")
        return iter(())

    monkeypatch.setattr(statarea.public_relay, "fetches", denied)
    with pytest.raises(cffi_http.SourceDenied) as error:
        statarea.fetch_day("2026-12-09")

    assert error.value.status == 403
    assert statarea.diagnostics()["status"] == "blocked"


def test_challenge_body_is_terminal_even_when_http_200(monkeypatch):
    calls = []
    challenge = "<html>Checking your browser</html>"
    monkeypatch.setattr(statarea, "_urllib_get",
                        lambda _url: calls.append("urllib") or (200, challenge))
    monkeypatch.setattr(statarea, "_cffi_get",
                        lambda *_: calls.append("curl") or (200, FULL_PAGE))

    with pytest.raises(RuntimeError, match="challenge/interstitial"):
        statarea.fetch_day("2026-12-09")

    assert calls == ["urllib"]
    assert statarea.diagnostics()["status"] == "blocked"
