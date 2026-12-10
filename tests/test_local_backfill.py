from __future__ import annotations

import importlib.util
import json
import sys
import types
from pathlib import Path

import pytest

from edgefactory.sources import cffi_http, prosoccer

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "local_backfill.py"
SPEC = importlib.util.spec_from_file_location("local_backfill", SCRIPT)
local_backfill = importlib.util.module_from_spec(SPEC)
assert SPEC is not None and SPEC.loader is not None
SPEC.loader.exec_module(local_backfill)


def _install_source(monkeypatch, name: str, fetch_day):
    module = types.ModuleType(f"edgefactory.sources.{name}")
    module.COLUMNS = ["date", "home", "away"]
    module.fetch_day = fetch_day
    monkeypatch.setitem(sys.modules, f"edgefactory.sources.{name}", module)
    return module


def test_retryable_not_served_yet_leaves_day_open(monkeypatch, tmp_path, capsys):
    source = "unit_prosoccer_open"

    def fetch_day(day):
        raise prosoccer.NotServedYet(f"requested {day} but served yesterday")

    _install_source(monkeypatch, source, fetch_day)
    monkeypatch.setattr(local_backfill, "LOCALDATA", tmp_path)
    monkeypatch.setattr(
        sys,
        "argv",
        ["local_backfill.py", source, "2026-09-30", "2026-09-30", "--max-seconds", "60"],
    )

    with pytest.raises(SystemExit) as exc:
        local_backfill.main()

    assert exc.value.code == 1
    state = json.loads((tmp_path / f"state_{source}.json").read_text())
    assert state["done"] == []
    assert state["failures"]["2026-09-30"].startswith("requested 2026-09-30")
    assert "FAILED" in capsys.readouterr().out


def test_explicit_denial_stops_batch_and_leaves_unrequested_days_open(
    monkeypatch, tmp_path, capsys
):
    source = "unit_explicit_denial"
    calls = []

    def fetch_day(day):
        calls.append(day)
        if day == "2026-09-02":
            raise cffi_http.SourceDenied(429)
        return [{"date": day, "home": "Alpha", "away": "Beta"}]

    _install_source(monkeypatch, source, fetch_day)
    monkeypatch.setattr(local_backfill, "LOCALDATA", tmp_path)
    monkeypatch.setattr(sys, "argv", [
        "local_backfill.py", source, "2026-09-01", "2026-09-03"])

    with pytest.raises(SystemExit) as exc:
        local_backfill.main()

    assert exc.value.code == 1
    assert calls == ["2026-09-01", "2026-09-02"]
    state = json.loads((tmp_path / f"state_{source}.json").read_text())
    assert state["done"] == ["2026-09-01"]
    assert state["failures"] == {"2026-09-02": "source denied: HTTP 429"}
    assert "explicit denial" in capsys.readouterr().err


def test_zero_row_error_diagnostics_keep_statarea_date_retryable(monkeypatch, tmp_path, capsys):
    source = "unit_statarea_shell"
    module = _install_source(monkeypatch, source, lambda _day: [])
    module.diagnostics = lambda: {"status": "error", "http_statuses": [200, 200],
                                  "rows": 0}
    monkeypatch.setattr(local_backfill, "LOCALDATA", tmp_path)
    monkeypatch.setattr(sys, "argv", [
        "local_backfill.py", source, "2026-09-30", "2026-09-30", "--max-seconds", "60"])

    with pytest.raises(SystemExit) as exc:
        local_backfill.main()

    assert exc.value.code == 1
    state = json.loads((tmp_path / f"state_{source}.json").read_text())
    assert state["done"] == []
    assert "status=error" in state["failures"]["2026-09-30"]
    assert "not an empty slate" in capsys.readouterr().out


def test_successful_empty_day_still_marks_done_for_other_sources(monkeypatch, tmp_path):
    source = "unit_empty_ok"
    _install_source(monkeypatch, source, lambda day: [])
    monkeypatch.setattr(local_backfill, "LOCALDATA", tmp_path)
    monkeypatch.setattr(
        sys,
        "argv",
        ["local_backfill.py", source, "2026-09-30", "2026-09-30", "--max-seconds", "60"],
    )

    local_backfill.main()

    state = json.loads((tmp_path / f"state_{source}.json").read_text())
    assert state["done"] == ["2026-09-30"]


def test_time_budget_leaves_unattempted_day_open_and_exits_nonzero(
    monkeypatch, tmp_path, capsys
):
    source = "unit_budget_open"
    _install_source(monkeypatch, source, lambda day: pytest.fail("must remain unattempted"))
    monkeypatch.setattr(local_backfill, "LOCALDATA", tmp_path)
    ticks = iter([0.0, 1.0, 2.0])
    monkeypatch.setattr(local_backfill.time, "time", lambda: next(ticks))
    monkeypatch.setattr(
        sys,
        "argv",
        ["local_backfill.py", source, "2026-09-30", "2026-09-30", "--max-seconds", "0"],
    )

    with pytest.raises(SystemExit) as exc:
        local_backfill.main()

    assert exc.value.code == 1
    state = json.loads((tmp_path / f"state_{source}.json").read_text())
    assert state["done"] == []
    assert "INCOMPLETE" in capsys.readouterr().out


# ---- OP-01 T4(a): a 403/auth zero-row day is not a finished day ----

def _install_source_with_diag(monkeypatch, name, fetch_day, diagnostics):
    module = _install_source(monkeypatch, name, fetch_day)
    module.diagnostics = diagnostics
    return module


def test_auth_zero_row_day_stays_retryable(monkeypatch, tmp_path, capsys):
    """bzzoiro_odds swallows HTTP 403 and returns [] with status=auth.
    That day must stay open so a later run retries it."""
    source = "unit_auth_zero"
    _install_source_with_diag(
        monkeypatch, source, lambda day: [],
        lambda: {"status": "auth", "http_statuses": [403],
                 "quota_hint": "auth_or_quota"},
    )
    monkeypatch.setattr(local_backfill, "LOCALDATA", tmp_path)
    monkeypatch.setattr(sys, "argv", ["local_backfill.py", source,
                                      "2026-10-02", "2026-10-03",
                                      "--max-seconds", "60"])
    with pytest.raises(SystemExit) as exc:
        local_backfill.main()
    assert exc.value.code == 1
    state = json.loads((tmp_path / f"state_{source}.json").read_text())
    assert state["done"] == []
    for day in ("2026-10-02", "2026-10-03"):
        assert "status=auth" in state["failures"][day]
        assert "http=403" in state["failures"][day]
    assert "ZERO-ROW NOT DONE" in capsys.readouterr().out


def test_quota_and_unavailable_zero_rows_also_stay_open(monkeypatch, tmp_path):
    for status, codes in (("quota", [429]), ("unavailable", [500])):
        source = f"unit_zero_{status}"
        _install_source_with_diag(
            monkeypatch, source, lambda day: [],
            lambda status=status, codes=codes: {"status": status,
                                                "http_statuses": codes},
        )
        monkeypatch.setattr(local_backfill, "LOCALDATA", tmp_path)
        monkeypatch.setattr(sys, "argv", ["local_backfill.py", source,
                                          "2026-10-02", "2026-10-02",
                                          "--max-seconds", "60"])
        with pytest.raises(SystemExit):
            local_backfill.main()
        state = json.loads((tmp_path / f"state_{source}.json").read_text())
        assert state["done"] == []


def test_genuinely_empty_slate_with_diagnostics_still_completes(monkeypatch, tmp_path):
    """status=empty is an honest empty day — it must still be marked done,
    so the redo rule cannot turn quiet calendars into infinite retries."""
    source = "unit_zero_empty"
    _install_source_with_diag(
        monkeypatch, source, lambda day: [],
        lambda: {"status": "empty", "http_statuses": [], "quota_hint": "none_observed"},
    )
    monkeypatch.setattr(local_backfill, "LOCALDATA", tmp_path)
    monkeypatch.setattr(sys, "argv", ["local_backfill.py", source,
                                      "2026-10-02", "2026-10-02",
                                      "--max-seconds", "60"])
    local_backfill.main()
    state = json.loads((tmp_path / f"state_{source}.json").read_text())
    assert state["done"] == ["2026-10-02"]
    assert state["failures"] == {}


def test_bzzoiro_odds_auth_zero_row_is_classified_retryable():
    """Pin the real adapter's contract that the rule keys off."""
    from edgefactory.sources import bzzoiro_odds
    assert callable(getattr(bzzoiro_odds, "diagnostics", None))
    src = (ROOT / "src" / "edgefactory" / "sources" / "bzzoiro_odds.py").read_text()
    assert 'status"] = "auth"' in src        # 401/403 -> auth, rows == []
    assert "auth" in local_backfill.inspect_retryable_statuses()


@pytest.mark.parametrize('source', ['scoutingstats', 'vitibet'])
def test_schedule_capture_stamps_response_time_without_mutating_or_laundering_old_rows(source):
    old = dict(date='2026-10-26', home='Alpha', away='Bravo', kickoff='2026-10-26T16:00:00Z')
    stamped = local_backfill.stamp_schedule_capture(source, [old], captured_at='2026-10-26T04:00:00Z')[0]
    assert 'captured_at' not in old
    assert stamped['captured_at'] == '2026-10-26T04:00:00Z'
    assert stamped['kickoff_origin'] == 'provider_explicit_offset'
    assert stamped['fixture_identity_origin'] == 'provider_participants'
    assert stamped['source'] == source
    later = dict(stamped, captured_at='2026-10-26T05:00:00Z')
    assert local_backfill.dedup_key(stamped, []) == local_backfill.dedup_key(later, [])
    assert local_backfill.dedup_key(old, []) == local_backfill.dedup_key(stamped, [])
    kept = local_backfill.retain_schedule_history(stamped, later)
    history = json.loads(kept['schedule_history'])
    assert len(history) == 1 and history[0]['captured_at'] == stamped['captured_at']
    assert json.loads(local_backfill.retain_schedule_history(old, stamped)['schedule_history']) == []


@pytest.mark.parametrize('source', ['scoutingstats', 'vitibet'])
def test_schedule_capture_survives_existing_backfill_csv_writer(monkeypatch, tmp_path, source):
    import csv
    import gzip
    module = _install_source(monkeypatch, source, lambda day: [dict(date=day, home='Alpha', away='Bravo',
        kickoff=f'{day}T16:00:00Z')])
    module.COLUMNS += ['kickoff']
    monkeypatch.setattr(local_backfill, 'LOCALDATA', tmp_path)
    monkeypatch.setattr(sys, 'argv', ['local_backfill.py', source, '2026-10-26', '2026-10-26'])
    local_backfill.main()
    with gzip.open(tmp_path / f'{source}_2026-10.csv.gz', 'rt') as f:
        row = next(csv.DictReader(f))
    assert row['captured_at'] and row['captured_at'] != row['kickoff']
    assert row['kickoff_origin'] == 'provider_explicit_offset'
    assert row['source'] == source


def test_schedule_history_does_not_duplicate_prediction_units_or_retimestamp_legacy(monkeypatch, tmp_path):
    import csv
    import gzip
    source = 'scoutingstats'
    module = _install_source(monkeypatch, source, lambda day: [dict(date=day, home='Alpha', away='Bravo',
        kickoff=f'{day}T16:00:00Z', p1=.8)])
    module.COLUMNS += ['kickoff', 'p1']
    monkeypatch.setattr(local_backfill, 'LOCALDATA', tmp_path)
    monkeypatch.setattr(sys, 'argv', ['local_backfill.py', source, '2026-10-26', '2026-10-26'])
    local_backfill.main()
    (tmp_path / f'state_{source}.json').unlink()
    module.fetch_day = lambda day: [dict(date=day, home='Alpha', away='Bravo', kickoff=f'{day}T16:00:00Z', p1=.7)]
    local_backfill.main()
    with gzip.open(tmp_path / f'{source}_2026-10.csv.gz', 'rt') as f:
        rows = list(csv.DictReader(f))
    assert len(rows) == 1 and rows[0]['p1'] == '0.7'  # original latest-prediction semantics
    history = json.loads(rows[0]['schedule_history'])
    assert len(history) == 1 and 'p1' not in history[0]
    assert history[0]['captured_at'] and history[0]['kickoff'] == rows[0]['kickoff']


def test_bzzoiro_forward_snapshots_are_bucketed_by_event_month_across_boundary(monkeypatch, tmp_path):
    import csv
    import gzip

    def fetch(day):
        return [
            {'date': '2026-12-04', 'home': 'Alpha', 'away': 'Bravo',
             'event_id': '101', 'p1': '0.6' if day == '2026-11-30' else '0.7'},
            {'date': '2027-01-02', 'home': 'Gamma', 'away': 'Delta',
             'event_id': '202', 'p1': '0.8'},
        ]

    module = _install_source(monkeypatch, 'bzzoiro', fetch)
    module.COLUMNS += ['event_id', 'p1']
    monkeypatch.setattr(local_backfill, 'LOCALDATA', tmp_path)
    monkeypatch.setattr(sys, 'argv', ['local_backfill.py', 'bzzoiro', '2026-11-30', '2026-12-01'])
    local_backfill.main()
    assert not (tmp_path / 'bzzoiro_2026-11.csv.gz').exists()
    with gzip.open(tmp_path / 'bzzoiro_2026-12.csv.gz', 'rt') as f:
        rows = list(csv.DictReader(f))
    assert len(rows) == 1 and rows[0]['event_id'] == '101' and rows[0]['p1'] == '0.7'
    with gzip.open(tmp_path / 'bzzoiro_2027-01.csv.gz', 'rt') as f:
        rows = list(csv.DictReader(f))
    assert len(rows) == 1 and rows[0]['event_id'] == '202'


def test_other_sources_keep_requested_month_bucket(monkeypatch, tmp_path):
    source = 'unit_forward'
    _install_source(monkeypatch, source, lambda day: [dict(date='2026-12-04', home='Alpha', away='Bravo')])
    monkeypatch.setattr(local_backfill, 'LOCALDATA', tmp_path)
    monkeypatch.setattr(sys, 'argv', ['local_backfill.py', source, '2026-11-30', '2026-11-30'])
    local_backfill.main()
    assert (tmp_path / f'{source}_2026-11.csv.gz').exists()
    assert not (tmp_path / f'{source}_2026-12.csv.gz').exists()


def test_bzzoiro_observation_receipt_does_not_overwrite_vendor_timestamp():
    row = {'date': '2026-12-04', 'home': 'Alpha', 'away': 'Bravo',
           'captured_at': '2026-11-29T02:15:18Z'}
    stamped = local_backfill.stamp_schedule_capture(
        'bzzoiro', [row], captured_at='2026-12-01T04:00:00+00:00')[0]
    assert stamped['captured_at'] == row['captured_at']
    assert stamped['observed_at_utc'] == '2026-12-01T04:00:00+00:00'
    assert 'observed_at_utc' not in row


def test_bzzoiro_observation_receipt_is_written_through_csv_and_warehouse(monkeypatch, tmp_path):
    import csv
    import gzip
    import duckdb
    from edgefactory.sources.bzzoiro import COLUMNS
    from edgefactory.warehouse import _src_view
    module = _install_source(monkeypatch, 'bzzoiro', lambda day: [dict(
        date='2026-12-04', home='Alpha', away='Bravo', event_id='1',
        captured_at='2026-11-29T02:15:18Z')])
    module.COLUMNS = COLUMNS
    monkeypatch.setattr(local_backfill, 'LOCALDATA', tmp_path)
    monkeypatch.setattr(sys, 'argv', ['local_backfill.py', 'bzzoiro', '2026-11-30', '2026-11-30'])
    local_backfill.main()
    csv_path = tmp_path / 'bzzoiro_2026-12.csv.gz'
    with gzip.open(csv_path, 'rt') as f:
        row = next(csv.DictReader(f))
    assert row['captured_at'] == '2026-11-29T02:15:18Z'
    assert row['observed_at_utc']
    with duckdb.connect(':memory:') as con:
        _src_view(con, 'bzzoiro', str(csv_path), 'date, captured_at')
        result = con.execute('SELECT captured_at, observed_at_utc FROM bzzoiro').fetchone()
    assert result == (row['captured_at'], row['observed_at_utc'])


def test_predictz_unparseable_branded_response_remains_retryable(monkeypatch, tmp_path):
    from edgefactory.sources import predictz
    monkeypatch.setattr(predictz, 'cffi_get', lambda _url: '<html>PredictZ</html>')
    monkeypatch.setattr(local_backfill, 'LOCALDATA', tmp_path)
    monkeypatch.setattr(sys, 'argv', ['local_backfill.py', 'predictz', '2026-12-04', '2026-12-04'])
    with pytest.raises(SystemExit) as exc:
        local_backfill.main()
    assert exc.value.code == 1
    state = json.loads((tmp_path / 'state_predictz.json').read_text())
    assert state['done'] == []
    assert 'direct=no_usable_predictions' in state['failures']['2026-12-04']



def test_bzzoiro_changed_fixture_is_not_overwritten_by_reused_id(monkeypatch, tmp_path):
    import csv
    import gzip
    from edgefactory.sources.bzzoiro import COLUMNS

    fixture = dict(date='2026-12-04', home='Alpha', away='Bravo',
                   kickoff='2026-12-04T18:00:00Z', event_id='101', p1='0.6')
    module = _install_source(monkeypatch, 'bzzoiro', lambda day: [dict(fixture)])
    module.COLUMNS = COLUMNS
    monkeypatch.setattr(local_backfill, 'LOCALDATA', tmp_path)
    monkeypatch.setattr(sys, 'argv', ['local_backfill.py', 'bzzoiro', '2026-11-30', '2026-11-30'])
    local_backfill.main()
    (tmp_path / 'state_bzzoiro.json').unlink()
    module.fetch_day = lambda day: [dict(fixture, kickoff='2026-12-04T19:00:00Z', p1='0.7')]
    local_backfill.main()
    (tmp_path / 'state_bzzoiro.json').unlink()
    local_backfill.main()  # both retained on subsequent reads too
    with gzip.open(tmp_path / 'bzzoiro_2026-12.csv.gz', 'rt') as f:
        rows = list(csv.DictReader(f))
    assert {(r['kickoff'], r['p1']) for r in rows} == {
        ('2026-12-04T18:00:00Z', '0.6'), ('2026-12-04T19:00:00Z', '0.7')}


def test_bzzoiro_existing_cross_month_conflict_stays_quarantined(monkeypatch, tmp_path):
    import csv
    import gzip
    import duckdb
    from edgefactory.sources.bzzoiro import COLUMNS
    from edgefactory.consensus_contracts import collect_observations
    from edgefactory.warehouse import _src_view

    old = dict(date='2026-12-04', home='Alpha', away='Bravo',
               kickoff='2026-12-04T18:00:00Z', event_id='101', p1='0.60', px='0.25', p2='0.15')
    legacy = tmp_path / 'bzzoiro_2026-11.csv.gz'
    with gzip.open(legacy, 'wt', newline='') as f:
        writer = csv.DictWriter(f, fieldnames=COLUMNS)
        writer.writeheader(); writer.writerow(old)
    original = legacy.read_bytes()
    module = _install_source(monkeypatch, 'bzzoiro', lambda day: [dict(old, p1='0.70', px='0.20', p2='0.10')])
    module.COLUMNS = COLUMNS
    monkeypatch.setattr(local_backfill, 'LOCALDATA', tmp_path)
    monkeypatch.setattr(sys, 'argv', ['local_backfill.py', 'bzzoiro', '2026-12-01', '2026-12-01'])
    local_backfill.main()
    assert legacy.read_bytes() == original
    with duckdb.connect(':memory:') as con:
        _src_view(con, 'bzzoiro', str(tmp_path / 'bzzoiro_*.csv.gz'),
                  'date, home, away, kickoff, TRY_CAST(p1 AS DOUBLE) AS p1, '
                  'TRY_CAST(px AS DOUBLE) AS px, TRY_CAST(p2 AS DOUBLE) AS p2')
        _, _, ambiguous, _, _ = collect_observations(con, start='2026-12-04', as_of='2026-12-05')
    assert any(market == '1x2' and source == 'bzzoiro' for _, market, source in ambiguous)


def test_predictz_relay_rescue_writes_vote_and_clears_retry_state(monkeypatch, tmp_path):
    import csv
    import gzip
    import duckdb
    from edgefactory.sources import predictz, public_relay
    from edgefactory.warehouse import _src_view
    from edgefactory.consensus_contracts import collect_observations

    date = '2026-12-04'
    # First attempt records the real failed day rather than marking it complete.
    monkeypatch.setattr(predictz, 'cffi_get', lambda _url: '<html>PredictZ challenge</html>')
    monkeypatch.setattr(public_relay, 'fetches', lambda *args, **kwargs: iter([]))
    monkeypatch.setattr(local_backfill, 'LOCALDATA', tmp_path)
    monkeypatch.setattr(sys, 'argv', ['local_backfill.py', 'predictz', date, date])
    with pytest.raises(SystemExit):
        local_backfill.main()
    # A later relay response must flow through the actual backfill, CSV and
    # consensus reader, rather than merely passing a parser unit test.
    html = b'''<html>PredictZ<div class="pttr ptcnt"><div class="pttd ptgame"><a>Alpha v Bravo</a></div><div class="ptpredboxsml">Home 2-1</div></div></html>'''
    monkeypatch.setattr(public_relay, 'fetches', lambda *args, **kwargs: iter([('relay', html)]))
    local_backfill.main()
    state = json.loads((tmp_path / 'state_predictz.json').read_text())
    assert state['done'] == [date] and not state['failures']
    path = tmp_path / 'predictz_2026-12.csv.gz'
    with gzip.open(path, 'rt', newline='') as f:
        assert next(csv.DictReader(f))['pick'] == 'home'
    with duckdb.connect(':memory:') as con:
        _src_view(con, 'predictz', str(path), 'date, home, away, pick')
        _, observations, ambiguous, _, _ = collect_observations(con, start=date, as_of='2026-12-05')
    assert not ambiguous
    assert observations[((date, 'alpha', 'bravo'), '1x2')]['predictz']['side'] == 'home'


@pytest.mark.parametrize('relay_diagnostic', [
    'relay_1=http_404',
    'relay_1=http_502_upstream_410',
])
def test_predictz_relay_http_absence_is_retryable(monkeypatch, tmp_path, relay_diagnostic):
    from edgefactory.sources import predictz, public_relay
    date = '2026-12-04'
    monkeypatch.setattr(predictz, 'cffi_get', lambda _url: (_ for _ in ()).throw(RuntimeError('HTTP 403')))
    def relay(_url, *, diagnostics):
        diagnostics.append(relay_diagnostic)
        return iter([])
    monkeypatch.setattr(public_relay, 'fetches', relay)
    monkeypatch.setattr(local_backfill, 'LOCALDATA', tmp_path)
    monkeypatch.setattr(sys, 'argv', ['local_backfill.py', 'predictz', date, date])
    with pytest.raises(SystemExit) as exc:
        local_backfill.main()
    assert exc.value.code == 1
    state = json.loads((tmp_path / 'state_predictz.json').read_text())
    assert state['done'] == []
    assert relay_diagnostic in state['failures'][date]


def test_predictz_missing_direct_page_still_tries_relay_and_retries(monkeypatch, tmp_path):
    from edgefactory.sources import predictz, public_relay
    date = '2026-12-04'
    monkeypatch.setattr(predictz, 'cffi_get', lambda _url: None)
    seen = []
    def relay(url, *, diagnostics):
        seen.append(url)
        return iter([])
    monkeypatch.setattr(public_relay, 'fetches', relay)
    monkeypatch.setattr(local_backfill, 'LOCALDATA', tmp_path)
    monkeypatch.setattr(sys, 'argv', ['local_backfill.py', 'predictz', date, date])
    with pytest.raises(SystemExit):
        local_backfill.main()
    state = json.loads((tmp_path / 'state_predictz.json').read_text())
    assert len(seen) == 1
    assert state['done'] == [] and date in state['failures']


def test_predictz_browser_fallback_persists_and_votes(monkeypatch, tmp_path):
    import csv
    import gzip
    import json as json_module
    from datetime import date, timedelta
    import duckdb
    from edgefactory.sources import predictz, public_relay
    from edgefactory.warehouse import _src_view
    from edgefactory.consensus_contracts import collect_observations

    today = date.today()
    day = today.isoformat()
    monkeypatch.setenv('EDGE_FACTORY_PREDICTZ_BROWSER', 'on')
    monkeypatch.setenv(public_relay.URLS_ENV, 'https://operator-worker')
    monkeypatch.setenv(public_relay.TOKEN_ENV, 'token')
    monkeypatch.setattr(predictz, 'cffi_get', lambda _: (_ for _ in ()).throw(RuntimeError('HTTP 403')))
    monkeypatch.setattr(public_relay, 'fetches', lambda *a, **k: iter([]))
    html = '<html>PredictZ<div class="pttr ptcnt"><div class="pttd ptgame"><a>Alpha v Bravo</a></div><div class="ptpredboxsml">Home 2-1</div></div></html>'
    class Response:
        def __init__(self, req): self.source = json_module.loads(req.data)['url']
        def __enter__(self): return self
        def __exit__(self, *_): pass
        def read(self, _): return json_module.dumps({'operation':'predictz_browser',
            'transport':'cloudflare_browser_rendering', 'source_url':self.source,
            'final_url':self.source, 'status':200, 'body':html}).encode()
    monkeypatch.setattr(predictz.urllib.request, 'urlopen', lambda req, timeout: Response(req))
    monkeypatch.setattr(local_backfill, 'LOCALDATA', tmp_path)
    monkeypatch.setattr(sys, 'argv', ['local_backfill.py', 'predictz', day, day])
    local_backfill.main()
    state = json.loads((tmp_path / 'state_predictz.json').read_text())
    assert state['done'] == [day] and not state['failures']
    path = tmp_path / f'predictz_{today:%Y-%m}.csv.gz'
    with gzip.open(path, 'rt', newline='') as f:
        assert next(csv.DictReader(f))['pick'] == 'home'
    with duckdb.connect(':memory:') as con:
        _src_view(con, 'predictz', str(path), 'date, home, away, pick')
        _, observations, ambiguous, _, _ = collect_observations(con, start=day, as_of=(today+timedelta(days=1)).isoformat())
    assert not ambiguous
    assert observations[((day, 'alpha', 'bravo'), '1x2')]['predictz']['side'] == 'home'
