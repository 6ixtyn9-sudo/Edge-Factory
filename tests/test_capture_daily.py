from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "capture_daily.py"
SPEC = importlib.util.spec_from_file_location("capture_daily", SCRIPT)
capture_daily = importlib.util.module_from_spec(SPEC)
assert SPEC is not None and SPEC.loader is not None
SPEC.loader.exec_module(capture_daily)


def test_forebet_resilience_group_expands_to_expected_sources():
    selected = capture_daily.resolve_selected_sources(None, ["forebet-resilience"])

    assert selected == set(capture_daily.FOREBET_RESILIENCE_SOURCES)
    assert "forebet" not in selected
    assert {
        "prosoccer",
        "soccervista",
        "soccerpredictions",
        "predictz",
        "windrawwin",
        "scoutingstats",
        "vitibet",
        "zulubet",
        "statarea",
        "bettingclosed",
        "freesupertips",
        "betclan",
        "afootballreport",
        "bzzoiro",
        "bzzoiro_odds",
        "feedinco",
    } == selected


def test_group_and_explicit_sources_are_additive():
    selected = capture_daily.resolve_selected_sources(
        "forebet",
        ["forebet-resilience"],
    )

    assert selected == set(capture_daily.FOREBET_RESILIENCE_SOURCES) | {"forebet"}


def test_unknown_source_and_group_fail_clearly():
    with pytest.raises(ValueError, match="unknown capture source group.*mystery"):
        capture_daily.resolve_selected_sources(None, ["mystery"])

    with pytest.raises(ValueError, match="unknown capture source.*mystery"):
        capture_daily.resolve_selected_sources("mystery", None)


def test_forward_recapture_does_not_refetch_completed_result_donor_day(monkeypatch):
    from types import SimpleNamespace
    calls, resets = [], []
    monkeypatch.setattr(capture_daily.sys, 'argv', [
        'capture_daily.py', '--sources', 'prosoccer', '--skip-build', '--forward-only'])
    def run(cmd, **kwargs):
        calls.append(cmd)
        return SimpleNamespace(returncode=0)
    monkeypatch.setattr(capture_daily.subprocess, 'run', run)
    monkeypatch.setattr(capture_daily, 'reset_recent_state',
                        lambda source, days: resets.append((source, days)))
    capture_daily.main()
    assert len(calls) == 1
    assert calls[0][2:5] == ['prosoccer', capture_daily.TODAY, capture_daily.TOMORROW]
    assert capture_daily.YESTERDAY not in resets[0][1]


def test_predictz_scheduled_capture_only_requests_today_and_preserves_past_state(monkeypatch, tmp_path):
    import json
    from types import SimpleNamespace

    state_dir = tmp_path / 'localdata'
    state_dir.mkdir()
    state_path = state_dir / 'state_predictz.json'
    state_path.write_text(json.dumps({
        'done': [capture_daily.YESTERDAY, capture_daily.TODAY],
        'failures': {capture_daily.D30: 'historical gap', capture_daily.TODAY: 'retry me'},
    }))
    monkeypatch.setattr(capture_daily, 'ROOT', tmp_path)
    monkeypatch.setattr(capture_daily.sys, 'argv', [
        'capture_daily.py', '--sources', 'predictz', '--skip-build'])
    calls = []
    def run(cmd, **_kwargs):
        calls.append(cmd)
        return SimpleNamespace(returncode=0)
    monkeypatch.setattr(capture_daily.subprocess, 'run', run)

    capture_daily.main()

    assert len(calls) == 1
    assert calls[0][2:5] == ['predictz', capture_daily.TODAY, capture_daily.TODAY]
    state = json.loads(state_path.read_text())
    assert state['done'] == [capture_daily.YESTERDAY]
    assert state['failures'] == {capture_daily.D30: 'historical gap'}


def test_feed_inco_daily_job_resumes_authorized_gap_and_keeps_completed_days_closed(monkeypatch):
    from types import SimpleNamespace

    calls, resets = [], []
    # JOBS is built at import time. Pin the reviewed 2026 window explicitly so
    # a runner in a later calendar year does not turn this into a today-only test.
    expected_start, expected_end = capture_daily.feedinco_capture_window("2026-12-10")
    monkeypatch.setattr(capture_daily, "JOBS", [("feedinco", expected_start, expected_end)])
    monkeypatch.setattr(capture_daily.sys, "argv", [
        "capture_daily.py", "--sources", "feedinco", "--skip-build"])
    monkeypatch.setattr(capture_daily, "reset_recent_state",
                        lambda source, days: resets.append((source, days)))
    monkeypatch.setattr(capture_daily.subprocess, "run",
                        lambda cmd, **kwargs: calls.append(cmd) or SimpleNamespace(returncode=0))

    capture_daily.main()

    assert len(calls) == 1
    assert calls[0][2:5] == ["feedinco", expected_start, expected_end]
    assert expected_start == capture_daily.FEEDINCO_APPROVED_BACKFILL_START
    assert expected_end == "2026-12-10"
    assert resets == []


def test_feedinco_capture_window_is_capped_to_robots_reviewed_backfill_year():
    assert capture_daily.feedinco_capture_window("2026-12-10") == (
        "2026-06-13", "2026-12-10")
    assert capture_daily.feedinco_capture_window("2027-01-01") == (
        "2027-01-01", "2027-01-01")


def test_soccerpredictions_daily_job_keeps_completed_archive_days_closed(monkeypatch):
    from types import SimpleNamespace

    calls, resets = [], []
    monkeypatch.setattr(capture_daily.sys, "argv", [
        "capture_daily.py", "--sources", "soccerpredictions", "--skip-build"])
    monkeypatch.setattr(capture_daily, "reset_recent_state",
                        lambda source, days: resets.append((source, days)))
    monkeypatch.setattr(capture_daily.subprocess, "run",
                        lambda cmd, **kwargs: calls.append(cmd) or SimpleNamespace(returncode=0))

    capture_daily.main()

    assert len(calls) == 1
    assert calls[0][2:5] == ["soccerpredictions", capture_daily.TODAY, capture_daily.TODAY]
    assert resets == []


def test_predictz_forward_flag_still_captures_today_only(monkeypatch):
    from types import SimpleNamespace
    calls = []
    monkeypatch.setattr(capture_daily.sys, 'argv', [
        'capture_daily.py', '--sources', 'predictz', '--skip-build', '--forward-only'])
    monkeypatch.setattr(capture_daily.subprocess, 'run',
                        lambda cmd, **kwargs: calls.append(cmd) or SimpleNamespace(returncode=0))
    monkeypatch.setattr(capture_daily, 'reset_recent_state', lambda *_: None)
    capture_daily.main()
    assert calls[0][2:5] == ['predictz', capture_daily.TODAY, capture_daily.TODAY]
