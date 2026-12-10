from __future__ import annotations

import pytest

from edgefactory.sources import predictz, public_relay, windrawwin

PREDICTZ_HTML = """
<html><title>PredictZ</title><body>
<div class="pttr ptcnt"><div class="pttd ptlg"><h2><a>England Premier League Tips</a></h2></div></div>
<div class="pttr ptcnt"><div class="pttd ptgame"><a>Alpha v Beta</a></div>
<div class="ptpredboxsml">Home 2-1</div>
<div class="pttd ptodds"><a>1.80</a></div><div class="pttd ptodds"><a>3.40</a></div><div class="pttd ptodds"><a>4.20</a></div></div>
</body></html>
"""

WDW_HTML = """
<html><title>WinDrawWin</title><body>
<div class="wttr"><a href="https://www.windrawwin.com/predictions/england-premier-league/">England Premier League</a></div>
<div class="wttr"><a class="wtdesklnk">Alpha v Beta</a>
<div class="wttd wtprd">Home Win</div><div class="wttd wtstk">Medium</div><div class="wttd wtsc">2-1</div></div>
</body></html>
"""


def test_predictz_falls_back_to_operator_relay(monkeypatch):
    # Non-denial transport failure: the source never answered, so the
    # operator-configured relay stays the opted-in path. An explicit denial
    # (401/403/429/challenge) is terminal - see test_source_denial_terminal.py.
    monkeypatch.setattr(predictz, "cffi_get", lambda _url: (_ for _ in ()).throw(RuntimeError("connection reset by peer")))
    monkeypatch.setattr(
        public_relay,
        "fetches",
        lambda url, **kwargs: iter([("https://worker", PREDICTZ_HTML.encode())]),
    )

    rows = predictz.fetch_day("2026-09-30")
    assert len(rows) == 1
    assert rows[0]["home"] == "Alpha"
    assert rows[0]["pick"] == "home"


def test_predictz_rejects_unvalidated_relay_body(monkeypatch):
    monkeypatch.setattr(predictz, "cffi_get", lambda _url: (_ for _ in ()).throw(RuntimeError("connection reset by peer")))
    monkeypatch.setattr(
        public_relay,
        "fetches",
        lambda url, **kwargs: iter([("https://worker", b"<html>wrong host</html>")]),
    )

    with pytest.raises(RuntimeError, match="PredictZ GET failed"):
        predictz._get("https://www.predictz.com/predictions/20260930/")


def test_windrawwin_falls_back_to_operator_relay(monkeypatch):
    monkeypatch.setattr(windrawwin, "cffi_get", lambda _url: (_ for _ in ()).throw(RuntimeError("connection reset by peer")))
    monkeypatch.setattr(
        public_relay,
        "fetches",
        lambda url, *, timeout=40: iter([("https://worker", WDW_HTML.encode())]),
    )

    rows = windrawwin.fetch_day(__import__("datetime").date.today().isoformat())
    assert len(rows) == 1
    assert rows[0]["home"] == "Alpha"
    assert rows[0]["pick"] == "home"


def test_windrawwin_rejects_unvalidated_relay_body(monkeypatch):
    monkeypatch.setattr(windrawwin, "cffi_get", lambda _url: (_ for _ in ()).throw(RuntimeError("connection reset by peer")))
    monkeypatch.setattr(
        public_relay,
        "fetches",
        lambda url, **kwargs: iter([("https://worker", b"<html>wrong host</html>")]),
    )

    with pytest.raises(RuntimeError, match="WinDrawWin GET failed"):
        windrawwin._get("https://www.windrawwin.com/predictions/today/")


def test_predictz_empty_direct_response_tries_relay(monkeypatch):
    monkeypatch.setattr(predictz, 'cffi_get', lambda _url: None)
    monkeypatch.setattr(public_relay, 'fetches', lambda *args, **kwargs:
                        iter([('relay', PREDICTZ_HTML.encode())]))
    assert predictz.fetch_day('2026-12-04')[0]['pick'] == 'home'


def test_predictz_empty_response_without_relay_fails_retryably(monkeypatch):
    monkeypatch.setattr(predictz, 'cffi_get', lambda _url: '')
    monkeypatch.setattr(public_relay, 'fetches', lambda *args, **kwargs: iter([]))
    with pytest.raises(RuntimeError, match='PredictZ GET failed'):
        predictz.fetch_day('2026-12-04')


def test_predictz_branded_page_without_predictions_is_not_marked_success(monkeypatch):
    monkeypatch.setattr(predictz, 'cffi_get', lambda _url: '<html>PredictZ</html>')
    with pytest.raises(RuntimeError, match='no_usable_predictions'):
        predictz.fetch_day('2026-12-04')


def test_predictz_pre_archive_date_still_returns_empty(monkeypatch):
    monkeypatch.setattr(predictz, 'cffi_get', lambda _url: pytest.fail('should not request'))
    assert predictz.fetch_day('2025-01-01') == []


def test_predictz_branded_unusable_direct_page_falls_back_to_relay(monkeypatch):
    monkeypatch.setattr(predictz, 'cffi_get', lambda _url: '<html>PredictZ challenge</html>')
    monkeypatch.setattr(public_relay, 'fetches', lambda *args, **kwargs:
                        iter([('https://relay', PREDICTZ_HTML.encode())]))
    row = predictz.fetch_day('2026-12-04')[0]
    assert (row['date'], row['home'], row['away'], row['pick']) == (
        '2026-12-04', 'Alpha', 'Beta', 'home')


def test_predictz_rejects_unusable_relay_and_tries_next(monkeypatch):
    monkeypatch.setattr(predictz, 'cffi_get', lambda _url: None)
    monkeypatch.setattr(public_relay, 'fetches', lambda *args, **kwargs: iter([
        ('https://private-relay', b'<html>PredictZ captcha</html>'),
        ('https://second-relay', PREDICTZ_HTML.encode())]))
    assert predictz.fetch_day('2026-12-04')[0]['pick'] == 'home'


def test_predictz_failed_transports_keep_bounded_status_without_secrets(monkeypatch):
    monkeypatch.setattr(predictz, 'cffi_get', lambda _url: (_ for _ in ()).throw(
        RuntimeError('GET failed HTTP 502 secret-text')))
    def failed(_url, *, diagnostics):
        diagnostics.append('relay_1=http_502_upstream_403')
        return iter([])
    monkeypatch.setattr(public_relay, 'fetches', failed)
    with pytest.raises(RuntimeError) as exc:
        predictz.fetch_day('2026-12-04')
    assert 'direct=http_502' in str(exc.value)
    assert 'relay_1=http_502_upstream_403' in str(exc.value)
    assert 'secret-text' not in str(exc.value)


def test_predictz_browser_is_opt_in_today_only_and_uses_validated_page(monkeypatch):
    from datetime import date, timedelta
    monkeypatch.setattr(predictz, 'cffi_get', lambda _: (_ for _ in ()).throw(RuntimeError('HTTP 503')))
    monkeypatch.setattr(public_relay, 'fetches', lambda *a, **k: iter([]))
    calls = []
    monkeypatch.setattr(predictz, '_browser_get', lambda url: calls.append(url) or PREDICTZ_HTML)
    monkeypatch.delenv('EDGE_FACTORY_PREDICTZ_BROWSER', raising=False)
    with pytest.raises(RuntimeError): predictz.fetch_day(date.today().isoformat())
    assert not calls
    monkeypatch.setenv('EDGE_FACTORY_PREDICTZ_BROWSER', 'on')
    with pytest.raises(RuntimeError): predictz.fetch_day((date.today() - timedelta(days=1)).isoformat())
    assert not calls
    assert predictz.fetch_day(date.today().isoformat())[0]['pick'] == 'home'
    assert len(calls) == 1


def test_predictz_browser_envelope_provenance_and_auth(monkeypatch):
    import json
    source = 'https://www.predictz.com/predictions/20261204/'
    monkeypatch.setenv(public_relay.URLS_ENV, 'https://worker/private-secret')
    monkeypatch.setenv(public_relay.TOKEN_ENV, 'token-secret')
    class Response:
        def __init__(self, envelope): self.envelope = envelope
        def __enter__(self): return self
        def __exit__(self, *_): pass
        def read(self, _): return json.dumps(self.envelope).encode()
    good = {'operation': 'predictz_browser', 'transport': 'cloudflare_browser_rendering',
            'source_url': source, 'final_url': source, 'status': 200, 'body': PREDICTZ_HTML}
    def opener(req, timeout):
        assert timeout == 70
        assert json.loads(req.data) == {'token': 'token-secret', 'operation': 'predictz_browser', 'url': source}
        return Response(good)
    monkeypatch.setattr(predictz.urllib.request, 'urlopen', opener)
    assert predictz._browser_get(source) == PREDICTZ_HTML
    for key, value in [('source_url', source+'bad'), ('final_url', 'https://evil.example'),
                       ('status', 403), ('operation', 'wrong'), ('body', None)]:
        envelope = dict(good, **{key: value})
        monkeypatch.setattr(predictz.urllib.request, 'urlopen', lambda *_a, **_k: Response(envelope))
        with pytest.raises(ValueError): predictz._browser_get(source)


def test_predictz_browser_failed_fetch_does_not_leak_error(monkeypatch):
    from datetime import date
    monkeypatch.setattr(predictz, 'cffi_get', lambda _: (_ for _ in ()).throw(RuntimeError('HTTP 503')))
    monkeypatch.setattr(public_relay, 'fetches', lambda *a, **k: iter([]))
    monkeypatch.setenv('EDGE_FACTORY_PREDICTZ_BROWSER', 'on')
    monkeypatch.setattr(predictz, '_browser_get', lambda _: (_ for _ in ()).throw(RuntimeError('secret-token')))
    with pytest.raises(RuntimeError) as exc: predictz.fetch_day(date.today().isoformat())
    assert 'browser=unavailable_or_invalid' in str(exc.value)
    assert 'secret-token' not in str(exc.value)


def test_predictz_browser_rejects_challenge_and_direct_success_skips_browser(monkeypatch):
    from datetime import date
    today = date.today().isoformat()
    monkeypatch.setenv('EDGE_FACTORY_PREDICTZ_BROWSER', 'on')
    monkeypatch.setattr(public_relay, 'fetches', lambda *a, **k: iter([]))
    monkeypatch.setattr(predictz, 'cffi_get', lambda _: (_ for _ in ()).throw(RuntimeError('HTTP 503')))
    monkeypatch.setattr(predictz, '_browser_get', lambda _: '<html>PredictZ captcha</html>')
    with pytest.raises(RuntimeError, match='browser=unavailable_or_invalid'):
        predictz.fetch_day(today)
    monkeypatch.setattr(predictz, 'cffi_get', lambda _: PREDICTZ_HTML)
    monkeypatch.setattr(predictz, '_browser_get', lambda _: pytest.fail('must not use browser'))
    assert predictz.fetch_day(today)[0]['pick'] == 'home'


def test_predictz_worker_error_classification_is_bounded_and_never_leaks(monkeypatch):
    import io
    import json
    import urllib.error
    from datetime import date
    monkeypatch.setenv(public_relay.URLS_ENV, 'https://worker/private-secret')
    monkeypatch.setenv(public_relay.TOKEN_ENV, 'token-secret')
    monkeypatch.setenv('EDGE_FACTORY_PREDICTZ_BROWSER', 'on')
    monkeypatch.setattr(predictz, 'cffi_get', lambda _: (_ for _ in ()).throw(RuntimeError('HTTP 503')))
    monkeypatch.setattr(public_relay, 'fetches', lambda *a, **k: iter([]))
    url = f'https://www.predictz.com/predictions/{date.today():%Y%m%d}/'
    envelope = {'operation': 'predictz_browser', 'transport': 'cloudflare_browser_rendering',
                'source_url': url, 'error': 'navigation_rejected', 'status': 403}
    def reject(body):
        def send(*_a, **_k):
            raise urllib.error.HTTPError('https://worker/private-secret', 502, 'secret', {}, io.BytesIO(body))
        monkeypatch.setattr(predictz.urllib.request, 'urlopen', send)
        with pytest.raises(RuntimeError) as exc:
            predictz.fetch_day(date.today().isoformat())
        assert 'private-secret' not in str(exc.value)
        assert 'token-secret' not in str(exc.value)
        return str(exc.value)
    assert 'browser=navigation_rejected_upstream_403' in reject(json.dumps(envelope).encode())
    envelope['error'] = 'token-secret'
    assert 'browser=unavailable_or_invalid' in reject(json.dumps(envelope).encode())
    assert 'browser=unavailable_or_invalid' in reject(b'x' * 5000)
