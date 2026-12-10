from __future__ import annotations

import json

from edgefactory.sources import public_relay


def test_configured_relays_fail_over_and_validate_exact_source(monkeypatch):
    source = "https://scoutingstats.ai/api/fixtures/2026-09-30"
    monkeypatch.setenv(public_relay.URLS_ENV, "https://relay-one,https://relay-two")
    monkeypatch.setenv(public_relay.TOKEN_ENV, "secret")
    calls = []

    class Response:
        def __init__(self, payload):
            self.payload = payload

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def read(self, _limit):
            return json.dumps(self.payload).encode()

    def open_(request, timeout):
        calls.append((request.full_url, json.loads(request.data), timeout))
        if request.full_url.endswith("one"):
            raise OSError("down")
        return Response({"source_url": source, "status": 200, "body": '{"upcoming":{}}'})

    monkeypatch.setattr(public_relay.urllib.request, "urlopen", open_)
    rows = list(public_relay.fetches(source))
    assert rows == [("https://relay-two", b'{"upcoming":{}}')]
    assert calls[1][1] == {"token": "secret", "url": source}


def test_relay_rejects_wrong_provenance(monkeypatch):
    source = "https://scoutingstats.ai/api/fixtures/2026-09-30"
    monkeypatch.setenv(public_relay.URLS_ENV, "https://relay")
    monkeypatch.setenv(public_relay.TOKEN_ENV, "secret")

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def read(self, _limit):
            return json.dumps({"source_url": source + "-wrong", "status": 200, "body": "{}"}).encode()

    monkeypatch.setattr(public_relay.urllib.request, "urlopen", lambda *_a, **_k: Response())
    assert list(public_relay.fetches(source)) == []


def test_relay_http_error_reports_only_status_and_validated_upstream(monkeypatch):
    import io
    import urllib.error
    source = 'https://www.predictz.com/predictions/20261204/'
    monkeypatch.setenv(public_relay.URLS_ENV, 'https://relay.example/private-secret')
    monkeypatch.setenv(public_relay.TOKEN_ENV, 'sensitive-token')
    def open_(request, timeout):
        payload = {'source_url': source, 'status': 403, 'body': 'sensitive-body'}
        raise urllib.error.HTTPError(request.full_url, 502, 'sensitive-error', {},
                                     io.BytesIO(json.dumps(payload).encode()))
    monkeypatch.setattr(public_relay.urllib.request, 'urlopen', open_)
    diagnostics = []
    assert list(public_relay.fetches(source, diagnostics=diagnostics)) == []
    assert diagnostics == ['relay_1=http_502_upstream_403']


def test_relay_failed_wrong_provenance_never_reports_untrusted_status(monkeypatch):
    import io
    import urllib.error
    source = 'https://www.predictz.com/predictions/20261204/'
    monkeypatch.setenv(public_relay.URLS_ENV, 'https://relay.example')
    monkeypatch.setenv(public_relay.TOKEN_ENV, 'sensitive-token')
    def open_(request, timeout):
        payload = {'source_url': source + 'wrong', 'status': 403}
        raise urllib.error.HTTPError(request.full_url, 502, 'error', {},
                                     io.BytesIO(json.dumps(payload).encode()))
    monkeypatch.setattr(public_relay.urllib.request, 'urlopen', open_)
    diagnostics = []
    assert list(public_relay.fetches(source, diagnostics=diagnostics)) == []
    assert diagnostics == ['relay_1=http_502']


def test_relay_envelope_upstream_error_does_not_stop_next_relay(monkeypatch):
    source = 'https://www.predictz.com/predictions/20261204/'
    monkeypatch.setenv(public_relay.URLS_ENV, 'https://one,https://two')
    monkeypatch.setenv(public_relay.TOKEN_ENV, 'token')
    class Response:
        def __init__(self, payload): self.payload = payload
        def __enter__(self): return self
        def __exit__(self, *_): pass
        def read(self, _): return json.dumps(self.payload).encode()
    def open_(request, timeout):
        return Response({'source_url': source, 'status': 403 if request.full_url.endswith('one') else 200,
                         'body': 'no' if request.full_url.endswith('one') else 'PredictZ data'})
    monkeypatch.setattr(public_relay.urllib.request, 'urlopen', open_)
    diagnostics = []
    assert list(public_relay.fetches(source, diagnostics=diagnostics)) == [('https://two', b'PredictZ data')]
    assert diagnostics == ['relay_1=upstream_403']


def test_stop_on_denial_does_not_rotate_after_upstream_403(monkeypatch):
    import io
    import urllib.error

    source = "https://provider.example/archive/day"
    monkeypatch.setenv(public_relay.URLS_ENV, "https://one,https://two")
    monkeypatch.setenv(public_relay.TOKEN_ENV, "token")
    calls = []

    def open_(request, timeout):
        calls.append(request.full_url)
        payload = {"source_url": source, "status": 403, "body": "denied"}
        raise urllib.error.HTTPError(request.full_url, 502, "bad gateway", {},
                                     io.BytesIO(json.dumps(payload).encode()))

    monkeypatch.setattr(public_relay.urllib.request, "urlopen", open_)
    diagnostics = []
    assert list(public_relay.fetches(source, diagnostics=diagnostics,
                                     stop_on_denial=True)) == []
    assert calls == ["https://one"]
    assert diagnostics == ["relay_1=http_502_upstream_403"]


def test_relay_accepts_numeric_string_success_status(monkeypatch):
    source = 'https://www.predictz.com/predictions/20261204/'
    monkeypatch.setenv(public_relay.URLS_ENV, 'https://relay')
    monkeypatch.setenv(public_relay.TOKEN_ENV, 'token')
    class Response:
        def __enter__(self): return self
        def __exit__(self, *_): pass
        def read(self, _): return json.dumps({'source_url': source, 'status': '200', 'body': 'ok'}).encode()
    monkeypatch.setattr(public_relay.urllib.request, 'urlopen', lambda *_args, **_kwargs: Response())
    assert list(public_relay.fetches(source)) == [('https://relay', b'ok')]
