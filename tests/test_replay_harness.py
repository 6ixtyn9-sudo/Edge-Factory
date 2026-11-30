"""Tests for scripts/replay_harness.py — the counterfactual instrument.

The 2026-09-04 audit found the harness had shipped with: a re-implemented
copy of the live recipe (drifted twice), an UNPAIRED bootstrap that printed
a +-22,000% interval for two identical variants, a band table labelled
"floor applied" that applied no floor, and an A/B mode whose knob could not
reach the card. None of it was covered by a test. These are those tests.
"""
import math
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "src"))

import auto_tickets as at            # noqa: E402
import replay_harness as rh          # noqa: E402


def _leg(tag, prob, odds, result="win"):
    return {"match": f"T{tag} vs O{tag}", "pick": "HOME", "prob": prob,
            "odds": odds, "result": result, "row": {}}


def _universe(n_days=8):
    """Deterministic universe: 14 legs/day (saturated), alternating outcomes.
    Odds start at 1.31, above the 1.30 main-lane minimum, so every leg is eligible."""
    u = {}
    for d in range(n_days):
        day = f"2026-08-{d+1:02d}"
        legs = []
        for i in range(14):
            legs.append(_leg(f"{d}_{i}", 0.75 - i * 0.02, 1.31 + i * 0.05,
                             "win" if (d + i) % 3 else "loss"))
        u[day] = at.rank_legs(legs)
    return u


# ---------------- parity: the harness must drive the LIVE selector ----------

def test_harness_uses_the_live_selector_no_reimplementation():
    u = _universe()
    for day, pool in u.items():
        harness = rh.card_for_day(pool, {})
        live = at.select_accas(pool)
        assert harness == live, f"{day}: harness card diverged from the engine"


def test_source_has_no_private_copy_of_the_recipe():
    src = (ROOT / "scripts" / "replay_harness.py").read_text()
    assert "inspect.getsource" not in src, "no source-mangling: pass parameters instead"
    assert "def plan_for_day" not in src, "no second implementation of the recipe"
    assert "if odds < 1.2" not in src, "no inlined floor — use at.MIN_LEG_ODDS"


# ---------------- spec parsing ----------------------------------------------

def test_parse_spec_forms():
    assert rh.parse_spec("live") == {}
    assert rh.parse_spec("1.25") == {"floor": 1.25}          # back-compat --ab 1.10 1.20
    assert rh.parse_spec("gate_mode=acca,volume_min=0.7") == {
        "gate_mode": "acca", "volume_min": 0.7}
    assert rh.parse_spec("fallback=0")["fallback"] is False
    assert rh.parse_spec("max_accas=4,min_accas=2")["min_accas"] == 2
    assert rh.parse_spec("stake_mode=per_acca,stake_per_acca=0.1") == {
        "stake_mode": "per_acca", "stake_per_acca": 0.1}
    assert rh.parse_spec("weights=3,2,1") == {"weights": "3,2,1"}
    with pytest.raises(SystemExit):
        rh.parse_spec("nonsense_key=3")


# ---------------- policy inputs: the ladder's caps --------------------------
# `rank=probcap` used to be accepted, silently degrade to plain prob order and
# return cards byte-identical to baseline: an A/B that measured nothing while
# looking like it measured the ladder. Caps are now real input, and a variant
# that cannot differ from baseline is refused instead of reported.

def _bucketed_pool():
    """Six legs, two of them in the bucket a demotion would cap."""
    spec = [("CAUTION", 0.790), ("SKIPPED_VETO", 0.780), ("CAUTION", 0.775),
            ("SKIPPED_VETO", 0.770), ("CAUTION", 0.760), ("SKIPPED_VETO", 0.755)]
    return [{"match": f"T{i} vs O{i}", "pick": "HOME", "prob": prob, "odds": 1.30,
             "result": "win" if i % 2 else "loss",
             "row": {"bucket": bucket, "home": f"T{i}", "away": f"O{i}"}}
            for i, (bucket, prob) in enumerate(spec)]


def test_caps_spec_reaches_the_live_selector():
    pool = _bucketed_pool()
    spec = rh.parse_spec("rank=probcap,caps=CAUTION:0.70")
    assert spec == {"rank": "probcap", "rank_caps": {"CAUTION": 0.70}}
    # The harness must land on the engine's own path, not its copy of it.
    assert rh.card_for_day(pool, spec) == at.select_accas(
        pool, rank="probcap", rank_caps={"CAUTION": 0.70})


def test_caps_variant_actually_changes_the_card():
    pool = _bucketed_pool()
    live = rh.card_for_day(pool, {})
    demoted = rh.card_for_day(pool, rh.parse_spec("caps=CAUTION:0.70"))
    assert live != demoted, "a cap that cannot reorder is not a test"
    order = lambda legs: [l["match"] for l in legs]
    assert order(pool) != order(at.rank_legs(
        pool, rank_caps={"CAUTION": 0.70}))       # capped 0.790 drops below 0.780


@pytest.mark.parametrize("text", [
    "rank=probcap",                                # no caps -> identity order
    "rank=ev,caps=CAUTION:0.70",                   # rank never consults caps
    "caps=NOPE:0.70",                              # not a deployed bucket
    "caps=CAUTION:1.7", "caps=CAUTION:0",          # outside (0, 1]
    "caps=CAUTION", "caps=",                       # no BUCKET:cap pair
])
def test_no_op_and_malformed_caps_are_refused(text):
    with pytest.raises(SystemExit):
        rh.parse_spec(text)


def test_engine_alone_refuses_probcap_without_caps():
    """Every caller is protected, not just the harness CLI."""
    with pytest.raises(ValueError, match="identity order"):
        at.rank_legs(_bucketed_pool(), rank="probcap")
    # The live path is untouched: caps with the plain rank still work, and no
    # caps at all still means the identity order.
    assert at.rank_legs(_bucketed_pool()) == at.rank_legs(
        _bucketed_pool(), rank_caps=None)


# ---------------- the no-op guard -------------------------------------------

def test_card_diff_days_flags_the_dead_volume_gate():
    u = _universe()
    a = {"gate_mode": "pool", "volume_min": 0.55}
    b = {"gate_mode": "pool", "volume_min": 0.75}
    assert rh.card_diff_days(u, a, b) == 0, \
        "pool gate is a proven no-op: any diff means the audit needs redoing"
    # the per-acca gate does reach the card. The acca gate fires only on saturated
    # days, and with SATURATED_ACCAS retired (2026-11-30) a saturated day still
    # pairs only MAX_ACCAS=2 barbell over pool[:4] -- so a gate-reach probe needs a
    # sub-threshold leg inside that window (rank 3, paired with rank 0) while a
    # clean pair survives: acca (0,3) dies, acca (1,2) rides -> reshaped card.
    # (The retired 5-acca era needed ranks 6..9 to die instead; see Git history.)
    def gate_universe(n_days=3):
        probs = [0.78, 0.77, 0.76, 0.60,                # ranked 0-3: rank 3 is dead
                 0.59, 0.58, 0.575, 0.57,                # the rest of the pool is dead
                 0.56, 0.55, 0.545, 0.54,
                 0.53, 0.52]                            # >= VOLUME_POOL(12) -> saturated
        out = {}
        for d in range(n_days):
            legs = [_leg(f"g{d}_{i}", probs[i], 1.40 + i * 0.03, "win") for i in range(14)]
            out[f"2026-09-{d+1:02d}"] = at.rank_legs(legs)
        return out
    gu = gate_universe()
    assert rh.card_diff_days(gu, {}, {"gate_mode": "acca", "volume_min": 0.70}) > 0


# ---------------- paired bootstrap ------------------------------------------

def test_paired_bootstrap_of_identical_variants_is_exactly_zero():
    """The 2026-09-04 bug: an unpaired bootstrap gave median +8%, p10 -22575%,
    p90 +22364% and P=51% for two IDENTICAL arms. Paired, it must be 0."""
    u = _universe()
    r = rh.paired_bootstrap(u, {}, {}, n=200)
    assert r["median"] == pytest.approx(0.0, abs=1e-12)
    assert r["p10"] == pytest.approx(0.0, abs=1e-12)
    assert r["p90"] == pytest.approx(0.0, abs=1e-12)
    assert r["p_b_higher"] == 0.0


def test_paired_bootstrap_detects_a_real_difference():
    u = _universe()
    worse = {"stake_frac": 0.95}          # wildly over-Kelly on this universe
    r = rh.paired_bootstrap(u, {}, worse, n=300)
    # 2026-11-30: the retired SATURATED_ACCAS=5 card was the high-delta-variance
    # case (a 5-way split of the 25% cap moved the daily bank on every resample),
    # which left the pinned direction ambiguous. On the shipped 2-acca card the
    # over-Kelly arm loses on every resample, so the pin is the sign.
    assert r["p_b_higher"] == 0.0 and r["median"] < 0


# ---------------- metrics ----------------------------------------------------

def test_day_growth_comes_from_the_engine_plan_stakes():
    pool = [_leg("a", 0.74, 2.0, "win"), _leg("b", 0.73, 1.5, "win"),
            _leg("c", 0.72, 1.5, "loss"), _leg("d", 0.71, 1.5, "win")]
    # pins per_day: this test is about day_growth arithmetic, not stake mode
    plan = at.plan_day(pool, 100.0, stake_frac=0.5, stake_mode="per_day")
    # one acca @3.0 wins, one loses; plan_day stakes 25% on each
    assert [a["stake_pct"] for a in plan] == [25.0, 25.0]
    assert rh.day_growth(plan) == pytest.approx(1 + 0.5 * (3.0 / 2 - 1))


def test_replay_routes_sizing_through_plan_day(monkeypatch):
    u = _universe(1)
    real = at.plan_day
    calls = []

    def recording_plan(pool, bank_pct, **kwargs):
        calls.append((bank_pct, kwargs))
        return real(pool, bank_pct, **kwargs)

    monkeypatch.setattr(at, "MAX_ACCAS", 3)   # this test pins the per_acca
    # replay() resolves the engine as rh.at.plan_day — the live selector seam. Patch
    # THERE, not as a bare `rh.plan_day` (harness-only indirection that would silently
    # un-route the replay from `at.plan_day`, the regression this test guards against).
    monkeypatch.setattr(at, "plan_day", recording_plan)   # cap arithmetic
    days = rh.replay(u, {"stake_mode": "per_acca", "stake_per_acca": 0.07})
    assert calls == [(100.0, {"stake_mode": "per_acca", "stake_per_acca": 0.07})]
    assert days["2026-08-01"]["stake_pct"] == [7.0] * 3
    # the 14-leg day is saturated volume, but SATURATED_ACCAS is retired (2026-11-30:
    # ranks 4-5 were 1/12 live and the A/B was a 0/57 no-op), so the patched
    # MAX_ACCAS=3 applies. 0.07*3=21% requested sits under the 25% total cap =>
    # 7.0% per acca, priced by the same cap arithmetic as before.


def test_summarise_final_bank_is_the_product_of_daily_growth():
    u = _universe()
    days = rh.replay(u, {})
    s = rh.summarise(days)
    prod = 100.0
    for d in days.values():
        prod *= d["growth"]
    assert s["final"] == pytest.approx(prod, rel=1e-9)
    assert s["ruin"] == 0


def test_summarise_bankruptcy_is_ruin_not_a_dropped_day():
    days = {
        "2026-08-01": {"growth": 2.0, "accas": [(2.0, True)]},
        "2026-08-02": {"growth": 0.0, "accas": [(2.0, False)]},
        "2026-08-03": {"growth": 5.0, "accas": [(5.0, True)]},
    }
    s = rh.summarise(days)
    assert s["ruin"] == 1
    assert s["mean_log"] == -float("inf")
    assert s["final"] == 0.0
    assert s["maxdd"] == 1.0


def test_ruin_variant_is_not_bootstrapped():
    u = {"2026-08-01": at.rank_legs([
        _leg("a", 0.8, 1.5, "loss"), _leg("b", 0.7, 1.5, "loss")])}
    # a total-loss day only exists if the whole bank is staked, so this
    # scenario pins per_day explicitly rather than inheriting the live default
    ruinous = {"stake_frac": 1.0, "stake_mode": "per_day"}
    assert rh.summarise(rh.replay(u, ruinous))["ruin"] == 1
    assert rh.paired_bootstrap(u, {}, ruinous, n=20) is None


def test_kelly_sweep_skips_ruin_cells(capsys):
    u = {"2026-08-01": at.rank_legs([
        _leg("a", 0.8, 1.5, "loss"), _leg("b", 0.7, 1.5, "loss")])}
    # A one-acca day can only be a RUIN cell under per_day; per_acca caps it
    # at STAKE_FRAC/MAX_ACCAS by design. This test is about the sweep
    # SKIPPING ruin cells, so it pins the mode that can produce one.
    rh.cmd_kelly(u, {"stake_mode": "per_day"})
    output = capsys.readouterr().out
    assert "100%      RUIN" in output
    assert "<- SKIPPED" in output


# ---------------- band table -------------------------------------------------

def test_leg_bands_applies_the_live_floor():
    """2026-09-04: the table said 'floor applied' and applied none — 11% of
    its legs (42% of the 0.75+ cell) were sub-floor legs the engine cannot bet."""
    u = {"2026-08-01": at.rank_legs(
        [_leg(f"sub{i}", 0.80, 1.05) for i in range(6)] +
        [_leg(f"ok{i}", 0.80, 1.50) for i in range(12)])}
    bands, sat_days = rh.leg_bands(u)
    assert sat_days == 1
    assert bands["0.75+"][0] == 12, "sub-1.20 legs must not enter the band table"


def test_leg_bands_uses_the_floored_pool_for_saturation():
    """A day is saturated only if the pool the engine can actually bet is
    >= VOLUME_POOL — counting sub-floor legs invents saturated days."""
    u = {"2026-08-01": at.rank_legs(
        [_leg(f"sub{i}", 0.80, 1.05) for i in range(10)] +
        [_leg(f"ok{i}", 0.80, 1.50) for i in range(4)])}
    _, sat_days = rh.leg_bands(u)
    assert sat_days == 0


# ---------------- effect concentration --------------------------------------

def test_effect_concentration_flags_a_one_day_effect():
    """A difference carried by a single day must be reported as such — the
    '4 accas/day' signal was 117% one treble on 2026-08-25."""
    # every day offers exactly 6 legs (max_accas=4 changes nothing) except one,
    # where a monster 4th acca wins
    u = {}
    for d in range(6):
        u[f"2026-08-{d+1:02d}"] = at.rank_legs(
            [_leg(f"{d}_{i}", 0.70 - i * 0.01, 1.50,
                  "win" if (d + i) % 2 else "loss") for i in range(6)])
    day = "2026-08-01"
    u[day] = at.rank_legs(u[day] + [_leg("boom1", 0.50, 9.0, "win"),
                                    _leg("boom2", 0.50, 9.0, "win")])
    e = rh.effect_concentration(u, {}, {"max_accas": 4})
    assert e is not None
    assert e["top_day"] == day
    assert e["top_share"] > 0.4


# ---------------- slot table (checkpoint ① at leg scale) --------------------

def test_slot_table_like_for_like_uses_only_days_that_reach_the_slot():
    """Slot 1 pooled over every day vs slot 8 pooled over big days only is a
    confounded comparison. min_pool restricts to days that offer every slot."""
    u = {"2026-08-01": at.rank_legs([_leg(f"a{i}", 0.80 - i / 100, 1.50) for i in range(4)]),
         "2026-08-02": at.rank_legs([_leg(f"b{i}", 0.80 - i / 100, 1.50) for i in range(10)])}
    slots_all, _, days_all = rh.slot_table(u)
    slots_8, _, days_8 = rh.slot_table(u, min_pool=8)
    assert days_all == 2 and days_8 == 1
    assert slots_all[1][0] == 2                       # both days reach slot 1
    assert slots_8[1][0] == slots_8[8][0] == 1        # like-for-like: same day count


def test_slot_table_respects_the_floor_and_the_rank_order():
    u = {"2026-08-01": at.rank_legs(
        [_leg("sub", 0.90, 1.05)] + [_leg(f"ok{i}", 0.80 - i / 100, 1.50) for i in range(4)])}
    slots, accas, _ = rh.slot_table(u)
    assert slots[1][0] == 1 and slots[5][0] == 0      # sub-floor leg excluded
    assert accas[1][0] == 1 and accas[3][0] == 0


# ---------------- leagues= (harness-only concentration filter) --------------

def test_parse_spec_accepts_leagues_and_still_rejects_unknown_keys():
    assert rh.parse_spec("leagues=EPL|Sc1") == {"leagues": "EPL|Sc1"}
    assert rh.parse_spec("floor=1.3,leagues=EPL") == {"floor": 1.3, "leagues": "EPL"}
    assert rh.parse_spec("floor=1.3,cup_floor=1.4") == {"floor": 1.3, "cup_floor": 1.4}
    assert rh.parse_spec("teams=dortmund|paok") == {"teams": "dortmund|paok"}
    assert rh.parse_spec("side=HOME|AWAY") == {"side": "HOME|AWAY"}
    with pytest.raises(SystemExit):
        rh.parse_spec("nonsense=1")


def test_side_filter_keeps_only_named_backed_sides():
    def leg(tag, pick):
        return {"match": f"H{tag} vs A{tag}", "pick": pick, "prob": 0.75,
                "odds": 1.40, "result": "win", "row": {}}
    pool = at.rank_legs([leg("h", "HOME"), leg("a", "AWAY"), leg("d", "DRAW")])
    kept = rh._filtered_pool(pool, {"side": "HOME"})
    assert [l["pick"] for l in kept] == ["HOME"]
    kept = rh._filtered_pool(pool, {"side": "HOME|DRAW"})
    assert {l["pick"] for l in kept} == {"HOME", "DRAW"}
    with pytest.raises(SystemExit):
        rh._filtered_pool(pool, {"side": "UP"})


def test_drop_pending_days_excludes_ungradeable_days_pairsafe(monkeypatch):
    # Default: a pending SELECTED card nan's the headline (strict doctrine).
    # With --drop-pending-days armed, the summary uses the graded subset —
    # exactly what the paired bootstrap already does pair-wise.
    def day(g):
        return {"growth": g, "accas": [(2.0, g > 1)], "void_legs": 0,
                "legs": [], "stake_pct": [25]}

    days = rh.ReplayDays()
    days["2026-10-01"] = day(1.5)
    days["2026-10-02"] = day(0.5)
    days.pending["2026-10-03"] = [{"unsettled": True}]
    strict = rh.summarise(days)
    assert math.isnan(strict["mean_log"]) and strict["pending_days"] == 1
    assert strict["realized_mean_log"] == pytest.approx(
        (math.log(1.5) + math.log(0.5)) / 2)  # conditional value stays visible
    assert sorted(days.pending) == ["2026-10-03"]  # input never mutated
    purified = rh._graded_only(days)
    s = rh.summarise(purified)
    assert s["pending_days"] == 0 and s["days"] == 2 and not math.isnan(s["mean_log"])
    assert s["mean_log"] == pytest.approx((math.log(1.5) + math.log(0.5)) / 2)


def test_armed_floor_and_retired_saturation_flow_into_bare_plan_day():
    # 2026-11-15 ship receipt (era-ladder A/B, P=98%): bare plan_day MUST see
    # the armed constants, or live tickets and parity snapshots diverge.
    assert at.MIN_LEG_ODDS == 1.25
    assert at.SATURATED_ACCAS is None      # retired 2026-11-30 (was 5)

    def leg(i, odds, prob):
        return {"match": f"Pin Home{i} vs Pin Away{i}", "pick": "HOME",
                "prob": prob, "odds": odds, "result": "win",
                "row": {"home": f"Pin Home{i}", "away": f"Pin Away{i}",
                        "league": "Pin League"}}

    # Floor: two 1.27 legs now form an acca (1.30 refused them before).
    two = at.rank_legs([leg(0, 1.27, 0.80), leg(1, 1.27, 0.79)])
    plan = at.plan_day(two, 100.0)
    assert len(plan) == 1 and min(l["odds"] for a in plan for l in a["legs"]) == 1.27
    # Saturation: pool of 14 >= VOLUME_POOL(12), but the retired SATURATED_ACCAS
    # override is gone -> the day plans the plain MAX_ACCAS card.
    pool = at.rank_legs([leg(i, round(1.30 + 0.05 * (i % 7), 2), 0.90 - i / 100)
                         for i in range(14)])
    plan = at.plan_day(pool, 100.0)
    assert len(plan) == at.MAX_ACCAS == 2


def test_acca_veto_zero_cap_means_no_combined_cap_not_kill_everything():
    # 2026-11-15: a literal "0:odd:prob" spec zeroed all 25 candidate-days
    # because every acca is priced >= 0.0. cap<=0 must DISABLE the cap test.
    veto = rh._combined_veto("0:1.5:0.60")
    suspect = {"odds": 2.66, "legs": [{"odds": 1.90, "prob": 0.50},
                                     {"odds": 1.40, "prob": 0.80}]}
    clean_hi_price = {"odds": 4.50, "legs": [{"odds": 1.50, "prob": 0.70},
                                             {"odds": 3.00, "prob": 0.65}]}
    assert veto(suspect) is True            # suspect leg (1.90 > 1.5, 0.50 < 0.60)
    assert veto(clean_hi_price) is False    # price 4.50 must NOT trip a disabled cap
    # odd_floor 0 = pure prob-floor probe; cap alone unaffected by the change.
    prob_only = rh._combined_veto("0:0:0.60")
    assert prob_only({"odds": 1.80, "legs": [{"odds": 1.30, "prob": 0.55}]}) is True
    assert prob_only({"odds": 1.80, "legs": [{"odds": 1.30, "prob": 0.65}]}) is False
    assert rh._combined_veto("2.6")({"odds": 2.70, "legs": []}) is True
    assert rh._combined_veto("2.6")({"odds": 2.50, "legs": []}) is False


def test_teams_filter_includes_and_excludes_on_match_and_row_names():
    def leg(tag, home, away):
        return {"match": f"{home} vs {away}", "pick": "HOME", "prob": 0.75,
                "odds": 1.40, "result": "win", "row": {"home": home, "away": away}}
    pool = at.rank_legs([
        leg("a", "Borussia Dortmund", "Werder Bremen"),
        leg("b", "PAOK", "Kalamata"),
        leg("c", "Molde", "Aalesund"),
    ])
    # Include: only named teams survive (match text OR row home/away).
    kept = rh._filtered_pool(pool, {"teams": "dortmund|paok"})
    assert {l["row"]["home"] for l in kept} == {"Borussia Dortmund", "PAOK"}
    # Exclude: named teams are dropped from the pool the selector sees.
    kept = rh._filtered_pool(pool, {"teams": "!dortmund"})
    assert {l["row"]["home"] for l in kept} == {"PAOK", "Molde"}
    # Case-insensitive, either side counts.
    kept = rh._filtered_pool(pool, {"teams": "!kalamata"})
    assert {l["row"]["home"] for l in kept} == {"Borussia Dortmund", "Molde"}


def test_cup_floor_filter_elevates_hurdle_on_cup_matches():
    def leg(tag, lg, odds):
        return {"match": f"T{tag} vs O{tag}", "pick": "HOME", "prob": 0.75,
                "odds": odds, "result": "win", "row": {"league": lg}}
    pool = at.rank_legs([
        leg("league_low", "England Premier League", 1.32),
        leg("cup_low", "world: uefa champions league", 1.35),
        leg("cup_high", "world: uefa europa league", 1.45),
    ])
    # Baseline: no cup_floor filter applied
    base_kept = rh._filtered_pool(pool, {"floor": 1.30})
    assert len(base_kept) == 3

    # Differential cup floor: cup matches below 1.40 are filtered out, league 1.32 kept
    cup_kept = rh._filtered_pool(pool, {"floor": 1.30, "cup_floor": 1.40})
    assert len(cup_kept) == 2
    matches = [l["match"] for l in cup_kept]
    assert "Tleague_low vs Oleague_low" in matches
    assert "Tcup_high vs Ocup_high" in matches
    assert "Tcup_low vs Ocup_low" not in matches


def test_leagues_filter_shrinks_the_pool_before_the_live_selector_sees_it():
    def leg(tag, lg):
        return {"match": f"T{tag} vs O{tag}", "pick": "HOME", "prob": 0.75,
                "odds": 1.30, "result": "win", "row": {"league": lg}}
    pool = at.rank_legs([leg("a", "England, Premier League"),
                         leg("b", "Scotland, Premiership"),
                         leg("c", "England, League Two")])
    kept = rh._filtered_pool(pool, {"leagues": "england"})
    assert sorted(l["match"] for l in kept) == ["Ta vs Oa", "Tc vs Oc"]
    assert [l["match"] for l in rh._filtered_pool(pool, {"leagues": "premiership"})] == ["Tb vs Ob"]
    assert rh._filtered_pool(pool, {}) is pool          # no spec, no copy, no filter
    assert rh._filtered_pool(pool, {"min_prob": 0.8}) == []


# ---------------- holdout: the search must pay for its own selection --------

def test_split_universe_partitions_at_the_median_day():
    u = _universe(9)
    older, newer, cut = rh.split_universe(u)
    assert cut == sorted(u)[len(u) // 2]
    assert set(older) | set(newer) == set(u) and not (set(older) & set(newer))
    assert all(d < cut for d in older) and all(d >= cut for d in newer)


def test_holdout_window_ranks_on_the_tuning_half_and_scores_blind():
    u = _universe(10)
    older, newer, _ = rh.split_universe(u)
    r = rh.holdout_window(older, newer, [{}, {"max_accas": 2}, {"max_accas": 4}],
                          min_days=2, min_bets=2)
    assert r["viable"] >= 1 and r["chosen"] is not None
    # the chosen arm is the tuning-half best, by construction
    tuning = {rh.label_of(sp): rh.arm_stats(older, sp)["mean_log"]
              for sp in [{}, {"max_accas": 2}, {"max_accas": 4}]}
    assert r["tune"]["mean_log"] == max(tuning.values())
    # the accounting is internally consistent
    assert 1 <= r["blind_rank"] <= r["blind_n"] == r["viable"]
    assert r["blind_ceiling"] >= r["blind"]["mean_log"]
    assert 0 <= r["top_survive"] <= r["top_n"]


def test_holdout_window_reports_no_viable_arm_instead_of_guessing():
    u = _universe(4)
    older, newer, _ = rh.split_universe(u)
    r = rh.holdout_window(older, newer, [{}], min_days=99)
    assert r["viable"] == 0 and r["chosen"] is None


def test_arm_stats_roi_is_stake_weighted_not_hit_times_odds():
    u = _universe(6)
    s = rh.arm_stats(u, {})
    days = rh.replay(u, {})
    staked = sum(sum(d["stake_pct"]) for d in days.values())
    ret = sum(sum(sp * o for (o, w), sp in zip(d["accas"], d["stake_pct"]) if w)
              for d in days.values())
    assert s["roi"] == pytest.approx((ret - staked) / staked)


# ---------------- pessimistic universe: unsettled legs cost money -----------

def test_pessimistic_universe_grades_unsettled_legs_as_losses(monkeypatch):
    legs = [{"match": "A vs B", "pick": "HOME", "prob": 0.8, "odds": 1.3,
             "result": "win", "row": {}},
            {"match": "C vs D", "pick": "HOME", "prob": 0.7, "odds": 1.3,
             "result": None, "row": {}},          # never settled
            {"match": "E vs F", "pick": "HOME", "prob": 0.6, "odds": 1.3,
             "result": "loss", "row": {}}]
    monkeypatch.setattr(rh.at, "playable_legs",
                        lambda *a, **k: [dict(l) for l in legs])
    # faithful=False: this case grades a synthetic pool, not pool faithfulness
    # (that has its own tests in tests/test_replay_harness_parity.py).
    opt = rh.build_universe([{"date": "2026-08-01"}], {}, faithful=False)
    pes = rh.build_universe([{"date": "2026-08-01"}], {}, unresolved="loss",
                            faithful=False)
    assert len(opt["2026-08-01"]) == 2                       # default: dropped
    assert len(pes["2026-08-01"]) == 3                       # pessimistic: kept
    assert [l["result"] for l in pes["2026-08-01"] if l["match"] == "C vs D"] == ["loss"]


# ---------------- CLV join: the harness must use the audit's own definition --

def _write_clv_ledger(tmp_path, rows):
    import csv as _csv
    import gzip as _gz
    p = tmp_path / "clv_snapshots_2026-09.csv.gz"
    with _gz.open(p, "wt", newline="") as fh:
        w = _csv.DictWriter(fh, fieldnames=["pick_id", "observed_odds", "captured_at_utc",
                                            "league", "odds_provider", "bookmaker",
                                            "snapshot_label"])
        w.writeheader()
        for r in rows:
            w.writerow(r)
    return p


def test_clv_index_beat_rate_matches_the_audit_definition(tmp_path, monkeypatch):
    _write_clv_ledger(tmp_path, [
        # beat: first 2.00 -> last 1.80 (the close shortened: good CLV)
        {"pick_id": "p-beat", "observed_odds": "2.00", "captured_at_utc": "2026-09-01T08:00:00",
         "league": "EPL", "odds_provider": "betexplorer_odds", "bookmaker": "b1",
         "snapshot_label": "pick_time"},
        {"pick_id": "p-beat", "observed_odds": "1.80", "captured_at_utc": "2026-09-01T16:00:00",
         "league": "EPL", "odds_provider": "betexplorer_odds", "bookmaker": "b1",
         "snapshot_label": "end_of_run"},
        # drift out: first 1.80 -> last 2.10 (the close beat us)
        {"pick_id": "p-drift", "observed_odds": "1.80", "captured_at_utc": "2026-09-01T08:00:00",
         "league": "Sc1", "odds_provider": "scoutingstats_odds", "bookmaker": "b2",
         "snapshot_label": "pick_time"},
        {"pick_id": "p-drift", "observed_odds": "2.10", "captured_at_utc": "2026-09-01T16:00:00",
         "league": "Sc1", "odds_provider": "scoutingstats_odds", "bookmaker": "b2",
         "snapshot_label": "end_of_run"},
        # single price: must be ignored (no CLV measurable)
        {"pick_id": "p-one", "observed_odds": "1.90", "captured_at_utc": "2026-09-01T08:00:00",
         "league": "EPL", "odds_provider": "x", "bookmaker": "b3", "snapshot_label": "pick_time"},
    ])
    monkeypatch.setattr(rh, "LOCALDATA", tmp_path)
    idx = rh.clv_index()
    assert set(idx) == {"p-beat", "p-drift"}
    assert idx["p-beat"]["beat"] is True and idx["p-drift"]["beat"] is False
    assert idx["p-beat"]["raw_delta"] == pytest.approx(-0.20)
    assert idx["p-drift"]["raw_delta"] == pytest.approx(+0.30)


def test_clv_cells_split_by_a_field(tmp_path, monkeypatch):
    _write_clv_ledger(tmp_path, [
        {"pick_id": f"p{i}", "observed_odds": o1, "captured_at_utc": "2026-09-01T08:00:00",
         "league": lg, "odds_provider": "x", "bookmaker": "b", "snapshot_label": "pick_time"}
        for i, (o1, lg) in enumerate([("2.00", "EPL"), ("2.00", "EPL"), ("1.80", "Sc1")])
    ] + [
        {"pick_id": f"p{i}", "observed_odds": o2, "captured_at_utc": "2026-09-01T16:00:00",
         "league": lg, "odds_provider": "x", "bookmaker": "b", "snapshot_label": "end_of_run"}
        for i, (o2, lg) in enumerate([("1.90", "EPL"), ("1.95", "EPL"), ("2.20", "Sc1")])
    ])
    monkeypatch.setattr(rh, "LOCALDATA", tmp_path)
    idx = rh.clv_index()

    class FakeLeg(dict):
        pass

    def fake_pick_id(day, leg):
        return leg["pid"]
    monkeypatch.setattr(rh, "leg_pick_id", fake_pick_id)
    legs = {"2026-09-01": [FakeLeg(pid="p0"), FakeLeg(pid="p1"), FakeLeg(pid="p2")]}
    assert rh._clv_cells(legs, idx)["ALL"]["n"] == 3
    by = rh._clv_cells(legs, idx, split="league")
    assert by["EPL"]["n"] == 2 and by["Sc1"]["n"] == 1
    assert by["EPL"]["beat_rate"] == 1.0 and by["Sc1"]["beat_rate"] == 0.0


# ---------------- the pre-registered bar must refuse to judge early ---------

def test_october_bar_refuses_to_adopt_below_the_n_floor(capsys):
    u = _universe(6)
    rc = rh.cmd_october(u, [{"max_accas": 2}], since="2026-01-01", min_days=60)
    out = capsys.readouterr().out
    assert rc == 0
    assert "NOT YET" in out and "MUST NOT adopt" in out
    assert "[FAIL] n >= 60" in out and "NOT ADOPTABLE" in out


def test_target_projection_prints_the_p10_plan_beside_the_median(capsys):
    u = _universe(10)
    rc = rh.cmd_target(u, {"max_accas": 2}, capital=100_000, target=1_000_000)
    out = capsys.readouterr().out
    assert rc in (0, 1)
    assert "p10  (plan on this)" in out and "do not plan on it" in out
    assert "not a promise about money" in out


def test_clv_split_says_what_an_empty_table_means(tmp_path, monkeypatch, capsys):
    """A split where no cell reaches the noise floor must report the
    dispersion, not print a header and nothing (2026-09-09: the league split
    printed an empty table and looked like a crash)."""
    u = _universe(2)
    # one priced pick per ridden leg, each in its own league -> every cell n=1
    rows = []
    i = 0
    for pool in u.values():
        for leg in pool:
            pid = leg["match"]
            for odds, when in (("2.00", "2026-09-01T08:00:00"), ("1.90", "2026-09-01T16:00:00")):
                rows.append({"pick_id": pid, "observed_odds": odds, "captured_at_utc": when,
                             "league": f"LG{i}", "odds_provider": "x", "bookmaker": "b",
                             "snapshot_label": "pick_time"})
            i += 1
    _write_clv_ledger(tmp_path, rows)
    monkeypatch.setattr(rh, "LOCALDATA", tmp_path)
    monkeypatch.setattr(rh, "leg_pick_id", lambda day, leg: leg["match"])
    rh.cmd_clv(u, {}, split="league")
    out = capsys.readouterr().out
    assert "NO cell reached n>=15" in out
    assert "That dispersion is the finding" in out
    assert "Largest cells anyway" in out


# ---------------- --sweep: the scoreboard must not be able to no-op ---------

def test_sweep_families_only_use_known_engine_keys():
    """A typo'd knob in the sweep table would silently replay the live
    settings and print a no-op comparison — the exact bug the 2026-09-04
    audit found in --ab. An empty spec would A/B live against live."""
    allowed = rh.ENGINE_KEYS | {"min_prob", "leagues", "rules"}
    for fam, arms in rh.SWEEP_FAMILIES.items():
        assert arms, f"{fam} has no arms"
        for label, spec in arms:
            assert spec, f"{fam}/{label}: empty spec = live vs live (a no-op)"
            unknown = set(spec) - allowed
            assert not unknown, f"{fam}/{label}: unknown knob(s) {sorted(unknown)} would no-op"


def test_sweep_row_prints_the_arm_and_returns_the_bar(capsys):
    u = _universe(8)
    bar, log = rh._sweep_row(u, {"max_accas": 2}, "test arm")
    out = capsys.readouterr().out
    assert isinstance(bar, bool)
    assert "test arm" in out and ("PASS" in out or "fail" in out)
    # the number it prints must be the arm's own growth, or the section that
    # counts "grows on its own" would be counting something else
    assert log == rh.arm_stats(u, {"max_accas": 2})["mean_log"]


def test_sweep_combo_family_holds_real_setting_tuples():
    """The one-knob families answer 'is this knob better'. Only the combo
    family answers 'is this CONFIG better', so it must contain at least one
    arm that moves more than one knob at once."""
    arms = rh.SWEEP_FAMILIES["combo"]
    assert any(len(spec) >= 2 for _, spec in arms)
    labels = [lb for lb, _ in arms]
    assert len(labels) == len(set(labels)), "duplicate labels collapse in the tally"


def test_sweep_reports_arms_that_grow_without_comparing_to_live(capsys, monkeypatch):
    """p10/P>better are measured against live, and live is negative — so a
    smaller stake wins that comparison while still losing money. The
    scoreboard must also say, per arm, how many windows it grew in on its
    own, or the stake arms look like winners they are not."""
    u = _universe(8)
    monkeypatch.setattr(rh, "build_universe", lambda a, st, **kw: u)
    rh.cmd_sweep(None, None, families=["combo"])
    out = capsys.readouterr().out
    assert "STANDS ON ITS OWN" in out
    assert "/5" in out
    for label, _ in rh.SWEEP_FAMILIES["combo"]:
        assert label in out, f"{label} missing from the scoreboard"


def test_sweep_blind_halves_score_the_arm_not_the_holdout_winner():
    """Regression: the blind-half section once reported whichever arm won the
    tuning half, so every stake_frac arm printed live's identical number."""
    src = (ROOT / "scripts" / "replay_harness.py").read_text()
    i = src.index("BLIND HALVES (tune on one half")
    body = src[i:i + 1400]
    assert "holdout_window(" not in body, "blind halves must score the arm itself"
    assert "arm_stats(newer, spec)" in body and "arm_stats(older, spec)" in body


# ---------------- --rules-split / rules= : rule filters -------------------

def _rleg(tag, rule, odds=2.0, result="win", prob=0.75):
    leg = _leg(tag, prob, odds, result)
    leg["row"] = {"rule": rule, "league": "LG"}
    return leg


def test_rule_roi_table_uses_the_picks_audit_definition():
    """Flat stake, sum(pnl)/n — the same arithmetic as
    audit_recent_picks.summarize_scored, so the harness table reconciles with
    the 'By rule' section of the picks audit instead of disagreeing with it."""
    u = {"2026-08-01": [_rleg("a", "r1", 3.0, "win"),
                        _rleg("b", "r1", 2.0, "loss"),
                        _rleg("c", "r2", 1.5, "win"),
                        _rleg("d", "r2", 1.5, "pending")]}
    t = rh.rule_roi_table(u)
    assert t["r1"]["n"] == 2 and t["r1"]["wins"] == 1
    assert abs(t["r1"]["roi"] - ((3.0 - 1) - 1) / 2) < 1e-9
    # unsettled legs are excluded, not counted as losses
    assert t["r2"] == {"n": 1, "wins": 1, "roi": 0.5}
    assert rh.rule_roi_table(u, min_legs=2) == {k: v for k, v in t.items() if k == "r1"}


def test_rules_spec_filters_the_pool_three_ways():
    pool = [_rleg("a", "ml-meta avg_p>=55"),
            _rleg("b", "ml-meta avg_p>=60"),
            _rleg("c", "2way-unanimous avg_p>=70"),
            _rleg("d", "3way-unanimous avg_p>=65")]
    names = lambda spec: sorted(at._rule_of(x) for x in rh._filtered_pool(pool, spec))
    assert names({"rules": "2way-unanimous avg_p>=70"}) == ["2way-unanimous avg_p>=70"]
    assert names({"rules": "fam:ml-meta"}) == ["ml-meta avg_p>=55", "ml-meta avg_p>=60"]
    assert names({"rules": "!fam:ml-meta"}) == ["2way-unanimous avg_p>=70",
                                               "3way-unanimous avg_p>=65"]
    assert names({"rules": "ml-meta avg_p>=55|!ml-meta avg_p>=55"}) == []
    assert names({}) == sorted(at._rule_of(x) for x in pool)  # no filter = untouched
    # a typo'd rule name must be LOUD (empty card), never a silent no-op
    assert names({"rules": "ml-meta avg_p>=5"}) == []
    assert rh.card_for_day(pool, {"rules": "ml-meta avg_p>=5"}) == []
    # a rule name survives the comma-separated spec syntax untouched
    assert rh.parse_spec("rules=fam:ml-meta,max_accas=2") == {
        "rules": "fam:ml-meta", "max_accas": 2}


def test_rules_split_fits_on_the_tuning_half_only(monkeypatch):
    """The whole point of the command: a rule that is positive ONLY on the
    half being scored must never enter the whitelist, and the blind figure
    must not be the in-sample figure."""
    older = {"2026-07-01": [_rleg(f"a{i}", "good", 2.0, "win") for i in range(6)],
             "2026-07-02": [_rleg(f"b{i}", "bad", 1.5, "loss") for i in range(6)]}
    newer = {"2026-08-01": [_rleg(f"c{i}", "bad", 2.5, "win") for i in range(6)],
             "2026-08-02": [_rleg(f"d{i}", "good", 1.4, "loss") for i in range(6)]}
    u = {**older, **newer}
    monkeypatch.setattr(rh, "build_universe", lambda a, st, **kw: u)
    monkeypatch.setattr(rh, "split_universe",
                        lambda uu, cut=None: (older, newer, "2026-08-01"))
    res = rh.cmd_rules_split(None, None, min_legs=3)
    # 'bad' is +66% on the newer half and -100% on the older one: fitting on
    # the older half must exclude it even though scoring on the newer would
    # have loved it.
    assert "bad" not in res["forward"]["keep"]
    assert "good" in res["forward"]["keep"]
    assert res["forward"]["blind"]["mean_log"] != res["forward"]["in_sample"]["mean_log"]


# ------- a no-bet day is FLAT, not absent from the comparison -------------

def test_no_bet_day_is_flat_not_absent_from_the_comparison(monkeypatch):
    """Regression 2026-09-09: both comparison helpers averaged each arm over
    its OWN day set. For an arm that changes WHICH days are bet — every rule
    filter, min_prob, min_accas — that is not a paired difference at all, and
    it silently drops the days one arm skipped. A day an arm does not bet
    leaves its bank flat, so it belongs in both averages as log growth 0."""
    import math

    a_days = {"d1": {"growth": 1.10}, "d2": {"growth": 0.90}, "d3": {"growth": 1.05}}
    b_days = {"d1": {"growth": 1.10}, "d3": {"growth": 0.80}}     # stands aside on d2

    def fake_replay(u, spec):
        return b_days if spec else a_days

    monkeypatch.setattr(rh, "replay", fake_replay)
    ec = rh.effect_concentration({}, {}, {"rules": "anything"})
    want_a = (math.log(1.10) + math.log(0.90) + math.log(1.05)) / 3
    want_b = (math.log(1.10) + 0.0 + math.log(0.80)) / 3
    assert abs(ec["full"] - (want_b - want_a)) < 1e-9
    # the dropped-day-only reading would have said B was BETTER than A here
    assert ec["full"] < 0


def test_both_comparison_helpers_use_the_union_of_bet_days():
    src = (ROOT / "scripts" / "replay_harness.py").read_text()
    for fn in ("def effect_concentration", "def paired_bootstrap"):
        body = src[src.index(fn):src.index(fn) + 2200]
        assert "set(da) | set(db)" in body, f"{fn} must compare on the same days"
        assert "if d in ga else 0.0" in body or "if d in da else 0.0" in body, \
            f"{fn} must score a no-bet day as flat"


# ------- the October bar must not be passable by losing more slowly -------

def _flat(days, growth, bets=1):
    return {d: {"growth": growth, "accas": [(2.0, growth > 1)] * bets,
                "stake_pct": [10.0] * bets} for d in days}


def test_october_bar_rejects_an_arm_that_only_loses_more_slowly(monkeypatch, capsys):
    """Every other criterion in --october compares against live, and live is
    negative — so an arm that merely loses more slowly would pass all of them.
    The own-growth criterion exists to stop exactly that."""
    days = [f"2026-09-{i:02d}" for i in range(10, 20)]
    u = {d: ["OK"] for d in days}
    monkeypatch.setattr(rh, "replay",
                        lambda uu, spec: _flat(days, 0.99 if spec else 0.90))
    rh.cmd_october(u, [{"max_accas": 2}], since="2026-09-01", min_days=5)
    out = capsys.readouterr().out
    assert "[PASS] bootstrap p10 > 0" in out          # it does beat live
    assert "[FAIL] grows on its own" in out           # ...and it still loses
    assert "NOT ADOPTABLE" in out


def test_october_bar_catches_an_arm_that_leans_on_unsettled_legs(monkeypatch, capsys):
    """The optimism-penalty criterion: settled -> pessimistic may cost an arm
    no more than it costs live. This is relative on purpose — on genuinely new
    data most legs are unsettled, so an absolute pessimistic threshold would
    auto-fail in October and nothing could ever be adopted."""
    days = [f"2026-09-{i:02d}" for i in range(10, 20)]
    u = {d: ["OK"] for d in days}
    pes = {d: ["PES"] for d in days}

    def fake_replay(uu, spec):
        is_pes = bool(uu) and next(iter(uu.values())) == ["PES"]
        if is_pes:
            return _flat(days, 0.70 if spec else 0.985)   # arm collapses
        return _flat(days, 1.05 if spec else 0.90)

    monkeypatch.setattr(rh, "replay", fake_replay)
    rh.cmd_october(u, [{"max_accas": 2}], since="2026-09-01", min_days=5,
                   pes_universe=pes)
    out = capsys.readouterr().out
    assert "[PASS] grows on its own" in out
    assert "[FAIL] optimism penalty <= live's" in out
    assert "NOT ADOPTABLE" in out


# Exact downstream replay: real planner, retained decision, independent ledger.
def _retained_decision(tmp_path, monkeypatch):
    import json
    import copy
    localdata = tmp_path / "localdata"
    localdata.mkdir()
    monkeypatch.setattr(at, "LOCALDATA", localdata)
    day = "2026-10-27"
    now = at.datetime.fromisoformat(day + "T09:00:00+02:00")
    pool = [_leg(i, .85 - i * .01, 1.5, None) for i in range(8)]
    for leg in pool:
        home, away = leg["match"].split(" vs ")
        leg["row"] = dict(home=home, away=away, date=day, market="1x2",
                          bucket="CERTIFIED_CLEAN", bookmaker="Book A", odds_source="oddspapi",
                          kickoff=day + "T20:00:00+02:00", price_evidence="TEST")
    bank_state = dict(bank=100., open_slips=[dict(date="2026-10-26", staked_pct=20.,
                                                accas=[dict(stake_pct=20.)])])
    context = at.ticket_decision_context(
        "main", day, now, [l["row"] for l in pool], pool, 80., bank=100.,
        bank_state=bank_state,
        policy=dict(pnl_weights={}, slice_policy={}, gate_labels=[]))
    plan = at.plan_ticket_decision(context)
    assert plan
    at.write_decision_receipt(context, plan, frozen=True)
    state = dict(bank=100., history=[], open_slips=[dict(date=day, accas=copy.deepcopy(plan))],
                 frozen_by_date={day: dict(frozen_at=now.isoformat())})
    (localdata / "auto_tickets_state.json").write_text(json.dumps(state))
    (localdata / "enhancement_tickets_state.json").write_text(json.dumps(at.fresh_state()))
    return localdata, context, plan, state


def test_exact_receipt_replay_is_read_only_and_captures_free_bank(tmp_path, monkeypatch):
    localdata, context, plan, state = _retained_decision(tmp_path, monkeypatch)
    def forbidden(*a, **kw):
        raise AssertionError("replay must not refresh policy, settle, or resolve results")
    for name in ("load_settled", "load_settled_scores", "save_state", "compute_bucket_pnl",
                 "compute_bucket_slice", "ensure_slice_seeded"):
        monkeypatch.setattr(at, name, forbidden)
    monkeypatch.setattr(at.acca_gate, "refresh", forbidden)
    monkeypatch.setattr(at, "MAX_ACCAS", 99)
    monkeypatch.setattr(at, "STAKE_FRAC", .99)
    before = {p: p.read_bytes() for p in localdata.rglob("*") if p.is_file()}
    report = rh.decision_parity_report(tmp_path)
    assert report["status"] == "PASS"
    item = report["lanes"]["main"]["receipts"][0]
    assert (item["status"], item["ledger"], item["bank_reconciliation"]) == ("MATCH",) * 3
    assert item["committed_excluding_target"] == 20
    assert sum(a["stake_pct"] for a in plan) == 20
    assert before == {p: p.read_bytes() for p in localdata.rglob("*") if p.is_file()}


@pytest.mark.parametrize("field,value", [
    ("match", "Other vs Fixture"), ("market", "btts_yes"), ("pick", "DRAW"),
    ("price_book", "Book B"), ("price_source", "other_source"), ("odds", 1.6),
])
def test_full_retained_execution_identity_matters(tmp_path, monkeypatch, field, value):
    import json
    localdata, _, _, state = _retained_decision(tmp_path, monkeypatch)
    state["open_slips"][0]["accas"][0]["legs"][0][field] = value
    (localdata / "auto_tickets_state.json").write_text(json.dumps(state))
    report = rh.decision_parity_report(tmp_path)
    assert report["status"] == "FAIL"
    assert report["lanes"]["main"]["receipts"][0]["ledger"] == "DIFF"


@pytest.mark.parametrize("change", ["stake", "pairing", "freeze", "bank", "hash", "plan_identity"])
def test_parity_red_team_corruption_never_passes(tmp_path, monkeypatch, change):
    import json
    localdata, context, plan, state = _retained_decision(tmp_path, monkeypatch)
    receipt = at.decision_receipt_path(context["date"])
    payload = at.read_ticket_receipt(receipt)
    if change == "stake":
        state["open_slips"][0]["accas"][0]["stake_pct"] += 1
    elif change == "pairing":
        a, b = state["open_slips"][0]["accas"][:2]
        a["legs"][0], b["legs"][0] = b["legs"][0], a["legs"][0]
    elif change == "freeze":
        state["frozen_by_date"][context["date"]]["frozen_at"] = "2026-10-27T10:00:00+02:00"
    elif change == "bank":
        payload["context"]["bank_total"] += 1
    elif change == "plan_identity":
        payload["plan"][0]["legs"][0]["price_book"] = "unretained different book"
    else:
        payload["sha256"] = "corrupt"
    if change != "hash":
        payload.pop("sha256")
        payload["sha256"] = at._decision_digest(payload)
    at.write_ticket_receipt(receipt, json.dumps(payload))
    (localdata / "auto_tickets_state.json").write_text(json.dumps(state))
    assert rh.decision_parity_report(tmp_path)["status"] == "FAIL"


def test_frozen_receipt_write_once_and_nonfinite_capture_failure_is_a_warning(tmp_path, monkeypatch, capsys):
    localdata, context, _, _ = _retained_decision(tmp_path, monkeypatch)
    receipt = at.decision_receipt_path(context["date"])
    before = receipt.read_bytes()
    at.write_decision_receipt(context, [], frozen=False)
    assert receipt.read_bytes() == before
    context["date"] = "2026-10-28"
    context["slate"][0]["optional_research_field"] = float("nan")
    at.write_decision_receipt(context, [])
    assert not at.decision_receipt_path(context["date"]).exists()
    assert "::warning::DECISION RECEIPT NOT PERSISTED" in capsys.readouterr().err


@pytest.mark.parametrize("raw", ["[]", "null", '{"open_slips":null}', '{"history":[null]}'])
def test_malformed_state_is_reported_not_repaired(tmp_path, raw):
    base = tmp_path / "localdata"
    base.mkdir()
    (base / "auto_tickets_state.json").write_text(raw)
    report = rh.decision_parity_report(tmp_path)
    assert report["status"] == "INSUFFICIENT_EVIDENCE"
    assert report["lanes"]["main"]["state_error"]
    assert (base / "auto_tickets_state.json").read_text() == raw


def test_legacy_days_are_unreconstructable_not_a_historical_pass(tmp_path, monkeypatch):
    import json
    localdata, context, _, state = _retained_decision(tmp_path, monkeypatch)
    state["history"].append(dict(date="2026-01-01", staked_pct=25))
    (localdata / "auto_tickets_state.json").write_text(json.dumps(state))
    report = rh.decision_parity_report(tmp_path)
    assert report["status"] == "PARTIAL"
    assert report["lanes"]["main"]["missing_receipt_days"] == ["2026-01-01"]
    at.decision_receipt_path(context["date"]).unlink()
    assert rh.decision_parity_report(tmp_path)["status"] == "INSUFFICIENT_EVIDENCE"


def test_selection_precedes_grading_and_pending_is_not_repaired_or_zero(tmp_path):
    import math
    universe = _universe(1)
    day, pool = next(iter(universe.items()))
    chosen = rh.card_for_day(pool, {})
    for leg in pool:
        leg["result"] = "win"
    chosen[0][0]["result"] = None
    days = rh.replay(universe, {})
    assert day not in days and day in days.pending
    assert [tuple(l["match"] for l in a["legs"]) for a in days.pending[day]] == [
        tuple(l["match"] for l in a) for a in chosen]
    summary = rh.summarise(days)
    assert summary["pending_days"] == 1
    assert math.isnan(summary["final"]) and math.isnan(summary["mean_log"])
    assert summary["days"] == 0


@pytest.mark.parametrize("results,expected", [
    (["win", "void"], 1.025), (["void", "void"], 1.),
    (["loss", "void"], .9), (["loss", None], .9), (["win", "win"], 1.056),
])
def test_void_and_early_loss_use_book_style_settlement(results, expected):
    plan = [dict(stake_pct=10., odds=1.56, legs=[dict(odds=1.25, result=results[0]),
                                                dict(odds=1.25, result=results[1])])]
    assert rh.day_growth(plan) == pytest.approx(expected)


def test_pending_is_excluded_from_both_paired_arms_not_flattened_to_no_bet(monkeypatch):
    a, b = rh.ReplayDays(), rh.ReplayDays()
    a["known"] = dict(growth=1.1)
    b["known"] = dict(growth=1.1)
    a.pending["unknown"] = ["selected ungraded card"]
    b["unknown"] = dict(growth=2.)
    monkeypatch.setattr(rh, "replay", lambda universe, spec: a if spec == "A" else b)
    result = rh.paired_bootstrap({}, "A", "B")
    assert result is not None
    assert result["horizon"] == 1
    assert result["median"] == result["p10"] == result["p90"] == 0


def test_shared_main_sequence_retains_timing_known_results_prior_slate_and_policies(tmp_path, monkeypatch):
    _, context, _, _ = _retained_decision(tmp_path, monkeypatch)
    pool = context['pool']
    pool[0]['row']['kickoff'] = context['date'] + 'T08:00:00+02:00'
    pool[1]['result'] = 'win'
    context['past'] = [[pool[2]['row']['home'].lower(), pool[2]['row']['away'].lower()]]
    pool[3]['row']['bucket'] = 'DOOR_BENCH'
    pool[4]['row']['bucket'] = 'SLICE_BENCH'
    pool[5]['row']['price_evidence'] = 'BLOCKED'
    context['policy'] = dict(pnl_weights={'DOOR_BENCH': 0., 'CERTIFIED_CLEAN': .5},
                             slice_policy={'bench_buckets': ['SLICE_BENCH'],
                                           'rank_caps': {'CAUTION': .7}},
                             gate_labels=['BLOCKED'])
    prepared = at.prepare_ticket_pool(context)
    assert [l['match'] for l in prepared['pool']] == [l['match'] for l in pool[6:]]
    assert {rule for _, rule, _ in prepared['rejections']} == {
        'kickoff_guard', 'already_settled', 'earlier_slate_fixture',
        'tripwire_bucket_benched', 'selection_ladder_bucket_benched', 'acca_price_evidence_gate'}
    assert prepared['gate_pool_size'] == 3
    plan = at.plan_ticket_decision(context, prepared=prepared)
    assert len(plan) == 1 and plan[0]['stake_pct'] == 5.  # free bank 80, 12.5% slot, half weight


@pytest.mark.parametrize('all_void', [False, True])
def test_void_quote_identity_and_partial_settlement_reconcile_separately(tmp_path, monkeypatch, all_void):
    import json
    import copy
    localdata, context, plan, state = _retained_decision(tmp_path, monkeypatch)
    settled = copy.deepcopy(state['open_slips'][0]['accas'].pop(0))
    settled['legs'][0]['result'] = 'void'
    settled['legs'][1]['result'] = 'void' if all_void else 'win'
    settled['odds'] = 1. if all_void else settled['legs'][1]['odds']
    settled['won'] = True
    settled['returned_pct'] = settled['stake_pct'] * settled['odds']
    state['history'] = [dict(date=context['date'], accas=[settled],
                             staked_pct=settled['stake_pct'], returned_pct=settled['returned_pct'])]
    path = localdata / 'auto_tickets_state.json'
    path.write_text(json.dumps(state))
    report = rh.decision_parity_report(tmp_path)
    item = report['lanes']['main']['receipts'][0]
    assert report['status'] == 'PASS'
    assert item['ledger'] == item['settlement'] == 'MATCH'
    assert item['open_accas'] == 1
    state['history'][0]['returned_pct'] += 1
    path.write_text(json.dumps(state))
    assert rh.decision_parity_report(tmp_path)['status'] == 'FAIL'


@pytest.mark.parametrize('raw', ['[]', 'null', '{}', '{"sha256":"broken"}'])
def test_malformed_receipts_do_not_crash_or_pass(tmp_path, monkeypatch, raw):
    _, context, _, _ = _retained_decision(tmp_path, monkeypatch)
    at.write_ticket_receipt(at.decision_receipt_path(context['date']), raw)
    report = rh.decision_parity_report(tmp_path)
    assert report['status'] == 'FAIL'
    assert report['lanes']['main']['receipts'][0]['status'] == 'INVALID'


def test_capture_preserves_lane_stake_fraction_and_global_slot_divisor(monkeypatch):
    monkeypatch.setattr(at, 'ENHANCEMENT_LANE', at.Lane(Path('unused'), 'unused', 'unused', .4))
    options = at.ticket_planner_options('enh')
    assert options['stake_frac'] == .4
    assert options['stake_per_acca'] == .4 / at.MAX_ACCAS
    assert options['max_accas'] == at.ENH_MAX_ACCAS


def test_incomplete_research_path_declines_projection_and_keeps_rank_slots(capsys):
    universe = _universe(1)
    pool = next(iter(universe.values()))
    for leg in pool:
        leg['result'] = 'win'
    pool[0]['result'] = None
    assert rh.cmd_kelly(universe) == 1
    assert rh.cmd_target(universe, {}, 1000.) == 1
    assert capsys.readouterr().out.count('PENDING') == 2
    slots, _, _ = rh.slot_table(universe)
    assert slots[1][0] == 0 and slots[2][0] == 1


def test_captured_no_freeze_floor_does_not_fall_back_to_current_clock_policy(monkeypatch):
    monkeypatch.setattr(at, 'FREEZE_HOUR', 25)
    now = at.datetime.fromisoformat('2026-10-27T08:00:00+02:00')
    legs = [dict(match=f'T{i} vs O{i}', market='btts_yes', price=1.8, probability=.8,
                 verdict='fire', ml_rank_probability=.8, row=dict(date='2026-10-27', home=f'T{i}', away=f'O{i}',
                                          kickoff='2026-10-27T08:30:00+02:00')) for i in range(2)]
    context = at.ticket_decision_context('enh', '2026-10-27', now, [], legs, 100.,
                                         known_results=[None, None])
    assert context['freeze_floor'] is None
    monkeypatch.setattr(at, 'FREEZE_HOUR', 9)
    assert len(at.prepare_ticket_pool(context)['pool']) == 2
    # The uncaptured legacy API still uses the current floor by default.
    assert 'kickoff precedes' in str(at.apply_enhancement_timing(legs, now, '2026-10-27', {}))


def test_consistent_payout_totals_cannot_hide_contradictory_settled_outcomes(tmp_path, monkeypatch):
    import json
    localdata, context, _, state = _retained_decision(tmp_path, monkeypatch)
    acca = state['open_slips'][0]['accas'].pop(0)
    for leg in acca['legs']:
        leg['result'] = 'win'
    acca.update(won=False, returned_pct=0.)  # totals reconcile but outcomes contradict the loss
    state['history'] = [dict(date=context['date'], accas=[acca],
                             staked_pct=acca['stake_pct'], returned_pct=0.)]
    (localdata / 'auto_tickets_state.json').write_text(json.dumps(state))
    report = rh.decision_parity_report(tmp_path)
    assert report['status'] == 'FAIL'
    assert report['lanes']['main']['receipts'][0]['settlement'] == 'DIFF'


def test_legacy_receipt_replay_and_frozen_lossless_migration(tmp_path, monkeypatch):
    import json
    from edgefactory.util import compact_ticket_receipts, ticket_receipt_bytes
    localdata, context, plan, state = _retained_decision(tmp_path, monkeypatch)
    compressed = at.decision_receipt_path(context['date'])
    payload = at.read_ticket_receipt(compressed)
    original = (json.dumps(payload, ensure_ascii=False, indent=2) + '\n').encode()
    legacy = localdata / compressed.name.removesuffix('.gz')
    legacy.write_bytes(original)
    compressed.unlink()
    before = {p: p.read_bytes() for p in localdata.rglob('*') if p.is_file()}
    assert rh.decision_parity_report(tmp_path)['status'] == 'PASS'
    assert before == {p: p.read_bytes() for p in localdata.rglob('*') if p.is_file()}
    # A fresh write must migrate, not overwrite, an existing frozen receipt.
    at.write_decision_receipt(context, [])
    assert not legacy.exists()
    assert ticket_receipt_bytes(compressed) == original
    assert compact_ticket_receipts(localdata) == 0
    assert at.read_ticket_receipt(compressed)['sha256'] == payload['sha256']
    assert rh.decision_parity_report(tmp_path)['status'] == 'PASS'
    binary = compressed.read_bytes()
    at.write_decision_receipt(context, plan, frozen=True)
    assert compressed.read_bytes() == binary


@pytest.mark.parametrize('damage', ['not_gzip', 'truncated', 'bad_deflate'])
def test_damaged_compressed_receipt_is_invalid_not_a_replay_crash(tmp_path, monkeypatch, damage):
    _, context, _, _ = _retained_decision(tmp_path, monkeypatch)
    path = at.decision_receipt_path(context['date'])
    original = path.read_bytes()
    damaged = {'not_gzip': b'not gzip', 'truncated': original[:-8],
               'bad_deflate': original[:10] + b'\x07' + original[11:]}[damage]
    path.write_bytes(damaged)
    report = rh.decision_parity_report(tmp_path)
    assert report['status'] == 'FAIL'
    assert report['lanes']['main']['receipts'][0]['status'] == 'INVALID'
    assert path.read_bytes() == damaged


@pytest.mark.parametrize('different', [False, True])
def test_plain_and_compressed_aliases_cannot_hide_conflicting_evidence(tmp_path, monkeypatch, different):
    import json
    localdata, context, _, _ = _retained_decision(tmp_path, monkeypatch)
    path = at.decision_receipt_path(context['date'])
    payload = at.read_ticket_receipt(path)
    if different:
        payload['extra_evidence'] = 'different but independently hash-valid'
        payload.pop('sha256')
        payload['sha256'] = at._decision_digest(payload)
    (localdata / path.name.removesuffix('.gz')).write_text(json.dumps(payload))
    report = rh.decision_parity_report(tmp_path)
    assert report['status'] == ('FAIL' if different else 'PASS')
    lane = report['lanes']['main']
    if different:
        assert any('conflicting plain/compressed' in r.get('error', '') for r in lane['receipts'])
    else:
        assert len(lane['receipts']) == 1 and len(lane['duplicate_storage_copies']) == 1


def test_compaction_is_deterministic_lossless_and_preserves_invalid_evidence(tmp_path):
    from edgefactory.util import (compact_ticket_receipts, ticket_receipt_path,
                                  ticket_receipt_bytes, encode_ticket_receipt)
    for prefix, raw in [('auto_tickets', b'{not valid JSON'),
                        ('autobets_enh_tickets', ' {"text":"Alcalá", "status":"frozen"}\n'.encode())]:
        legacy = tmp_path / f'{prefix}_2026-10-28_decision.json'
        legacy.write_bytes(raw)
        target = ticket_receipt_path(tmp_path, legacy.name)
        assert compact_ticket_receipts(tmp_path) == 1
        assert not legacy.exists() and ticket_receipt_bytes(target) == raw
        assert target.read_bytes() == encode_ticket_receipt(target, raw)
        assert encode_ticket_receipt(target, raw) == encode_ticket_receipt(target, raw)
        assert compact_ticket_receipts(tmp_path) == 0


def test_failed_compaction_does_not_delete_original(tmp_path, monkeypatch):
    from edgefactory.util import compact_ticket_receipts
    source = tmp_path / 'auto_tickets_2026-10-28_decision.json'
    original = b'{"status":"frozen"}'
    source.write_bytes(original)
    def failed_replace(*args, **kwargs):
        raise OSError('simulated disk error')
    monkeypatch.setattr(Path, 'replace', failed_replace)
    with pytest.raises(OSError, match='simulated disk error'):
        compact_ticket_receipts(tmp_path)
    assert source.read_bytes() == original


@pytest.mark.parametrize('build,expected',[
 ('2026-10-28T10:13:23.123456+02:00',True),
 ('2026-10-28T08:13:23.123456+00:00',True),
 ('2026-10-28T10:13:24.000001+02:00',False),
 ('2026-10-28T10:13:23',False),(None,False),('bad',False)])
def test_freeze_precision_matches_only_the_same_aware_second(build,expected):
    from edgefactory.util import freeze_timestamp_matches
    assert freeze_timestamp_matches('2026-10-28T10:13:23+02:00',build) is expected
    assert not freeze_timestamp_matches('2026-10-28T10:13:23.999999+02:00',build)


def test_real_microsecond_build_time_and_seconds_freeze_record_have_parity(tmp_path,monkeypatch):
    import json
    localdata,context,_,state=_retained_decision(tmp_path,monkeypatch)
    path=at.decision_receipt_path(context['date'])
    payload=at.read_ticket_receipt(path);payload.pop('sha256')
    stamp=payload['context']['build_at']
    from datetime import datetime
    parsed=datetime.fromisoformat(stamp)
    payload['context']['build_at']=parsed.replace(microsecond=123456).isoformat()
    state['frozen_by_date'][context['date']]['frozen_at']=parsed.replace(microsecond=0).isoformat()
    payload['sha256']=at._decision_digest(payload)
    at.write_ticket_receipt(path,json.dumps(payload))
    (localdata/'auto_tickets_state.json').write_text(json.dumps(state))
    assert rh.decision_parity_report(tmp_path)['status']=='PASS'


@pytest.mark.parametrize('damage', [None, 'missing', 'corrupt'])
def test_multipart_frozen_receipt_replays_exactly_or_fails_closed_without_mutation(
        tmp_path, monkeypatch, damage):
    import json
    import random
    from edgefactory import util
    localdata, context, plan, state = _retained_decision(tmp_path, monkeypatch)
    receipt = at.decision_receipt_path(context['date'])
    payload = at.read_ticket_receipt(receipt)
    payload.pop('sha256')
    payload['retained_extra_evidence'] = random.Random(123).randbytes(9000).hex()
    payload['sha256'] = at._decision_digest(payload)
    raw = json.dumps(payload, sort_keys=True, separators=(',', ':')).encode()
    monkeypatch.setattr(util, 'TICKET_RECEIPT_MAX_FILE_BYTES', 4096)
    monkeypatch.setattr(util, '_TICKET_RECEIPT_PART_BYTES', 1024)
    util.write_ticket_receipt(receipt, raw)
    parts = list(receipt.parent.glob(receipt.name + '.part-*'))
    assert parts
    before = {p: p.read_bytes() for p in localdata.rglob('*') if p.is_file()}
    at.write_decision_receipt(context, [], frozen=False)
    assert before == {p: p.read_bytes() for p in localdata.rglob('*') if p.is_file()}
    if damage == 'missing':
        parts[0].unlink()
    elif damage == 'corrupt':
        parts[0].write_bytes(b'bad part')
    snapshot = {p: p.read_bytes() for p in localdata.rglob('*') if p.is_file()}
    def forbidden(*args, **kwargs):
        raise AssertionError('receipt replay must not mutate financial state or refetch facts')
    for name in ('load_settled', 'load_settled_scores', 'save_state', 'compute_bucket_pnl',
                 'compute_bucket_slice', 'ensure_slice_seeded'):
        monkeypatch.setattr(at, name, forbidden)
    report = rh.decision_parity_report(tmp_path)
    assert report['status'] == ('PASS' if damage is None else 'FAIL')
    if damage is None:
        assert util.ticket_receipt_bytes(receipt) == raw
        item = report['lanes']['main']['receipts'][0]
        assert (item['status'], item['ledger'], item['bank_reconciliation']) == ('MATCH',) * 3
    assert snapshot == {p: p.read_bytes() for p in localdata.rglob('*') if p.is_file()}
