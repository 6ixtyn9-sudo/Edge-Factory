"""A leg is graded from its own identity when the merge respells its row.

2026-11-28, acca @2.22, frozen at 09:42 with two legs:

    LEICESTER vs MANSFIELD              HOME @1.53
    Dorking Wanderers vs Farnborough    HOME @1.45

Leicester beat Mansfield 1-0. The result was in the donor set the whole time;
the Dorking leg settled the same day. The Leicester leg sat at ``None`` and
was one day from the 5-day void timer -- which would have voided a WINNING
acca -- because the archived pick row it was frozen against no longer
existed under any key the leg could compute.

Two different folds name the same fixture:

    write (scripts/daily.py match_market_key -> ledger_team_key):
        'LEICESTER' -> 'leicester'   ==   'Leicester City' -> 'leicester'
        'MANSFIELD' -> 'mansfield'   ==   'Mansfield Town' -> 'mansfield'
    read  (scripts/auto_tickets.py _folded_leg_key -> source_team_key):
        'LEICESTER' -> 'leicestercity' == 'Leicester City' -> 'leicestercity'
        'MANSFIELD' -> 'mansfield'     != 'Mansfield Town' -> 'mansfieldtown'

The intraday merge supersedes the archived row for the same fixture+market
("superseded 11 archived row(s) with fresh picks ... (same fixture+date)"),
so the long-name row replaced the board-spelled one the slip was frozen
against. The writer considered the two spellings ONE fixture; the reader
could not reach the survivor, and a missing row is a silent hold until the
void horizon.

The counter-example on the same day proves the mechanism: 'HERTHA BERLIN'
(ledger 'herthaber') and 'Hertha BSC' (ledger 'herthabsc') are DIFFERENT
ledger keys, so the merge kept both rows, and that leg settled normally.

A frozen leg's ``fixture_key`` is the identity of the bet. The archived row
is a vehicle for names, and it is the one artefact the merge may rewrite.
Grading from the leg therefore reads the same evidence from the part that
cannot move; every fail-closed guard of the row path still applies.
"""
from __future__ import annotations

import json
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "src"))

import auto_tickets as at  # noqa: E402

DAY = "2026-11-28"
# The harvest filed the fixture twice, exactly as the 2026-11-28 odds-API
# attempt log shows ('LEICESTER|MANSFIELD' at 11:00, 'Leicester City|
# Mansfield Town' at 19:37).
DONORS = [
    {"date": DAY, "home": "Leicester", "away": "Mansfield",
     "hs": 1, "gs": 0, "outcome": "home"},
    {"date": DAY, "home": "Leicester City", "away": "Mansfield Town",
     "hs": 1, "gs": 0, "outcome": "home"},
    {"date": DAY, "home": "Dorking Wanderers", "away": "Farnborough",
     "hs": 2, "gs": 1, "outcome": "home"},   # the sibling leg, settled same day
]
# The row that survived the merge: the long spelling, which no key derived
# from the frozen leg can produce.
SURVIVING_ROW = {"date": DAY, "home": "Leicester City",
                 "away": "Mansfield Town", "pick": "home"}
DORKING_ROW = {"date": DAY, "home": "Dorking Wanderers",
               "away": "Farnborough", "pick": "home"}
FROZEN_LEG = {"match": "LEICESTER vs MANSFIELD", "pick": "HOME", "prob": 0.71,
              "odds": 1.53, "result": None, "market": "1x2",
              "fixture_key": [DAY, "LEICESTER", "MANSFIELD"]}
DORKING_LEG = {"match": "Dorking Wanderers vs Farnborough", "pick": "HOME",
               "prob": 0.6679, "odds": 1.4484, "result": None, "market": "1x2",
               "fixture_key": [DAY, "Dorking Wanderers", "Farnborough"]}
ACCA_ODDS = 1.53 * 1.4484          # book-style product, settled as 2.22
FROZEN_AT = datetime(2026, 11, 28, 9, 42, tzinfo=at.TZ)


@pytest.fixture(autouse=True)
def _sandbox(tmp_path, monkeypatch):
    """Never touch the real state or donor files."""
    monkeypatch.setattr(at, "STATE_FILE", tmp_path / "state.json")
    monkeypatch.setattr(at, "LOCALDATA", tmp_path)
    monkeypatch.setattr(at, "BUCKET_PNL_FILE", tmp_path / "bucket_pnl.json")
    at.IDENTITY_GRADES.clear()
    at.LEGACY_KEY_HITS.clear()
    at.LEGACY_KEY_REFUSED.clear()
    yield
    at.IDENTITY_GRADES.clear()


@pytest.fixture(autouse=True)
def _clock(monkeypatch):
    """Before the void horizon, independently of the CI date."""
    class Clock(datetime):
        instant = datetime(2026, 11, 29, 12, tzinfo=at.TZ)

        @classmethod
        def now(cls, tz=None):
            return cls.instant.astimezone(tz) if tz else cls.instant.replace(tzinfo=None)

    monkeypatch.setattr(at, "datetime", Clock)
    return Clock


def _donors(tmp_path, rows=DONORS):
    (tmp_path / "settled_results.json").write_text(json.dumps({"rows": rows}))


def _state(legs=None, *, stake=10.0, odds=ACCA_ODDS):
    legs = list(legs if legs is not None else [dict(FROZEN_LEG), dict(DORKING_LEG)])
    st = {"bank": 100.0, "base_pct": 10.0, "cycle_base": 100.0,
          "history": [], "events": [],
          "open_slips": [{"date": DAY, "staked_pct": stake, "accas": [
              {"odds": odds, "stake_pct": stake, "results": [None] * len(legs),
               "won": None, "legs": legs}]}]}
    at.record_freeze(st, DAY, FROZEN_AT)
    return st


def _settle(tmp_path, st, rows=(SURVIVING_ROW, DORKING_ROW), donors=DONORS):
    _donors(tmp_path, donors)
    facts = at.load_settled()
    archives = [rows] if isinstance(rows, dict) else list(rows)
    return at.settle_open_slips(st, facts, archives=archives)


# --- the root cause is two folds, not missing data -------------------------


def test_the_writer_and_the_reader_fold_a_town_suffix_differently():
    """The mechanism in one assertion: one side calls it one fixture, the
    other cannot name the row it left behind."""
    from daily import ledger_team_key
    from edgefactory.identity import source_team_key

    assert ledger_team_key("LEICESTER") == ledger_team_key("Leicester City")
    assert ledger_team_key("MANSFIELD") == ledger_team_key("Mansfield Town")

    assert source_team_key("LEICESTER") == source_team_key("Leicester City")
    assert source_team_key("MANSFIELD") != source_team_key("Mansfield Town")


def test_the_surviving_row_is_unreachable_from_the_frozen_leg():
    """No key the leg can compute equals the surviving row's index key."""
    leg_key = at.leg_lookup_keys(DAY, dict(FROZEN_LEG))
    row_key = at._folded_leg_key(DAY, SURVIVING_ROW["home"],
                                 SURVIVING_ROW["away"], SURVIVING_ROW["pick"])
    assert row_key not in leg_key


# --- the leg is graded anyway --------------------------------------------


def test_a_superseded_row_no_longer_orphans_the_leg(tmp_path):
    """The real slip: the acca settles as the WIN it was, not as a void."""
    st = _state()
    lines = _settle(tmp_path, st)

    assert st["open_slips"] == [], f"leg still orphaned: {lines}"
    booked = st["history"][-1]["accas"][0]
    assert booked["won"] is True
    assert [leg["result"] for leg in booked["legs"]] == ["win", "win"]
    # stake 10% at the card's 2.22 returns 22.2%: the bank gains the 12.2%
    # profit the stall had been withholding.
    assert st["bank"] == pytest.approx(100.0 + 10.0 * (round(ACCA_ODDS, 2) - 1.0))


def test_the_grade_names_the_fixture_and_the_reason(tmp_path, capsys):
    """A grade without its row is a settlement event, never a silent one."""
    st = _state()
    lines = _settle(tmp_path, st)

    assert at.IDENTITY_GRADES == [{"date": DAY,
                                   "match": "LEICESTER vs MANSFIELD",
                                   "result": "win"}]
    graded = [line for line in lines if line.startswith("graded ")]
    assert len(graded) == 1
    assert "LEICESTER vs MANSFIELD" in graded[0]
    assert "without an archive row" in graded[0]
    assert "superseded" in graded[0]
    assert "settlement_identity_graded=1" in capsys.readouterr().err


def test_the_counter_is_printed_on_a_run_that_graded_nothing(tmp_path, capsys):
    """Zero-included, like every settlement run scalar."""
    at.settle_open_slips({"bank": 100.0, "base_pct": 10.0, "cycle_base": 100.0,
                          "history": [], "events": [], "open_slips": []},
                         {}, archives=[], entries_by_date={})
    assert "settlement_identity_graded=0" in capsys.readouterr().err


def test_a_resolvable_row_still_uses_the_row(tmp_path):
    """The control: the identity path is a rescue, not the normal path."""
    st = _state()
    short_row = {"date": DAY, "home": "LEICESTER", "away": "MANSFIELD",
                 "pick": "HOME"}
    lines = _settle(tmp_path, st, rows=(short_row, DORKING_ROW))

    assert at.IDENTITY_GRADES == []
    assert st["open_slips"] == []
    assert any(line.startswith("settled ") for line in lines)
    assert not any(line.startswith("graded ") for line in lines)


# --- every fail-closed rule still holds ----------------------------------


@pytest.mark.parametrize("offset,expires", [
    (timedelta(days=5) - timedelta(seconds=1), False),
    (timedelta(days=5), True),
])
def test_a_fixture_with_no_result_still_holds_to_the_void_horizon(
        tmp_path, _clock, offset, expires):
    """No donor row means not known yet -- the timer is untouched."""
    _clock.instant = datetime(2026, 11, 28, tzinfo=at.TZ) + offset
    st = _state()
    _settle(tmp_path, st, donors=[])

    if expires:
        assert st["open_slips"] == []
        booked = st["history"][-1]["accas"][0]
        assert [leg["result"] for leg in booked["legs"]] == ["void", "void"]
        assert st["bank"] == pytest.approx(100.0)
    else:
        assert st["open_slips"][0]["accas"][0]["results"] == [None, None]
        assert st["history"] == []


def test_donor_spellings_that_disagree_hold_as_a_conflict(tmp_path):
    """Identity grading is not a licence to first-win a spelling."""
    st = _state()
    disagreeing = [DONORS[0],
                   {"date": DAY, "home": "Leicester City",
                    "away": "Mansfield Town", "hs": 0, "gs": 1,
                    "outcome": "away"},
                   DONORS[2]]
    lines = _settle(tmp_path, st, donors=disagreeing)

    assert st["history"] == []
    assert st["open_slips"][0]["accas"][0]["results"] == ["conflict", "win"]
    assert at.IDENTITY_GRADES == []
    assert any("conflict" in line and "held" in line for line in lines)


def test_a_market_leg_is_never_graded_from_a_1x2_identity(tmp_path):
    """A market leg's bet is the market; the 1x2 outcome is not its result.

    Leicester 1-0 Mansfield is a HOME result, so a 1x2 leak would book this
    Over-2.5 leg as a WIN. It must grade from the score instead: 1 goal is
    under 2.5, so the leg loses -- and the identity path must stay out of it.
    """
    market_leg = {"match": "LEICESTER vs MANSFIELD", "pick": "over",
                  "market": "match_over_25", "odds": 1.53, "result": None,
                  "fixture_key": [DAY, "LEICESTER", "MANSFIELD"]}
    st = _state([market_leg])
    _settle(tmp_path, st)

    assert at.IDENTITY_GRADES == []
    booked = st["history"][-1]["accas"][0]
    assert [leg["result"] for leg in booked["legs"]] == ["loss"]


# --- 2026-12-25: every key space misses, the donors agree ------------------
#
# The 2026-12-26 run held the frozen 2026-12-25 acca @2.26 open:
#
#     MS Kafr Qasim vs Maccabi Petah Tikva   AWAY @1.53
#     Stade Tunisien vs JS Omrane            HOME @1.48
#
# Both results were in settled_results.json from the start (Kafr Qasim
# 1-3 Maccabi Petah Ti; Stade Tunisien 1-0 Js Omrane -- two wins). The
# Tunisien leg graded; the Kafr Qasim leg did not: the exact tiers
# compare width-limited keys ('MS' eats the nine-character budget,
# 'mskafrqas' vs donor 'kafrqasim') and the fuzzy fallback needs a
# SequenceMatcher ratio of 0.8 on both sides (0.778 / 0.783 here). With
# no archive row for the day either, the identity path was the only
# route and it returned None -- a winning acca five days from voiding.

DAY25 = "2026-12-25"
DONORS25 = [
    {"date": DAY25, "home": "Kafr Qasim", "away": "Maccabi Petah Ti",
     "hs": 1, "gs": 3, "outcome": "away"},
    {"date": DAY25, "home": "Stade Tunisien", "away": "Js Omrane",
     "hs": 1, "gs": 0, "outcome": "home"},
]
LEG25_KAFR = {"match": "MS Kafr Qasim vs Maccabi Petah Tikva", "pick": "AWAY",
              "prob": 0.83, "odds": 1.53, "result": None, "market": "1x2",
              "fixture_key": [DAY25, "MS Kafr Qasim", "Maccabi Petah Tikva"]}
LEG25_TUNIS = {"match": "Stade Tunisien vs JS Omrane", "pick": "HOME",
               "prob": 0.611, "odds": 1.48, "result": None, "market": "1x2",
               "fixture_key": [DAY25, "Stade Tunisien", "JS Omrane"]}
ODDS25 = round(1.53 * 1.48, 2)
FROZEN25_AT = datetime(2026, 12, 25, 9, 30, tzinfo=at.TZ)
ROW25_KAFR = {"date": DAY25, "home": "MS Kafr Qasim",
              "away": "Maccabi Petah Tikva", "pick": "AWAY", "market": "1x2"}


def _state25(legs=None, *, stake=10.0):
    legs = list(legs if legs is not None else [dict(LEG25_KAFR), dict(LEG25_TUNIS)])
    st = {"bank": 100.0, "base_pct": 10.0, "cycle_base": 100.0,
          "history": [], "events": [],
          "open_slips": [{"date": DAY25, "staked_pct": stake, "accas": [
              {"odds": ODDS25, "stake_pct": stake, "results": [None] * len(legs),
               "won": None, "legs": legs}]}]}
    at.record_freeze(st, DAY25, FROZEN25_AT)
    return st


def test_the_2026_12_25_leg_the_key_spaces_miss_still_settles(tmp_path, _clock):
    """The real slip: settled as the WIN it was, bank moved, not voided."""
    _clock.instant = datetime(2026, 12, 26, 12, tzinfo=at.TZ)
    _donors(tmp_path, DONORS25)
    facts = at.load_settled()
    # the mechanism pin: exact tiers and the fuzzy fallback both miss
    assert at.pick_result(dict(ROW25_KAFR), facts) is None

    st = _state25()
    lines = at.settle_open_slips(st, facts, archives=[])

    assert st["open_slips"] == [], f"leg still stranded: {lines}"
    booked = st["history"][-1]["accas"][0]
    assert booked["won"] is True
    assert [leg["result"] for leg in booked["legs"]] == ["win", "win"]
    assert st["bank"] == pytest.approx(100.0 + 10.0 * (ODDS25 - 1.0))
    assert any("MS Kafr Qasim vs Maccabi Petah Tikva" in line
               and line.startswith("graded ") for line in lines)


def test_the_same_club_tier_holds_when_donor_spellings_disagree():
    """Same-club grading is not first-winner: disagreement holds."""
    entries = {DAY25: [
        {"home": "Kafr Qasim", "away": "Maccabi Petah Ti", "outcome": "away"},
        {"home": "MS Kafr Qasim", "away": "Maccabi Petah Tikva",
         "outcome": "home"},
    ]}
    assert at._same_club_leg_result(DAY25, dict(ROW25_KAFR), entries) == "conflict"


@pytest.mark.parametrize("home", ["Kafr Qasim U21", "Kafr Qasim W"])
def test_the_same_club_tier_never_grades_a_squad_side_from_the_senior_row(home):
    """markers_conflict inside _same_club_names refuses the crossover."""
    entries = {DAY25: [
        {"home": "Kafr Qasim", "away": "Maccabi Petah Ti", "outcome": "away"},
    ]}
    row = {**ROW25_KAFR, "home": home}
    assert at._same_club_leg_result(DAY25, row, entries) is None


def test_the_same_club_tier_needs_both_sides_and_grades_a_loss_as_a_loss():
    """One matching club is a neighbour fixture, not this bet."""
    entries = {DAY25: [
        {"home": "Kafr Qasim", "away": "Hapoel Afula", "outcome": "home"},
    ]}
    assert at._same_club_leg_result(DAY25, dict(ROW25_KAFR), entries) is None

    agreeing = {DAY25: [
        {"home": "Kafr Qasim", "away": "Maccabi Petah Ti", "outcome": "away"},
    ]}
    away_row = dict(ROW25_KAFR)
    home_row = {**ROW25_KAFR, "pick": "HOME"}
    assert at._same_club_leg_result(DAY25, away_row, agreeing) == "win"
    assert at._same_club_leg_result(DAY25, home_row, agreeing) == "loss"
