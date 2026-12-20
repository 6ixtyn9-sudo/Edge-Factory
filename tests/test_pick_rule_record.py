"""Display-only reuse of the existing rolling rule audit, not a new ROI path."""
from copy import deepcopy
import json

import pytest

from edgefactory.notifier import (
    format_pick_rule_record, format_telegram_official, format_whatsapp_summary,
    with_rule_audit,
)

KEY = 'pfc_example'
DAY = '2026-12-18'


def seed(tmp_path, end=DAY):
    stats = dict(start='2026-12-01', end=end, settled_picks=40, priced_picks=30,
                 roi=-.125, hit_rate=.6, archive_days_available=15, archive_days_expected=18)
    record = dict(registry_status='candidate', since_activation=stats, last_30_days=stats,
                  historical_validation=dict(metrics=dict(n=100, n_priced=80, roi=.15, hit=.7),
                    mining_window=dict(start='2026-06-13', split='2026-11-20', as_of_exclusive=DAY),
                    price_basis='retrospective_same_side_donor'))
    path = tmp_path / 'picks_audit_rolling.json'
    path.write_text(json.dumps(dict(rule_performance_windows=dict(end=end, rules={KEY: record}))))
    return path


def pick():
    return dict(contract_id=KEY, rule=KEY, edge_rule=KEY, display_rule='single[feedinco]',
                match='Alpha vs Beta', pick='home', market='1x2', bucket='CAUTION', odds=1.8,
                avg_p=70, date=DAY, kickoff='18:00')


def test_exact_join_preserves_picks_and_separates_historical_operational(tmp_path):
    path = seed(tmp_path)
    original = [pick()]
    saved = deepcopy(original)
    enriched = with_rule_audit(original, path, DAY)
    text = '\n'.join(format_pick_rule_record(enriched[0]))
    assert 'Historical validation (NOT live): ROI +15.0%' in text
    assert 'settled/priced 100/80' in text
    assert 'window [2026-11-20, 2026-12-18)' in text
    assert 'retrospective_same_side_donor' in text
    assert 'Since activation' in text and 'Last 30d' in text
    assert 'ROI -12.5%' in text and 'archives 15/18' in text
    assert 'NOT ticket returns' in text
    assert original == saved
    assert '_rule_audit' not in original[0]
    assert path.read_text()  # loader is read-only


def test_no_fuzzy_display_label_or_bucket_substitution(tmp_path):
    path = seed(tmp_path)
    other = {**pick(), 'contract_id': 'pfc_other', 'display_rule': KEY}
    text = '\n'.join(format_pick_rule_record(with_rule_audit([other], path, DAY)[0]))
    assert text == 'Rule pfc_other: performance unavailable'


@pytest.mark.parametrize('contents', ['{}', '[]', 'null', 'not json',
    '{"rule_performance_windows":{"end":"2026-12-18","rules":[]}}'])
def test_malformed_audit_is_unavailable(tmp_path, contents):
    path = tmp_path / 'audit.json'
    path.write_text(contents)
    assert 'unavailable' in format_pick_rule_record(with_rule_audit([pick()], path, DAY)[0])[0]


def test_stale_label_and_future_rejection(tmp_path):
    path = seed(tmp_path, '2026-12-17')
    text = '\n'.join(format_pick_rule_record(with_rule_audit([pick()], path, DAY)[0]))
    assert 'audit through 2026-12-17 [STALE]' in text
    path = seed(tmp_path, '2026-12-19')
    assert format_pick_rule_record(with_rule_audit([pick()], path, DAY)[0]) == [
        f'Rule {KEY}: performance unavailable']


def test_telegram_and_whatsapp_render_existing_record(tmp_path):
    enriched = with_rule_audit([pick()], seed(tmp_path), DAY)
    for text in (format_telegram_official(DAY, enriched), format_whatsapp_summary(DAY, enriched)):
        assert 'Historical validation (NOT live)' in text
        assert KEY in text
        assert 'ROI -12.5%' in text


def test_missing_values_are_not_invented(tmp_path):
    path = seed(tmp_path)
    data = json.loads(path.read_text())
    record = data['rule_performance_windows']['rules'][KEY]
    record['historical_validation'] = None
    record['since_activation'] = None
    record['last_30_days']['roi'] = None
    path.write_text(json.dumps(data))
    text = '\n'.join(format_pick_rule_record(with_rule_audit([pick()], path, DAY)[0]))
    assert 'Historical validation (NOT live): ROI unavailable' in text
    assert 'Since activation: unavailable' in text
    assert 'ROI unavailable' in text


def test_daily_text_report_reads_existing_audit_without_rewriting_picks(tmp_path, monkeypatch):
    from scripts import daily
    seed(tmp_path)
    monkeypatch.setattr(daily, 'REPORT_DIR', tmp_path)
    source = [pick()]
    before = deepcopy(source)
    output = tmp_path / 'picks.txt'
    assert daily.generate_daily_report(DAY, output_path=output, source_picks=source) == output
    assert 'Historical validation (NOT live): ROI +15.0%' in output.read_text()
    assert source == before
