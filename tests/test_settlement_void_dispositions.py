"""A published terminal status settles a leg; the void timer is not the only way.

2026-11-29, acca @2.12:

    Septemvri Sofia vs Levski Sofia      AWAY @1.32
    BRANN vs KRISTIANSUND                HOME @1.60   -> won 2-0

The Bulgarian fixture was **postponed** (Sofascore event 16298648, Parva Liga
round 16, scheduled 30/11/2026 10:00 at Dragalevtsi Stadium, status
"Postponed"). No donor on any date carries a score for it, and none ever will
for that date, yet the engine only knew two answers: a score, or five days of
waiting. The stake stayed committed over a fact the sources had already
published.

``Config/verified_event_dispositions.json`` exists for exactly this evidence
("Operator-supplied Sofascore event page marked Postponed") and
``export_settled_results.py`` exports donor status columns into
``settled_results.json['dispositions']``. Both feed the audit's void
accounting. Neither reached the auto-ticket grader: the dispositions were not
even read (only hashed, as a cache-key input).

The grader now treats positive terminal no-score evidence (POSTPONED /
CANCELLED / ABANDONED) as a decided outcome for that fixture's date: the leg
is void, and the acca settles on its surviving legs. Guards:

* a same-date SCORE always wins - a stale status never overrides a result;
* identity is the deterministic club test on both sides and the fixture's own
  day, so a postponed match cannot void a neighbour sharing a key fragment;
* nothing is voided without positive terminal evidence - a missing row still
  ages to the void horizon exactly as before.
"""
from __future__ import annotations

import json
import sys
from datetime import datetime
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "src"))

import auto_tickets as at  # noqa: E402

DAY = "2026-11-29"
POSTPONED_LEG = {"match": "Septemvri Sofia vs Levski Sofia", "pick": "AWAY",
                 "prob": 0.75, "odds": 1.3226, "result": None, "market": "1x2",
                 "fixture_key": [DAY, "Septemvri Sofia", "Levski Sofia"]}
WINNING_LEG = {"match": "BRANN vs KRISTIANSUND", "pick": "HOME",
               "prob": 0.62, "odds": 1.6, "result": None, "market": "1x2",
               "fixture_key": [DAY, "BRANN", "KRISTIANSUND"]}
FROZEN_AT = datetime(2026, 11, 29, 9, 42, tzinfo=at.TZ)
BRANN_DONOR = {"date": DAY, "home": "Brann", "away": "Kristiansund",
               "hs": 2, "gs": 0, "outcome": "home"}
VERIFIED_DISPOSITION = {"date": DAY, "home": "Septemvri Sofia",
                        "away": "Levski Sofia", "disposition": "POSTPONED",
                        "source": "verified_disposition",
                        "verified_at": "2026-11-30",
                        "evidence": "Sofascore event 16298648 marked Postponed"}


@pytest.fixture(autouse=True)
def _sandbox(tmp_path, monkeypatch):
    monkeypatch.setattr(at, "STATE_FILE", tmp_path / "state.json")
    # Same layout as the repo, so `root=`-scoped loaders and the module
    # globals agree: <tmp>/Config/... and <tmp>/localdata/...
    (tmp_path / "localdata").mkdir(parents=True, exist_ok=True)
    (tmp_path / "Config").mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(at, "LOCALDATA", tmp_path / "localdata")
    monkeypatch.setattr(at, "BUCKET_PNL_FILE", tmp_path / "bucket_pnl.json")
    at.IDENTITY_GRADES.clear()
    yield
    at.IDENTITY_GRADES.clear()


@pytest.fixture(autouse=True)
def _clock(monkeypatch):
    """The day after the slip, long before the 5-day void horizon."""
    class Clock(datetime):
        instant = datetime(2026, 11, 30, 12, tzinfo=at.TZ)

        @classmethod
        def now(cls, tz=None):
            return cls.instant.astimezone(tz) if tz else cls.instant.replace(tzinfo=None)

    monkeypatch.setattr(at, "datetime", Clock)
    return Clock


def _write_json(path: Path, payload) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload))


def _verified(tmp_path, rows) -> list[dict]:
    _write_json(tmp_path / "Config" / "verified_event_dispositions.json", {"rows": rows})
    return at.load_event_dispositions(root=tmp_path)


def _donors(tmp_path, rows, dispositions=None) -> None:
    _write_json(tmp_path / "localdata" / "settled_results.json",
                {"rows": rows, "dispositions": dispositions or []})


def _state(legs=None, *, stake=11.5169, odds=2.12):
    legs = list(legs if legs is not None else [dict(POSTPONED_LEG), dict(WINNING_LEG)])
    st = {"bank": 100.0, "base_pct": 10.0, "cycle_base": 100.0,
          "history": [], "events": [],
          "open_slips": [{"date": DAY, "staked_pct": stake, "accas": [
              {"odds": odds, "stake_pct": stake, "results": [None] * len(legs),
               "won": None, "legs": legs}]}]}
    at.record_freeze(st, DAY, FROZEN_AT)
    return st


def _settle(tmp_path, st, dispositions):
    return at.settle_open_slips(st, at.load_settled(), archives=[],
                                entries_by_date=at.load_settled_entries(),
                                dispositions=dispositions)


# --- the published postponement settles the day ---------------------------


def test_a_postponed_fixture_voids_its_leg_immediately(tmp_path):
    """Not five days later: the fixture will never produce a score."""
    _donors(tmp_path, [BRANN_DONOR])
    st = _state()
    dispositions = _verified(tmp_path, [VERIFIED_DISPOSITION])
    _settle(tmp_path, st, dispositions)

    assert st["open_slips"] == [], "the slip waited out a published postponement"
    booked = st["history"][-1]["accas"][0]
    assert [leg["result"] for leg in booked["legs"]] == ["void", "win"]
    assert booked["won"] is True
    # The void leg drops out of the price, book-style: the stake rides at 1.60.
    assert booked["odds"] == pytest.approx(1.6)
    assert st["bank"] == pytest.approx(100.0 + 11.5169 * 0.6)


def test_the_void_is_journaled_with_its_source(tmp_path, capsys):
    _donors(tmp_path, [BRANN_DONOR])
    st = _state()
    lines = _settle(tmp_path, st, _verified(tmp_path, [VERIFIED_DISPOSITION]))

    voided = [line for line in lines if line.startswith("voided ")]
    assert len(voided) == 1
    assert "Septemvri Sofia vs Levski Sofia" in voided[0]
    assert "POSTPONED" in voided[0]
    assert "verified_disposition" in voided[0]
    assert "settlement_void_disposition=1" in capsys.readouterr().err


def test_the_counter_is_zero_included(tmp_path, capsys):
    _donors(tmp_path, [BRANN_DONOR])
    at.settle_open_slips({"bank": 100.0, "base_pct": 10.0, "cycle_base": 100.0,
                          "history": [], "events": [], "open_slips": []},
                         {}, archives=[], entries_by_date={}, dispositions=[])
    assert "settlement_void_disposition=0" in capsys.readouterr().err


# --- guards: a score wins, a neighbour is never voided --------------------


def test_a_same_date_score_beats_a_stale_disposition(tmp_path):
    """A source that still says POSTPONED cannot erase a real result."""
    _donors(tmp_path, [BRANN_DONOR,
                       {"date": DAY, "home": "Septemvri Sofia",
                        "away": "Levski Sofia", "hs": 0, "gs": 2,
                        "outcome": "away"}])
    st = _state()
    lines = _settle(tmp_path, st, _verified(tmp_path, [VERIFIED_DISPOSITION]))

    assert not any(line.startswith("voided ") for line in lines)
    booked = st["history"][-1]["accas"][0]
    assert [leg["result"] for leg in booked["legs"]] == ["win", "win"]


def test_a_disposition_for_another_fixture_never_voids(tmp_path):
    """Same date, different clubs: the leg keeps waiting for its own result."""
    _donors(tmp_path, [BRANN_DONOR])
    st = _state()
    other = dict(VERIFIED_DISPOSITION, away="CSKA 1948 Sofia")
    _settle(tmp_path, st, _verified(tmp_path, [other]))

    assert st["open_slips"][0]["accas"][0]["results"] == [None, "win"]
    assert st["history"] == []


def test_a_disposition_on_another_date_never_voids(tmp_path):
    _donors(tmp_path, [BRANN_DONOR])
    st = _state()
    other = dict(VERIFIED_DISPOSITION, date="2026-11-28")
    _settle(tmp_path, st, _verified(tmp_path, [other]))

    assert st["open_slips"][0]["accas"][0]["results"] == [None, "win"]


# --- the exported donor statuses count too --------------------------------


def test_source_dispositions_from_the_export_are_used(tmp_path):
    """The same evidence the audit already voids on, from the donor export."""
    _donors(tmp_path, [BRANN_DONOR], dispositions=[
        {"date": DAY, "home": "Septemvri Sofia", "away": "Levski Sofia",
         "disposition": "POSTPONED", "src": "source_status:scoutingstats"}])
    st = _state()
    dispositions = at.load_event_dispositions(root=tmp_path)
    at.settle_open_slips(st, at.load_settled(), archives=[],
                         entries_by_date=at.load_settled_entries(),
                         dispositions=dispositions)

    booked = st["history"][-1]["accas"][0]
    assert [leg["result"] for leg in booked["legs"]] == ["void", "win"]


def test_non_terminal_statuses_are_not_voids(tmp_path):
    """Scheduled / live / blank is not proof that a fixture was called off."""
    _donors(tmp_path, [BRANN_DONOR])
    st = _state()
    for status in ("Scheduled", "Live", "", "NS"):
        _write_json(tmp_path / "Config" / "verified_event_dispositions.json",
                    {"rows": [dict(VERIFIED_DISPOSITION, disposition=status)]})
        assert at.load_event_dispositions(root=tmp_path) == []
    assert st["open_slips"], "state untouched"
