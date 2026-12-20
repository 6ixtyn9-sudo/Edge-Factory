"""Output parity and deterministic work bounds for build-time price joins."""
from collections import Counter

import scripts.picks_today as pt

DAY = "2026-12-18"


def pick(home="Alpha United", away="Beta City", **kw):
    return dict(date=DAY, home=home, away=away, market="1x2", pick="home",
                kickoff=f"{DAY}T18:00:00Z", **kw)


def row(home="Alpha United", away="Beta City", **kw):
    return {"date": DAY, "home": home, "away": away, "market": "1x2",
            "selection": "home", "kickoff": f"{DAY}T18:00:00Z", "odds": 1.8, **kw}


def legacy_bundle(bundle):
    return {k: v for k, v in bundle.items()
            if k not in ("fixture_market_candidates", "fuzzy_candidates")}


def test_board_and_match_indexes_preserve_legacy_outputs():
    rows = [row(selection=side, bookmaker=book, odds=odds)
            for side, odds in (("home", 1.8), ("draw", 3.5), ("away", 4.5))
            for book in ("A", "B")]
    rows += [row(home="Alpha United Women", away="Beta City Women"),
             row(home="Beta City", away="Alpha United"),
             row(home="Other Club", away="Different Club")]
    bundle = pt._odds_bundle_from_rows(rows, provider="oddspapi")
    old = legacy_bundle(bundle)
    for p in [pick(), pick("Alpha Utd", "Beta City"),
              pick("Alpha United Women", "Beta City Women"),
              pick("Beta City", "Alpha United"), pick("Missing", "Absent")]:
        assert pt._collect_price_board(p, bundle) == pt._collect_price_board(p, old)
        assert pt.find_side_keyed_odds_row(p, bundle) == pt.find_side_keyed_odds_row(p, old)


def test_diagnostics_match_brute_force_on_mixed_join_states():
    picks = [pick(), pick("Alpha United Women", "Beta City Women"),
             {**pick("Gamma", "Delta"), "pick": "away"}]
    rows = [row(), row(odds=2.1, bookmaker="Another"),
            row(home="Alpha Utd"), row(home="Alpha United Women", away="Beta City Women"),
            row(home="Beta City", away="Alpha United"),
            row(selection="away"), row(home="Gamma", away="Delta", selection="away"),
            row(home="Missing", away="Absent"), row(kickoff=None),
            row(kickoff=f"{DAY}T23:00:00Z")]
    expected_misses = Counter()
    matched = 0
    for raw in rows:
        normalized, _ = pt.canonicalize_row(raw)
        bundle = legacy_bundle(pt._odds_bundle_from_rows([normalized], provider="oddspapi"))
        if any(pt.find_side_keyed_odds_row(p, bundle)[0] is not None for p in picks):
            matched += 1
        else:
            fixture_exists = any(
                (pt.odds_team_key(p['home']), pt.odds_team_key(p['away'])) ==
                (pt.odds_team_key(normalized['home']), pt.odds_team_key(normalized['away']))
                or (pt.odds_match_team_key(p['home']), pt.odds_match_team_key(p['away'])) ==
                (pt.odds_match_team_key(normalized['home']), pt.odds_match_team_key(normalized['away']))
                for p in picks)
            expected_misses['no_pick_for_fixture' if fixture_exists else 'fixture_key_miss'] += 1
    report = pt.donor_join_diagnostics(picks, [{"provider": "oddspapi", "input_rows": rows}])['oddspapi']
    assert report['matched_rows'] == matched
    assert report['miss_counts'] == dict(expected_misses)
    assert report['raw_rows'] == len(rows)


def test_repeated_quotes_and_rule_copies_do_not_repeat_matcher(monkeypatch):
    calls = 0
    original = pt.find_side_keyed_odds_row

    def counted(*args):
        nonlocal calls
        calls += 1
        return original(*args)

    monkeypatch.setattr(pt, 'find_side_keyed_odds_row', counted)
    picks = [{**pick(), 'rule_id': str(i)} for i in range(569)]
    rows = [row(home="Missing Club", away="Absent Club", bookmaker=str(i)) for i in range(100)]
    report = pt.donor_join_diagnostics(picks, [{"provider": "oddspapi", "input_rows": rows}])
    assert report['oddspapi']['miss_counts'] == {'fixture_key_miss': 100}
    assert calls == 1


def test_no_cross_invocation_cache_or_wrong_side_reuse():
    bundle = {"provider": "oddspapi", "input_rows": [row()]}
    assert pt.donor_join_diagnostics([pick()], [bundle])['oddspapi']['matched_rows'] == 1
    changed = {**pick(), 'pick': 'away'}
    report = pt.donor_join_diagnostics([changed], [bundle])['oddspapi']
    assert report['matched_rows'] == 0
    assert report['miss_counts'] == {'no_pick_for_fixture': 1}
