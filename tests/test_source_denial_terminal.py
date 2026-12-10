"""Stop-on-denial policy: an explicit source refusal terminates the fetch.

docs/operator/SOURCES.md: "stop-on-denial/backoff/challenge behavior. No
solver, paid proxy or silent alternate transport." These tests pin that an
explicit 401/403/429 (or a challenge interstitial) never reaches the relay,
browser or identity-ladder fallbacks, while ordinary transport failures keep
the existing fallbacks. All evidence is synthetic; nothing touches the network.
"""
from __future__ import annotations

import urllib.error

import pytest

from edgefactory.sources import (
    cffi_http,
    predictz,
    prosoccer,
    public_relay,
    soccervista,
    windrawwin,
)

PREDICTZ_HTML = """
<html><title>PredictZ</title><body>
<div class="pttr ptcnt"><div class="pttd ptlg"><h2><a>England Premier League Tips</a></h2></div></div>
<div class="pttr ptcnt"><div class="pttd ptgame"><a>Alpha v Beta</a></div>
<div class="ptpredboxsml">Home 2-1</div>
<div class="pttd ptodds"><a>1.80</a></div><div class="pttd ptodds"><a>3.40</a></div><div class="pttd ptodds"><a>4.20</a></div></div>
</body></html>
"""

CHALLENGE_HTML = ("<html><head><title>Just a moment...</title></head>"
                  "<body>cf-browser-verification challenge-platform</body></html>")


class FakeResponse:
    def __init__(self, status, text=""):
        self.status_code = status
        self.text = text


def _no_relays(monkeypatch):
    """Any relay use in a denial scenario is a policy violation."""
    monkeypatch.setattr(public_relay, "fetches",
                        lambda *a, **k: pytest.fail("relay used after explicit denial"))


# --------------------------------------------------------------------------
# cffi_http: denials stop on the first attempt, no fingerprint rotation.
# --------------------------------------------------------------------------

def test_cffi_http_denial_raises_immediately_without_retry_or_rotation(monkeypatch):
    calls, impersonations = [], []
    monkeypatch.setattr(cffi_http.cr, "get",
                        lambda url, *, impersonate, timeout, headers:
                        calls.append(url) or impersonations.append(impersonate)
                        or FakeResponse(403))
    monkeypatch.setattr(cffi_http.time, "sleep", lambda *_: pytest.fail("denial slept"))
    with pytest.raises(cffi_http.SourceDenied) as exc:
        cffi_http.get("https://example.invalid/page/")
    assert exc.value.status == 403
    assert "HTTP 403" in str(exc.value) and "secret" not in str(exc.value).lower()
    assert len(calls) == 1  # no retry, no firefox133 fallback attempt


@pytest.mark.parametrize("status", [401, 403, 429])
def test_cffi_http_every_explicit_denial_status_is_terminal(monkeypatch, status):
    monkeypatch.setattr(cffi_http.cr, "get",
                        lambda *_a, **_k: FakeResponse(status))
    with pytest.raises(cffi_http.SourceDenied) as exc:
        cffi_http.get("https://example.invalid/page/")
    assert exc.value.status == status


def test_cffi_http_non_denials_keep_existing_behaviour(monkeypatch):
    monkeypatch.setattr(cffi_http.cr, "get",
                        lambda url, *, impersonate, timeout, headers: FakeResponse(200, "body"))
    assert cffi_http.get("https://example.invalid/page/") == "body"
    monkeypatch.setattr(cffi_http.cr, "get", lambda *_a, **_k: FakeResponse(404))
    assert cffi_http.get("https://example.invalid/page/") is None
    monkeypatch.setattr(cffi_http.cr, "get", lambda *_a, **_k: FakeResponse(410))
    assert cffi_http.get("https://example.invalid/page/") is None
    # A 5xx is a server fault, not a refusal: the bounded retry still applies.
    attempts = []
    monkeypatch.setattr(cffi_http.cr, "get",
                        lambda *_a, **_k: attempts.append(1) or FakeResponse(500))
    monkeypatch.setattr(cffi_http.time, "sleep", lambda *_: None)
    with pytest.raises(RuntimeError, match="failed after 3 tries: HTTP 500"):
        cffi_http.get("https://example.invalid/page/")
    assert len(attempts) == 3


# --------------------------------------------------------------------------
# PredictZ: denial or challenge page never reaches relays/browser.
# --------------------------------------------------------------------------

def test_predictz_source_denial_is_terminal(monkeypatch):
    monkeypatch.setattr(predictz, "cffi_get",
                        lambda _url: (_ for _ in ()).throw(cffi_http.SourceDenied(403)))
    _no_relays(monkeypatch)
    monkeypatch.setattr(predictz, "_browser_get",
                        lambda _url: pytest.fail("browser used after explicit denial"))
    with pytest.raises(predictz.PredictZDenied) as exc:
        predictz._get("https://www.predictz.com/predictions/20261210/")
    assert exc.value.reason == "http_403"
    assert "source denied" in str(exc.value)


@pytest.mark.parametrize("status", [401, 429])
def test_predictz_every_denial_status_is_terminal(monkeypatch, status):
    monkeypatch.setattr(predictz, "cffi_get",
                        lambda _url: (_ for _ in ()).throw(cffi_http.SourceDenied(status)))
    _no_relays(monkeypatch)
    with pytest.raises(predictz.PredictZDenied) as exc:
        predictz._get("https://www.predictz.com/predictions/20261210/")
    assert exc.value.reason == f"http_{status}"


def test_predictz_challenge_page_is_terminal_without_transports(monkeypatch):
    monkeypatch.setattr(predictz, "cffi_get", lambda _url: CHALLENGE_HTML)
    _no_relays(monkeypatch)
    monkeypatch.setattr(predictz, "_browser_get",
                        lambda _url: pytest.fail("browser used after challenge"))
    with pytest.raises(predictz.PredictZDenied) as exc:
        predictz._get("https://www.predictz.com/predictions/20261210/")
    assert exc.value.reason == "challenge_page"


def test_predictz_generic_transport_failure_still_uses_operator_relay(monkeypatch):
    # The source never answered here: the relay remains the opted-in path.
    monkeypatch.setattr(predictz, "cffi_get",
                        lambda _url: (_ for _ in ()).throw(RuntimeError("connection reset")))
    monkeypatch.setattr(public_relay, "fetches",
                        lambda url, **kwargs: iter([("https://worker", PREDICTZ_HTML.encode())]))
    rows = predictz.fetch_day("2026-09-30")
    assert rows[0]["pick"] == "home"


# --------------------------------------------------------------------------
# WinDrawWin: same terminality, no browser path.
# --------------------------------------------------------------------------

def test_windrawwin_source_denial_is_terminal(monkeypatch):
    monkeypatch.setattr(windrawwin, "cffi_get",
                        lambda _url: (_ for _ in ()).throw(cffi_http.SourceDenied(403)))
    _no_relays(monkeypatch)
    with pytest.raises(windrawwin.WindrawwinDenied) as exc:
        windrawwin._get("https://www.windrawwin.com/predictions/today/")
    assert exc.value.reason == "http_403"


def test_windrawwin_challenge_page_is_terminal(monkeypatch):
    monkeypatch.setattr(windrawwin, "cffi_get", lambda _url: CHALLENGE_HTML)
    _no_relays(monkeypatch)
    with pytest.raises(windrawwin.WindrawwinDenied, match="challenge_page"):
        windrawwin._get("https://www.windrawwin.com/predictions/today/")


def test_windrawwin_generic_transport_failure_still_uses_operator_relay(monkeypatch):
    monkeypatch.setattr(windrawwin, "cffi_get",
                        lambda _url: (_ for _ in ()).throw(RuntimeError("connection reset")))
    monkeypatch.setattr(public_relay, "fetches", lambda url, *, timeout=40: iter([]))
    with pytest.raises(RuntimeError, match="WinDrawWin GET failed"):
        windrawwin._get("https://www.windrawwin.com/predictions/today/")


# --------------------------------------------------------------------------
# ProSoccer / SoccerVista: the urllib->curl_cffi ladder stops at a denial.
# --------------------------------------------------------------------------

def test_prosoccer_denial_stops_the_transport_ladder(monkeypatch):
    monkeypatch.setattr(prosoccer, "_cffi_get",
                        lambda _url, _identity: (_ for _ in ()).throw(cffi_http.SourceDenied(403)))
    monkeypatch.setattr(prosoccer, "_urllib_get",
                        lambda _url: (_ for _ in ()).throw(cffi_http.SourceDenied(403)))
    _no_relays(monkeypatch)
    with pytest.raises(cffi_http.SourceDenied):
        prosoccer._get("https://www.prosoccer.gr/en/football/predictions/today.html")


def test_prosoccer_urllib_http_403_is_a_denial(monkeypatch):
    def denied(_req, timeout):
        raise urllib.error.HTTPError("https://x", 403, "Forbidden", {}, None)
    monkeypatch.setattr(prosoccer.urllib.request, "urlopen", denied)
    monkeypatch.setattr(prosoccer, "_cffi_get",
                        lambda _url, _identity: pytest.fail("identity ladder used after denial"))
    _no_relays(monkeypatch)
    with pytest.raises(cffi_http.SourceDenied) as exc:
        prosoccer._get("https://www.prosoccer.gr/en/football/predictions/today.html")
    assert exc.value.status == 403


def test_prosoccer_generic_transport_failure_still_falls_back(monkeypatch):
    monkeypatch.setattr(prosoccer, "_urllib_get",
                        lambda _url: (_ for _ in ()).throw(RuntimeError("timeout")))
    monkeypatch.setattr(prosoccer, "_cffi_get",
                        lambda _url, _identity: (_ for _ in ()).throw(RuntimeError("timeout")))
    monkeypatch.setattr(public_relay, "fetches", lambda url: iter([]))
    with pytest.raises(RuntimeError, match="ProSoccer GET failed"):
        prosoccer._get("https://www.prosoccer.gr/en/football/predictions/today.html")


def test_soccervista_denial_stops_the_transport_ladder(monkeypatch):
    monkeypatch.setattr(soccervista, "_cffi_get",
                        lambda _url, _identity: (_ for _ in ()).throw(cffi_http.SourceDenied(429)))
    monkeypatch.setattr(soccervista, "_urllib_get",
                        lambda _url: (_ for _ in ()).throw(cffi_http.SourceDenied(429)))
    _no_relays(monkeypatch)
    with pytest.raises(cffi_http.SourceDenied) as exc:
        soccervista._get("https://www.soccervista.com/")
    assert exc.value.status == 429


def test_soccervista_generic_transport_failure_still_falls_back(monkeypatch):
    monkeypatch.setattr(soccervista, "_urllib_get",
                        lambda _url: (_ for _ in ()).throw(RuntimeError("timeout")))
    monkeypatch.setattr(soccervista, "_cffi_get",
                        lambda _url, _identity: (_ for _ in ()).throw(RuntimeError("timeout")))
    monkeypatch.setattr(public_relay, "fetches", lambda url: iter([]))
    with pytest.raises(RuntimeError, match="SoccerVista GET failed"):
        soccervista._get("https://www.soccervista.com/")


def test_denial_messages_stay_bounded_and_credential_free(monkeypatch):
    monkeypatch.setattr(predictz, "cffi_get",
                        lambda _url: (_ for _ in ()).throw(cffi_http.SourceDenied(403)))
    for exc in (predictz.PredictZDenied("http_403"),
                windrawwin.WindrawwinDenied("challenge_page"),
                cffi_http.SourceDenied(429)):
        text = str(exc)
        assert len(text) < 200
        assert not any(word in text.lower() for word in ("token", "key=", "https://"))
