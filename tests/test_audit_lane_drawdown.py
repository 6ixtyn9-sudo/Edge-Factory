"""Contract for the read-only lane drawdown audit.

The audit is arithmetic over recorded finance, so the tests pin the arithmetic
and the read-only property: no state file is written, no card is rebuilt.
"""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "audit_lane_drawdown.py"
SPEC = importlib.util.spec_from_file_location("audit_lane_drawdown", SCRIPT)
audit = importlib.util.module_from_spec(SPEC)
assert SPEC is not None and SPEC.loader is not None
SPEC.loader.exec_module(audit)


def _state(bank: float, history: list[dict]) -> dict:
    return {"base_pct": 100.0, "bank": bank, "history": history}


def _day(date: str, staked: float, returned: float, bank: float, accas: list[dict]) -> dict:
    return {
        "date": date,
        "staked_pct": staked,
        "returned_pct": returned,
        "bank_pct": bank,
        "accas": accas,
    }


def test_unit_roi_is_flat_stake_and_pays_the_winning_price():
    bets = [{"odds": 3.0, "won": True}, {"odds": 2.0, "won": False}]
    row = audit.unit_roi(bets)
    assert row["n"] == 2
    assert row["wins"] == 1
    # +2.0 on the winner, -1.0 on the loser
    assert row["mean"] == 0.5


def test_hit_table_compares_realized_hit_to_vig_free_implied():
    bets = [
        {"odds": 2.0, "win": True},
        {"odds": 2.0, "win": False},
    ]
    row = audit.hit_table(bets)
    assert row["hit"] == 0.5
    assert row["implied"] == 0.5
    assert row["delta"] == 0.0


def test_bank_path_reports_the_peak_and_the_mark_after_it():
    history = [
        _day("2026-01-01", 0.0, 0.0, 100.0, []),
        _day("2026-01-02", 0.0, 0.0, 300.0, []),
        _day("2026-01-03", 0.0, 0.0, 150.0, []),
    ]
    path = audit.bank_path(history)
    assert path["peak"] == 300.0
    assert path["peak_date"] == "2026-01-02"
    assert path["now"] == 150.0
    assert path["drawdown_from_peak"] == -0.5
    assert path["bet_days"] == 3


def test_slot_table_attributes_by_rank_position_not_by_price():
    history = [
        _day("2026-01-01", 25.0, 0.0, 75.0, [
            {"odds": 2.0, "won": False},
            {"odds": 2.0, "won": False},
            {"odds": 5.0, "won": False},
        ]),
        # only the first slot exists on this day
        _day("2026-01-02", 12.5, 25.0, 87.5, [{"odds": 2.0, "won": True}]),
    ]
    rows = {row["slot"]: row for row in audit.slot_table(history)}
    assert rows[1]["n"] == 2
    assert rows[1]["wins"] == 1
    assert rows[3]["n"] == 1
    assert rows[3]["mean"] == -1.0


def test_staking_sim_replays_the_same_tickets_under_a_cap():
    accas = [{"odds": 2.0, "won": False}, {"odds": 2.0, "won": False}]
    history = [_day("2026-01-01", 25.0, 0.0, 75.0, accas)]
    uncapped = audit.staking_sim(history)
    capped = audit.staking_sim(history, cap_frac=0.125)
    assert uncapped["final"] == 75.0
    assert capped["final"] == 87.5
    assert capped["max_drawdown"] == 0.125


def test_top_slots_only_is_a_subset_simulation():
    accas = [
        {"odds": 2.0, "won": False},
        {"odds": 2.0, "won": True},
    ]
    history = [_day("2026-01-01", 25.0, 0.0, 75.0, accas)]
    top2 = audit.staking_sim(history, top=2)
    top1 = audit.staking_sim(history, top=1)
    assert top2["final"] == 100.0  # 12.5 on the loser, 12.5 at 2.0 on the winner
    assert top1["final"] == 75.0


def test_monte_carlo_is_seeded_and_orders_the_drawdown_quantiles():
    low = audit.monte_carlo(0.45, 0.25, trials=400, bet_days=40, seed=11)
    again = audit.monte_carlo(0.45, 0.25, trials=400, bet_days=40, seed=11)
    assert low == again
    assert low["median_max_drawdown"] <= low["p90_max_drawdown"]
    assert 0.0 <= low["p_dd_third"] <= 1.0
    # a negative-edge deployment must lose more often than a positive-edge one
    good = audit.monte_carlo(0.55, 0.25, trials=400, bet_days=40, seed=11)
    assert low["median_final"] < good["median_final"]


def test_settled_legs_join_the_stated_probability_and_keep_both_flags(tmp_path):
    ledger = tmp_path / "slice.jsonl"
    ledger.write_text(
        json.dumps({
            "date": "2026-01-01",
            "match": "Amed SK vs Eyüpspor",
            "prob_stated": 0.63,
            "odds": 1.27,
            "src": "slip",
        }) + "\n" + json.dumps({
            "date": "2026-01-01",
            "match": "Ignored vs Row",
            "prob_stated": 0.9,
            "src": "replay",
        }) + "\n",
        encoding="utf-8",
    )
    probs = audit.load_stated_probs(ledger)
    history = [_day("2026-01-01", 12.5, 0.0, 87.5, [{
        "odds": 1.27,
        "won": False,
        "legs": [{
            "match": "AMED SK vs Eyupspor",
            "pick": "home",
            "odds": 1.27,
            "result": "loss",
        }],
    }])]
    legs = audit.settled_legs(history, probs)
    assert len(legs) == 1
    assert legs[0]["prob"] == 0.63
    assert legs[0]["win"] is False and legs[0]["won"] is False
    assert legs[0]["pick"] == "HOME"


def test_loading_a_lane_state_never_writes_it(tmp_path):
    path = tmp_path / "auto_tickets_state.json"
    payload = _state(246.9, [_day("2026-11-29", 46.1, 50.2, 246.9, [])])
    path.write_text(json.dumps(payload), encoding="utf-8")
    before = path.read_bytes()
    state = audit.load_state(path)
    assert state["bank"] == 246.9
    assert path.read_bytes() == before


def test_clv_health_flags_repeated_identical_quotes(tmp_path):
    import gzip

    path = tmp_path / "clv.csv.gz"
    header = "pick_id,snapshot_label,captured_at_utc,observed_odds,odds_provider\n"
    body = (
        "p1,pick_time,2026-11-01T08:00:00Z,1.80,scoutingstats_odds\n"
        "p1,evening,2026-11-01T18:00:00Z,1.80,scoutingstats_odds\n"
        "p2,pick_time,2026-11-01T08:00:00Z,2.00,pinnapi_odds\n"
        "p2,evening,2026-11-01T18:00:00Z,1.90,pinnapi_odds\n"
    )
    with gzip.open(path, "wt", encoding="utf-8") as fh:
        fh.write(header + body)
    health = audit.clv_health(path)
    assert health["pairs"] == 2
    assert health["identical"] == 1
    assert health["differing"] == 1
    assert health["identical_share"] == 0.5
    assert health["same_provider_share"] == 1.0


def test_week_table_groups_by_iso_week_and_reports_leg_mix():
    history = [
        _day("2026-11-02", 12.5, 0.0, 87.5, [{
            "odds": 2.0, "won": False,
            "legs": [{"odds": 1.40, "result": "loss"}, {"odds": 1.40, "result": "win"}],
        }]),
        _day("2026-11-09", 25.0, 0.0, 75.0, [{
            "odds": 3.0, "won": False,
            "legs": [{"odds": 2.60, "result": "loss"}, {"odds": 1.30, "result": "win"}],
        }]),
    ]
    rows = audit.week_table(history)
    assert [r["week"] for r in rows] == ["2026-W45", "2026-W46"]
    assert rows[0]["legs_over_2"] == 0.0
    assert rows[1]["legs_over_2"] == 0.5
    assert rows[1]["odds"] == 3.0
    assert rows[1]["bank"] == 75.0


def test_money_roi_and_equal_weight_roi_answer_different_questions():
    # The money is up because the winning day carried the big stake; the
    # per-acca selection is down (2 short-priced wins, 4 losses).
    history = [
        _day("2026-11-19", 300.0, 450.0, 250.0, [{"odds": 1.50, "won": True},
                                                 {"odds": 1.50, "won": True}]),
        _day("2026-11-20", 10.0, 0.0, 240.0, [{"odds": 3.00, "won": False},
                                              {"odds": 3.00, "won": False}]),
        _day("2026-11-21", 10.0, 0.0, 230.0, [{"odds": 3.00, "won": False},
                                              {"odds": 3.00, "won": False}]),
    ]
    row = audit.money_vs_equal_weight(history, "2026-11-01", "2026-11-30")
    assert row["accas"] == 6
    assert row["staked_pct"] == 320.0
    assert abs(row["money_roi"] - (450.0 / 320.0 - 1)) < 1e-9
    assert row["money_roi"] > 0
    assert row["equal_weight_roi"] == -0.5
