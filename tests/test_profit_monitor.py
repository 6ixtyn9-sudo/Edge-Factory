"""Recurring harness diagnostics do not alter production policy."""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import replay_harness as rh


def test_split_day_below_even_money_loses():
    days = rh.ReplayDays()
    days['2026-01-01'] = dict(accas=[(1.88, True), (1.81, False)],
                            growth=0.985, stake_pct=[12.5, 12.5])
    result = rh.ticket_diagnostics(days)
    assert result['ticket_hit_rate'] == .5
    assert result['split_days'] == result['losing_split_days'] == 1
    assert result['small_sample']


def test_pending_is_not_a_loss_or_complete_return():
    days = rh.ReplayDays()
    days.pending['2026-01-01'] = []
    result = rh.ticket_diagnostics(days)
    assert result['pending_days'] == 1
    assert result['tickets'] == 0
    assert result['ticket_hit_rate'] is None


def test_empty_report_strict_json_and_no_policy_mutation(tmp_path):
    before = rh.at.STAKE_FRAC
    path = tmp_path / 'report.json'
    rh.write_profit_monitor({}, path)
    raw = path.read_text()
    assert 'NaN' not in raw and 'Infinity' not in raw
    result = json.loads(raw)
    assert result['candidate_days'] == 0
    assert result['policy'] == 'read_only_no_automatic_promotion'
    assert set(result['variants']) == set(rh.MONITOR_PROBES)
    assert all(v['all']['small_sample'] for v in result['variants'].values())
    assert rh.at.STAKE_FRAC == before
