#!/usr/bin/env python3
"""Bounded OddsPapi price capture for the market legs (Addendum 27.7).

Operator override 2026-08-05 authorizes OddsPapi as a real price source for
markets the other feeds do not price (team totals, double chance, totals
lines, btts, 1x2). This script performs BOUNDED, read-only capture of OddsPapi
odds into the unified capture schema:

    localdata/oddspapi_odds_YYYY-MM.csv.gz

Safety rails (operator-approved):
- MONTHLY BUDGET: OddsPapi's free plan is 250 requests a month per key. Every
  HTTP attempt (board, /markets, /odds) is charged to the day it was spent,
  and each day may spend an even share of what is left in the month
    (see FREE_REQUESTS_PER_KEY_MONTH). Slate fixtures are priced first; the
    budget, not a fixed fixture count, is the real limit. --max-fixtures is a
    ceiling only. Before the day's slate is readable, non-slate coverage is
    capped so it cannot spend the afternoon slate's budget; once readable,
    the full cost of every later-window slate fixture is reserved.
- FLAG-GATED: daily.py invokes this only when
  EDGE_FACTORY_ODDSPAPI_PRICES=1. It follows the non-ticketable candidate
  build and can be used only by the final timestamp-qualified pricing pass,
  never as a rewrite of a ticketed card. Fail-soft: any error degrades to "no rows"
  and never raises into a caller.
- KEYS STAY LOCAL: ODDSPAPI_API_KEYS is read from .env; never printed,
  logged, committed, or placed in Actions.
- WALK-FORWARD ONLY: rows accumulate from activation forward; no backfill,
  no retrospective validation.
- No selection / source-weight / push change. This is a price source only.

Usage:
  PYTHONPATH=src python3 scripts/capture_oddspapi.py --date 2026-08-05 [--max-fixtures 200]
  PYTHONPATH=src python3 scripts/capture_oddspapi.py --self-test
"""
from __future__ import annotations

import argparse
import calendar
import csv
import gzip
import hashlib
import json
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from edgefactory.util import dated_artifact_path
from edgefactory.sources.oddspapi_odds import (
    EXPECTED_PARSE_SKIPS,
    SPORT_ID_SOCCER,
    _record_rate_limit,
    api_keys,
    fetch_fixtures,
    fetch_odds,
    last_markets_payload,
    load_market_type_map,
    market_catalog,
    market_catalog_entries,
    rate_limit_diagnostics,
    request_count,
    rows_from_odds_response,
)
from edgefactory.util import fold_ascii
from edgefactory.identity import squad_markers
import urllib.error

ROOT = Path(__file__).resolve().parent.parent
OUT_DIR = ROOT / "localdata"

# Row schema generation for this store.
#
#   (blank)/1  rows written before 2026-10-03. The parser that produced them
#              read the outcome name from ``name`` only — but the live /odds
#              payload carries it at ``players.0.playerName`` — and took the
#              participants from /odds, which does not supply them. Every such
#              row was emitted with blank home/away and the selection
#              defaulted to "home" because the empty name compared equal to
#              the empty home name. 414 of them are in
#              localdata/oddspapi_odds_2026-10.csv.gz.
#   2          identity comes from the /fixtures record, outcome names are
#              read from name|playerName, empty names are refused, mainLine
#              is honoured and provider stamps are kept.
#   3          outcome identity is resolved from the provider's documented
#              outcome ids (catalog outcome names / the 101/102/103 mapping)
#              with a fail-closed ambiguity check, and the row RETAINS the
#              provider's outcome key + market id for audit. Generation-2
#              rows did not run the ambiguity check and did not retain the
#              outcome key, so their evidence can no longer be verified from
#              the CSV - they are superseded (counted stale, never deleted).
#   4          rejects non-goal catalog families (including bookings totals)
#              and nonstandard early-payout settlement; preserves the provider
#              catalog market/fixture/sport identity and full-time semantics,
#              with contradictory identity/line evidence rejected. Generation 3 could mislabel
#              bookings as goals, so it is never supply for a new decision.
#
# Blank home/away is only the *symptom* of generation 1; the mislabelled
# selection is the defect. A reader that bypassed rows on blank participants
# alone would still trust a generation-1 row that happened to carry teams.
# Readers therefore gate on the generation, not on the symptom.
SCHEMA_VERSION = 4
# Max pre-kickoff capture age in hours. Rows captured outside
# [kickoff - CAPTURE_WINDOW_H, kickoff] never price a settled pick. This is
# the writer's own knob: no downstream consumer reads it, so the bound lives
# here.
CAPTURE_WINDOW_H = 6
# The day's slate is only knowable once picks_today writes it (mid-morning
# SAST); the night and morning runs cannot see it. Until it is readable,
# non-slate coverage may spend at most this share of the day's allowance and
# the rest is HELD for the slate windows that open in the afternoon. Without
# that hold (the 2026-12 pattern) the night/morning runs consumed 24/24
# requests on non-slate fixtures and every slate row landed at matched=0.
PRE_SLATE_COVERAGE_DIVISOR = 3
PRE_SLATE_COVERAGE_MIN = 4
# Beyond the raw future odds cost, later runs still owe the slate its board
# and catalog reads; keep this much extra under the non-slate floor only.
SLATE_RUN_HEADROOM = 2

COLUMNS = ["source", "source_type", "sport", "date", "kickoff", "league",
           "home", "away", "market", "selection", "odds", "bookmaker",
           "captured_at", "published_at", "provider_changed_at",
           "outcome_key", "bookmaker_market_id",
           "provider_market_id", "provider_market_name", "provider_market_type", "provider_period", "provider_fixture_id", "provider_sport_id",
           "schema_version"]


def _out_path(day: str) -> Path:
    return OUT_DIR / f"oddspapi_odds_{day[:7]}.csv.gz"


def _census_path(day: str) -> Path:
    return OUT_DIR / f"oddspapi_market_census_{day[:7]}.json"


_STAMP_COLS = ("captured_at", "published_at", "provider_changed_at")

# Team-name normalisation for slate prioritisation: same standard as the
# coverage probe (fold_ascii + club-noise tokens), so an EXACT normalized
# pair match - never a fuzzy one - promotes a fixture.
_CLUB_NOISE = {"fc", "cf", "sc", "ac", "as", "pfc", "ofc", "gnk", "fk", "afc",
               "club", "the", "if", "bk", "sk", "ff", "u19", "u21", "ii"}


def _team_key(value: object) -> str:
    tokens = [t for t in str(fold_ascii(value)).lower().split() if t]
    meaningful = [t for t in tokens if t not in _CLUB_NOISE]
    return " ".join(meaningful or tokens)


def _fixture_pair(fixture: dict) -> tuple[str, str]:
    home = fixture.get("participant1Name") or fixture.get("home") or ""
    away = fixture.get("participant2Name") or fixture.get("away") or ""
    return _team_key(home), _team_key(away)


def _pick_confidence(pick: dict) -> tuple[float, float]:
    """Sort key for slate-first capture: highest pick confidence first."""
    try:
        avg_p = float(pick.get("avg_p") or 0.0)
    except (TypeError, ValueError):
        avg_p = 0.0
    try:
        w_score = float(pick.get("w_score") or 0.0)
    except (TypeError, ValueError):
        w_score = 0.0
    return avg_p, w_score


def _slate_paths(day: str) -> tuple[Path, ...]:
    """Same-day slate candidates in preference order.

    ``picks_today.json`` is the normal two-pass handoff.  On a standalone first
    run it can still contain yesterday's slate; fall back to the same-day
    archive that the candidate pass writes before capture.  Both are exact
    local artefacts — no provider search and no fuzzy expansion.
    """
    d = str(day)[:10]
    return (OUT_DIR / "picks_today.json", dated_artifact_path(OUT_DIR, f"picks_{d}.json"))


def _load_slate_picks(day: str) -> list[dict]:
    """Return the first readable same-day slate in handoff/archive order."""
    day10 = str(day)[:10]
    for path in _slate_paths(day10):
        try:
            raw = json.loads(path.read_text())
        except (OSError, ValueError, TypeError):
            continue
        picks = raw if isinstance(raw, list) else (
            raw.get("picks") if isinstance(raw, dict) else None)
        if not isinstance(picks, list):
            continue
        same_day = [
            p for p in picks
            if isinstance(p, dict)
            and str(p.get("date") or "")[:10] == day10
        ]
        if same_day:
            return same_day
    return []


def _ranked_slate_picks(day: str) -> list[dict]:
    return sorted(
        _load_slate_picks(day),
        key=lambda pick: (
            -_pick_confidence(pick)[0], -_pick_confidence(pick)[1],
            str(pick.get("home") or ""), str(pick.get("away") or ""),
        ),
    )


def _load_slate_pairs(day: str) -> dict[tuple[str, str], tuple[int, tuple[float, float]]]:
    """Normalized fixture pairs on the day's slate, ranked by confidence.

    Returns ``pair -> (rank, confidence)``. The first readable same-day slate
    wins; if ``picks_today.json`` exists but contains only another day's rows,
    the same-day archive is tried next. Matching is exact on normalized team
    tokens (plus orientation-independent fixture intent), never fuzzy.
    """
    pairs: dict[tuple[str, str], tuple[int, tuple[float, float]]] = {}
    for rank, pick in enumerate(_ranked_slate_picks(day)):
        home, away = _team_key(pick.get("home")), _team_key(pick.get("away"))
        if not (home and away):
            continue
        confidence = _pick_confidence(pick)
        # One request prices the fixture; provider orientation can differ, so
        # both exact normalized orientations are attempt-prioritisation keys.
        # The later price join remains side/orientation guarded.
        pairs.setdefault((home, away), (rank, confidence))
        pairs.setdefault((away, home), (rank, confidence))
    return pairs


def _canonical_pair(home: object, away: object) -> tuple[str, str]:
    h, a = _team_key(home), _team_key(away)
    return tuple(sorted((h, a)))


def _slate_overlap_diagnostic(fixtures: list[dict], day: str) -> dict:
    """Secret-free receipt fields explaining slate/provider overlap.

    This does not loosen the prioritisation join. It only records how many
    unique same-day slate fixtures had an exact normalized pair in the provider
    fixture list, plus compact unmatched names for the next repair pass.
    """
    provider_pairs = {
        _canonical_pair(fx.get("participant1Name") or fx.get("home"),
                        fx.get("participant2Name") or fx.get("away"))
        for fx in fixtures
    }
    provider_pairs.discard(("", ""))
    seen: set[tuple[str, str]] = set()
    slate_records: list[dict] = []
    for pick in _ranked_slate_picks(day):
        home = pick.get("home") or ""
        away = pick.get("away") or ""
        key = _canonical_pair(home, away)
        if "" in key or key in seen:
            continue
        seen.add(key)
        slate_records.append({
            "home": home,
            "away": away,
            "league": pick.get("league") or "",
            "normalized_pair": "|".join(key),
        })
    unmatched = [r for r in slate_records if tuple(r["normalized_pair"].split("|", 1)) not in provider_pairs]
    return {
        "slate_match_mode": "exact_normalized_pair",
        "slate_candidate_fixtures": len(slate_records),
        "slate_provider_overlap_fixtures": len(slate_records) - len(unmatched),
        "slate_unmatched_fixtures": unmatched[:50],
    }

def _prioritise_slate_fixtures(fixtures: list[dict], day: str) -> tuple[list[dict], int]:
    """Put fixtures the day's slate actually covers first.

    Slate fixtures are ordered by pick confidence before provider-order
    leftovers.  Unmatched fixtures are NOT dropped - market coverage keeps
    whatever budget remains after picked fixtures.
    """
    try:
        slate = _load_slate_pairs(day)
    except Exception:  # noqa: BLE001 - prioritisation must never break capture
        return fixtures, 0
    if not slate:
        return fixtures, 0
    indexed = list(enumerate(fixtures))
    prioritised = [item for item in indexed if _fixture_pair(item[1]) in slate]
    if not prioritised:
        return fixtures, 0
    prioritised.sort(key=lambda item: (slate[_fixture_pair(item[1])][0], item[0]))
    rest = [item for item in indexed if _fixture_pair(item[1]) not in slate]
    return [fx for _idx, fx in prioritised + rest], len(prioritised)


def _receipt_path(day: str) -> Path:
    return dated_artifact_path(OUT_DIR, f"oddspapi_capture_{str(day)[:10]}.json")


# Capture state survives between runs. The receipt is rewritten every run, so
# it cannot say which fixtures were already captured; this file can.
#   boards:   day -> {fetched_at, fixtures}   (the fixtures board, cached)
#   captured: fixture_id -> {captured_at, day} (one snapshot per fixture)
BOARD_REFRESH_H = CAPTURE_WINDOW_H  # the board is re-read at most once per window


def _state_path() -> Path:
    # Resolved at call time so tests that redirect OUT_DIR never touch localdata.
    return OUT_DIR / "oddspapi_fixture_state.json"


def _load_state() -> dict:
    try:
        data = json.loads(_state_path().read_text())
        if isinstance(data, dict):
            data.setdefault("boards", {})
            data.setdefault("captured", {})
            return data
    except Exception:  # noqa: BLE001 - a missing or corrupt state starts clean
        pass
    return {"boards": {}, "captured": {}}


def _save_state(state: dict, now: datetime) -> None:
    # Keep the file small: drop boards and captures older than two days,
    # measured from the run's own clock.
    cutoff = (now - timedelta(days=2)).date().isoformat()
    state["boards"] = {d: v for d, v in state.get("boards", {}).items() if d >= cutoff}
    state["captured"] = {f: v for f, v in state.get("captured", {}).items()
                         if str(v.get("day", "")) >= cutoff}
    # Budget usage must cover the whole month, so keep from the 1st of last month.
    today = _spend_day(now)
    prev_first = (date.fromisoformat(today).replace(day=1) - timedelta(days=1)).replace(day=1)
    state["usage"] = {d: v for d, v in state.get("usage", {}).items()
                      if str(d) >= prev_first.isoformat()}
    path = _state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(state, indent=2, sort_keys=True))
    tmp.replace(path)


# OddsPapi's free plan: 250 requests a month per key (vendor-stated, Oct 2026).
# The month's budget is the key count times this figure, shared evenly over the
# days left in the month, so one heavy weekend cannot spend the whole month.
FREE_REQUESTS_PER_KEY_MONTH = 250
# South Africa keeps SAST (UTC+2) all year round, so a fixed offset is exact.
SPEND_UTC_OFFSET_H = 2
# Ceiling on fixtures per run. The budget is the real limit, not this number.
MAX_FIXTURES_CEILING = 200


def _spend_day(now: datetime) -> str:
    """The SAST calendar day a provider call is charged to."""
    return (now + timedelta(hours=SPEND_UTC_OFFSET_H)).date().isoformat()


def _budget_remaining(state: dict, now: datetime, n_keys: int) -> int:
    """Requests still allowed today: this month's budget, less what the
    earlier days spent, spread evenly over today and the days left, less what
    today has already spent."""
    today = _spend_day(now)
    usage = state.get("usage", {})
    month = today[:7]
    used_month = sum(int(n) for d, n in usage.items() if str(d)[:7] == month)
    used_today = int(usage.get(today, 0))
    used_before_today = used_month - used_today
    budget = max(0, n_keys) * FREE_REQUESTS_PER_KEY_MONTH
    year, mon = int(today[:4]), int(today[5:7])
    days_left = calendar.monthrange(year, mon)[1] - int(today[8:10]) + 1
    allowance = max(0, budget - used_before_today) // days_left
    return max(0, allowance - used_today)


def _budget_stats(state: dict, now: datetime, n_keys: int) -> dict:
    today = _spend_day(now)
    usage = state.get("usage", {})
    used_month = sum(int(n) for d, n in usage.items() if str(d)[:7] == today[:7])
    return {"day": today, "keys": n_keys,
            "month_budget": n_keys * FREE_REQUESTS_PER_KEY_MONTH,
            "month_spent": used_month,
            "spent_today": int(usage.get(today, 0)),
            "remaining_today": _budget_remaining(state, now, n_keys)}


def _spend(state: dict, now: datetime, mark: int, stats: dict) -> int:
    """Charge every HTTP attempt since `mark` to today. Returns the new mark."""
    current = request_count()
    if current > mark:
        usage = state.setdefault("usage", {})
        today = _spend_day(now)
        usage[today] = int(usage.get(today, 0)) + (current - mark)
    stats["budget"] = _budget_stats(state, now, int(stats.get("keys") or 0))
    return current


def _markets_cache_path(spend_day: str) -> Path:
    return OUT_DIR / f"oddspapi_markets_{spend_day}.json.gz"


def _read_markets_cache(spend_day: str) -> object:
    """Today's /markets payload, or None. Compressed: the catalog is ~33k
    entries, about 450 KB gzipped against many MB as plain JSON."""
    try:
        with gzip.open(_markets_cache_path(spend_day), "rt", encoding="utf-8") as fh:
            payload = json.load(fh)
        return payload if payload else None
    except Exception:  # noqa: BLE001 - a missing or corrupt cache is a miss
        return None


def _write_markets_cache(spend_day: str, payload: object) -> None:
    """Store today's payload and drop older ones, so the cache stays one file."""
    try:
        path = _markets_cache_path(spend_day)
        path.parent.mkdir(parents=True, exist_ok=True)
        for old in OUT_DIR.glob("oddspapi_markets_*.json.gz"):
            if old != path:
                old.unlink(missing_ok=True)
        tmp = path.with_suffix(".tmp")
        with gzip.open(tmp, "wt", encoding="utf-8") as fh:
            json.dump(payload, fh)
        tmp.replace(path)
    except Exception:  # noqa: BLE001 - the cache is an optimisation only
        pass


def _parse_utc(value: object) -> datetime | None:
    from edgefactory.odds_normalization import parse_zoned_timestamp
    return parse_zoned_timestamp(value)  # never invent UTC for an unzoned clock


def _board_entry(fixture: dict) -> dict:
    """The fields the capture needs, kept small for the state file."""
    return {
        "fixtureId": str(fixture.get("fixtureId") or fixture.get("id") or ""),
        "startTime": fixture.get("startTime") or "",
        "participant1Name": fixture.get("participant1Name") or fixture.get("home") or "",
        "participant2Name": fixture.get("participant2Name") or fixture.get("away") or "",
        **{k: fixture[k] for k in ("sportId", "statusId") if k in fixture},
    }


def _board_stale(state: dict, day: str, now: datetime) -> bool:
    board = state.get("boards", {}).get(day)
    if not board:
        return True
    fetched = _parse_utc(board.get("fetched_at"))
    return fetched is None or (now - fetched) >= timedelta(hours=BOARD_REFRESH_H)


def _pending_fixtures(fixtures: list[dict], state: dict, now: datetime) -> list[dict]:
    """Fixtures whose one snapshot is still due: inside the window before
    kickoff, not yet captured, and not yet started."""
    out = []
    for fx in fixtures:
        if ((fx.get("sportId") is not None and str(fx["sportId"]) != str(SPORT_ID_SOCCER))
                or (fx.get("statusId") is not None and str(fx["statusId"]) != "0")):
            continue
        fid = str(fx.get("fixtureId") or fx.get("id") or "")
        start = _parse_utc(fx.get("startTime"))
        if not fid or start is None:
            continue
        if fid in state.get("captured", {}):
            continue
        if start - timedelta(hours=CAPTURE_WINDOW_H) <= now < start:
            out.append(fx)
    return out


def _fixture_receipt(fixture: dict) -> dict:
    return {
        "fixture_id": str(fixture.get("fixtureId") or fixture.get("id") or ""),
        "home": fixture.get("participant1Name") or fixture.get("home") or "",
        "away": fixture.get("participant2Name") or fixture.get("away") or "",
    }


def _write_receipt(day: str, stats: dict) -> None:
    payload = {
        "schema": 1,
        "source": "oddspapi_odds",
        "date": str(day)[:10],
        "captured_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        **stats,
    }
    # Keep the receipt compact and secret-free. It records fixture names/ids and
    # counters only; no URLs, headers, or API keys.
    path = _receipt_path(day)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2, sort_keys=True, default=str))
    tmp.replace(path)


def _classify_parse_skips(parse_skips: dict) -> dict:
    """Split per-reason skip counts into expected provider behaviour and
    everything else (defects / coverage loss). `outcome_inactive` and
    `market_inactive` are documented provider state flags - a suspended
    quote is not a price and skipping it is correct, so it is reported as
    expected, not as loss."""
    expected: dict[str, int] = {}
    loss: dict[str, int] = {}
    for reason, count in sorted(parse_skips.items()):
        if str(reason) in EXPECTED_PARSE_SKIPS:
            expected[str(reason)] = int(count)
        else:
            loss[str(reason)] = int(count)
    return {"expected": expected, "loss_or_diagnosis": loss}


def _persist_vocabulary_snapshot(day: str, catalog_entries: dict) -> str:
    """Persist the provider's served market vocabulary for source_health.

    ``localdata/source_health/odds_vocabulary/<day>+oddspapi.json.gz`` holds
    served catalog fields normalized to id -> name / marketType / period /
    handicap / playerProp / outcomes / sportId (when supplied). This is a
    field projection, NOT the complete native HTTP body. A future classification
    change is rebuilt from captured evidence, never from guesswork. Content
    -deduped: when the served vocabulary is byte-identical to the newest
    existing snapshot, no new file is written ("unchanged"), so an idle
    catalog does not bloat the store. Provider data only - never
    credentials, never request URLs.
    """
    if not catalog_entries:
        return "absent"
    vdir = OUT_DIR / "source_health" / "odds_vocabulary"
    vdir.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256(
        json.dumps(catalog_entries, sort_keys=True).encode("utf-8")
    ).hexdigest()
    for path in _vocabulary_snapshots(vdir):
        try:
            previous = _read_vocabulary_snapshot(path)
        except (OSError, ValueError):
            continue
        if previous.get("digest") == digest:
            return "unchanged"
    payload = {
        "schema": 1,
        "source": "oddspapi",
        "day": str(day)[:10],
        "captured_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "digest": digest,
        "catalog_size": len(catalog_entries),
        "markets": dict(sorted(catalog_entries.items())),
    }
    # Compressed: the catalog is ~33k entries, ~450 KB gzipped against 8.7 MB
    # as plain JSON. mtime=0 keeps the file bytes reproducible.
    path = vdir / f"{str(day)[:10]}+oddspapi.json.gz"
    tmp = vdir / f"{path.name}.tmp"
    with open(tmp, "wb") as raw, gzip.GzipFile(
            filename="", mode="wb", fileobj=raw, mtime=0) as fh:
        fh.write(json.dumps(payload, sort_keys=True).encode("utf-8"))
    tmp.replace(path)
    return "written"


def _vocabulary_snapshots(vdir: Path) -> list[Path]:
    """Snapshots, plain (legacy) or gzipped, oldest name first."""
    return sorted(p for p in vdir.iterdir()
                  if p.name.endswith(("+oddspapi.json", "+oddspapi.json.gz")))


def _read_vocabulary_snapshot(path: Path) -> dict:
    if path.name.endswith(".gz"):
        with gzip.open(path, "rt", encoding="utf-8") as fh:
            return json.load(fh)
    return json.loads(path.read_text(encoding="utf-8"))


def _persist_market_census(day: str, census: dict, parse_skips: dict,
                           samples: list, catalog_entries: dict,
                           catalog_labels: dict) -> Path:
    """Persist the durable market-id census for the month.

    The enumeration of distinct market_id / type / label triples actually
    present in payloads previously existed only in the run log (masked by
    secret scrubbing on top). Persisting it makes the mapping auditable from
    the artefact alone: which ids the catalog classified, which are
    explicitly unsupported, which remain unknown, and the provider tuples
    behind unresolved 1X2 outcomes. Provider data only - never credentials.
    """
    path = _census_path(day)
    markets: dict[str, dict] = {}
    try:
        previous = json.loads(path.read_text())
        if isinstance(previous, dict) and previous.get("markets"):
            markets = dict(previous["markets"])
    except (OSError, ValueError):
        pass
    for mid, entry in census.items():
        label = catalog_labels.get(mid)
        catalog_entry = catalog_entries.get(mid) or {}
        markets[mid] = {
            "count": int(entry["count"]),
            "type": entry.get("type"),
            "label": label,
            "catalog": mid in catalog_entries,
            "period": catalog_entry.get("period"),
            "handicap": catalog_entry.get("handicap"),
            "market_type": catalog_entry.get("marketType"),
        }
    payload = {
        "schema": 1,
        "source": "oddspapi",
        "month": str(day)[:7],
        "last_run": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "catalog_size": len(catalog_entries),
        "markets": dict(sorted(markets.items())),
        "parse_skips": _classify_parse_skips(parse_skips),
        "unresolved_1x2_samples": samples[:20],
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2, sort_keys=True))
    tmp.replace(path)
    return path


def _migrate_header(path: Path) -> None:
    """Rewrite an existing store whose header predates a new column.

    Appending wider rows to a narrower header silently shifts every value
    one column left for any later reader, so the file is rewritten (atomic
    tmp + replace) with the current header and blanks for the new fields.
    No row is dropped and no value is changed.
    """
    if not path.exists():
        return
    try:
        with gzip.open(path, "rt", newline="", encoding="utf-8") as fh:
            reader = csv.DictReader(fh)
            existing_header = list(reader.fieldnames or [])
            if existing_header == COLUMNS:
                return
            rows = [dict(r) for r in reader]
    except (OSError, csv.Error, EOFError):
        return
    tmp = path.with_suffix(path.suffix + ".tmp")
    with gzip.open(tmp, "wt", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=COLUMNS)
        writer.writeheader()
        for row in rows:
            writer.writerow({k: row.get(k, "") for k in COLUMNS})
    tmp.replace(path)


def _append_rows(rows: list[dict], day: str) -> int:
    """Append rows to the unified store, deduped on the full row (idempotent re-runs)."""
    path = _out_path(day)
    path.parent.mkdir(parents=True, exist_ok=True)
    _migrate_header(path)
    # Stamp the generation on the way out so no write path can produce an
    # unmarked row. Migration deliberately leaves pre-existing rows blank.
    rows = [{**r, "schema_version": SCHEMA_VERSION} for r in rows]
    # Red-team F7 (fixed 2026-08-05): dedupe key EXCLUDES the timestamp
    # columns so re-capturing the same price does not append an unbounded
    # duplicate row per run. A genuinely changed price still appends.
    #
    # schema_version is deliberately IN the dedupe key: a corrected row must
    # never be suppressed because a row from the broken generation happens to
    # collide with it. Invalidation beats idempotence here.
    DEDUP_COLS = [c for c in COLUMNS if c not in _STAMP_COLS]
    seen: set[tuple] = set()
    if path.exists():
        with gzip.open(path, "rt", newline="", encoding="utf-8") as fh:
            for r in csv.DictReader(fh):
                seen.add(tuple(str(r.get(k) or "") for k in DEDUP_COLS))
    added = 0
    fresh = []
    for r in rows:
        key = tuple(str(r.get(k) or "") for k in DEDUP_COLS)
        if key in seen:
            continue
        seen.add(key)
        fresh.append(r)
        added += 1
    if fresh:
        with gzip.open(path, "at", newline="", encoding="utf-8") as fh:
            w = csv.DictWriter(fh, fieldnames=COLUMNS)
            if path.stat().st_size == 0:
                w.writeheader()
            for r in fresh:
                w.writerow({k: r.get(k) for k in COLUMNS})
    return added


def capture(day: str, max_fixtures: int = MAX_FIXTURES_CEILING,
            now_utc: datetime | None = None) -> dict:
    """Bounded capture for one day. Returns a stats dict; never raises.

    Each fixture gets at most one snapshot, taken inside its window before
    kickoff (CAPTURE_WINDOW_H). Runs outside every window make no provider
    calls. The board is re-read at most once per window.
    """
    stats = {"keys": 0, "fixtures": 0, "attempted": 0, "matched": 0, "rows": 0, "added": 0,
             "errors": [], "markets": {}, "attempted_fixtures": [], "quoted_fixtures": []}
    try:
        keys = api_keys()
        stats["keys"] = len(keys)
        if not keys:
            stats["errors"].append("no ODDSPAPI_API_KEYS configured")
            _write_receipt(day, stats)
            return stats
        now = now_utc or datetime.now(timezone.utc)
        state = _load_state()
        mark = request_count()
        stats["budget"] = _budget_stats(state, now, len(keys))
        if _budget_remaining(state, now, len(keys)) <= 0:
            # Today's share of the month's budget is spent: no provider calls.
            stats["status"] = "budget"
            _save_state(state, now)
            _write_receipt(day, stats)
            return stats
        try:
            if _board_stale(state, day, now):
                board = fetch_fixtures(day) or []
                mark = _spend(state, now, mark, stats)
                # Hold the fixtures in a local: _save_state prunes old boards,
                # so the state entry cannot be read back after the save (this
                # was the KeyError on '2026-10-10').
                fixtures = [_board_entry(fx) for fx in board]
                state["boards"][day] = {
                    "fetched_at": now.isoformat(timespec="seconds"),
                    "fixtures": fixtures,
                }
                _save_state(state, now)
            else:
                fixtures = state["boards"][day]["fixtures"]
        except urllib.error.HTTPError as exc:
            mark = _spend(state, now, mark, stats)
            _save_state(state, now)
            # Auth/quota rejection on the fixtures board. Record what the
            # provider said (Retry-After / X-RateLimit-*), classify the day,
            # and STOP: the free-tier quota is daily, so continuing into the
            # per-fixture odds calls would only multiply requests against a
            # bucket that is already empty (observed 2026-10-10: one key,
            # 429 on the board, attempted 0 - and the health line read it as
            # a quiet slate because the receipt carried no quota evidence).
            # A server-side 5xx must NOT read as a credential problem, so the
            # classification mirrors source_health: quota / auth / unavailable.
            stats["http_status"] = int(exc.code)
            # Record the headers we just caught. Production reaches this seam
            # through the transport, which records first - so in production this
            # call re-records identical values. It is here so that a 429 raised
            # directly here (a stub, a caller change, a future refactor) cannot
            # leave the receipt with no quota evidence: that is the 2026-10-10
            # failure, where a quota day read as a quiet slate.
            _record_rate_limit(exc)
            stats["rate_limit"] = rate_limit_diagnostics()
            if exc.code in (429, 402, 430, 509):
                stats["status"] = "quota"
            elif exc.code in (401, 403):
                stats["status"] = "auth"
            else:
                stats["status"] = "unavailable"
            stats["errors"].append(
                f"fetch_fixtures: HTTP {exc.code} ({stats['status']}); capture stopped")
            _write_receipt(day, stats)
            return stats
        fixtures = fixtures or []
        stats["fixtures"] = len(fixtures)
        # Filter both newly fetched and cached boards before any market/odds
        # request. A simulated event must not spend a real-football budget or
        # count as real-slate overlap. Keep total and exclusion counts honest.
        eligible = [fx for fx in fixtures if not any(
            "simulation" in squad_markers(name) for name in (
                fx.get("participant1Name") or fx.get("home"),
                fx.get("participant2Name") or fx.get("away")))]
        stats["excluded_srl_fixtures"] = len(fixtures) - len(eligible)
        stats["excluded_wrong_sport_fixtures"] = sum(
            fx.get("sportId") is not None and str(fx["sportId"]) != str(SPORT_ID_SOCCER) for fx in eligible)
        stats["excluded_nonprematch_fixtures"] = sum(
            fx.get("statusId") is not None and str(fx["statusId"]) != "0" for fx in eligible)
        fixtures = [fx for fx in eligible
                    if (fx.get("sportId") is None or str(fx["sportId"]) == str(SPORT_ID_SOCCER))
                    and (fx.get("statusId") is None or str(fx["statusId"]) == "0")]
        stats.update(_slate_overlap_diagnostic(fixtures, day))
        pending = _pending_fixtures(fixtures, state, now)
        stats["pending_fixtures"] = len(pending)
        if not pending:
            # Nothing is due in any window: no odds calls and no /markets call.
            stats["status"] = "nothing_pending"
            _save_state(state, now)
            _write_receipt(day, stats)
            return stats
        # /markets is read at most once per SAST day: a later run the same day
        # uses the cached payload and charges nothing for the catalog.
        cached_markets = _read_markets_cache(_spend_day(now))
        if cached_markets is not None:
            type_map = load_market_type_map(cached_markets)
            stats["markets_source"] = "cache"
        else:
            type_map = load_market_type_map()
            mark = _spend(state, now, mark, stats)
            stats["markets_source"] = "fetch"
            fetched = last_markets_payload()
            if fetched is not None:
                _write_markets_cache(_spend_day(now), fetched)
        catalog = market_catalog()
        catalog_entries = market_catalog_entries()
        # The day's slate fixtures go first (stable order): the bounded budget
        # must price picks before it prices unmatched-fixture coverage. On
        # 2026-10-03 the provider-ordered first 20 fixtures contained no slate
        # fixture at all, which is why even healthy rows landed in
        # fixture_key_miss.
        pending, slate_n = _prioritise_slate_fixtures(pending, day)
        stats["slate_priority_fixtures"] = slate_n
        # Reserve the FULL cost of uncaptured slate fixtures whose windows
        # open later TODAY, never a proportional slice: coverage must not be
        # able to consume the afternoon's slate budget. Reuse the same
        # board/slate matcher; never raise allowance.
        future = [fx for fx in fixtures
                  if (start := _parse_utc(fx.get("startTime"))) is not None
                  and now < start - timedelta(hours=CAPTURE_WINDOW_H)
                  and _spend_day(start) == _spend_day(now)
                  and str(fx.get("fixtureId") or fx.get("id") or "") not in state.get("captured", {})]
        _, future_n = _prioritise_slate_fixtures(future, day)
        remaining = _budget_remaining(state, now, len(keys))
        used_today = int((state.get("usage") or {}).get(_spend_day(now), 0))
        allowance_today = remaining + used_today
        # Headroom for the board/catalog reads later runs still owe the
        # slate, scaled to the budget: a tiny budget has no slack to hold.
        headroom = min(SLATE_RUN_HEADROOM, allowance_today // 6)
        try:
            slate_pairs = _load_slate_pairs(day)
            slate_state = "readable"
        except Exception:  # noqa: BLE001 - a slate read error must never break capture
            # Fail open exactly as before the hold existed: a transient parse
            # error must not starve the capture of its whole daily budget.
            slate_pairs, slate_state = {}, "unreadable"
        if slate_state == "readable" and slate_pairs:
            # Pending slate fixtures spend down to the future reserve only
            # (completing them now cannot starve the later windows);
            # everything else stops above that reserve plus the headroom
            # later runs need for their own board/catalog reads. If the
            # remaining budget cannot cover the future windows anyway, the
            # pending window (which closes at kickoff) takes all of it.
            reserved = min(remaining, future_n)
            floor_slate = future_n if remaining >= future_n else 0
            floor_other = future_n + headroom
        elif slate_state == "readable":
            # The read succeeded but today's slate is empty - the night and
            # early-morning case, before picks_today writes the day's picks.
            # Hold everything beyond the coverage cap so the slate phase
            # keeps its budget whenever the picks appear.
            cap = max(PRE_SLATE_COVERAGE_MIN, allowance_today // PRE_SLATE_COVERAGE_DIVISOR)
            reserved = max(0, remaining - max(0, cap - used_today))
            floor_slate = reserved
            floor_other = reserved
        else:
            reserved = floor_slate = floor_other = 0
        stats.update(future_slate_fixtures=future_n, reserved_requests=reserved,
                     slate_state=slate_state, coverage_floor=floor_other)
        # Market-id census: every id actually present in the payloads, with
        # its classification and catalog label, persisted for the month. This
        # is the durable enumeration of market_id / type / label triples that
        # the run log previously showed only partially (and masked).
        census: dict[str, dict] = {}
        unresolved_samples: list = []
        candidates = pending[:max_fixtures]
        for idx, fx in enumerate(candidates):
            fid = str(fx.get("fixtureId") or fx.get("id") or "")
            if not fid:
                continue
            # Pending slate fixtures may spend down to the future reserve;
            # coverage stops above it (or above the pre-slate hold). Slate
            # ordering already ran, so reaching coverage means every pending
            # slate fixture was attempted this run.
            floor = floor_slate if (slate_pairs and _fixture_pair(fx) in slate_pairs) else floor_other
            if _budget_remaining(state, now, len(keys)) <= floor:
                # Keep later-window slate allowance; reconsider on the next run.
                stats["status"] = "reserved" if floor else "budget"
                stats["budget_deferred"] = len(candidates) - idx
                break
            stats["attempted"] += 1
            stats["attempted_fixtures"].append(_fixture_receipt(fx))
            try:
                odds = fetch_odds(fid)
                mark = _spend(state, now, mark, stats)
            except urllib.error.HTTPError as exc:
                mark = _spend(state, now, mark, stats)
                if exc.code in (401, 402, 403, 429, 430, 509):
                    # Same quota/auth family as the board call: record the
                    # provider's rate-limit headers and stop the whole pass.
                    # A daily bucket does not recover mid-run.
                    stats["http_status"] = int(exc.code)
                    # Same belt-and-braces as the board handler above: the
                    # transport records first in production, and a 429 raised at
                    # this seam must still leave its evidence on the receipt.
                    _record_rate_limit(exc)
                    stats["rate_limit"] = rate_limit_diagnostics()
                    stats["status"] = "quota" if exc.code in (429, 402, 430, 509) else "auth"
                    stats["errors"].append(
                        f"fetch {fid}: HTTP {exc.code} ({stats['status']}); capture stopped")
                    _save_state(state, now)
                    _write_receipt(day, stats)
                    return stats
                stats["errors"].append(f"fetch {fid}: {type(exc).__name__}")
                continue
            except Exception as exc:  # noqa: BLE001 - fail-soft
                mark = _spend(state, now, mark, stats)
                stats["errors"].append(f"fetch {fid}: {type(exc).__name__}")
                continue
            # One snapshot per fixture: a successful fetch, even one with no
            # rows, is recorded so later runs in the window do not re-call it.
            state["captured"][fid] = {
                "captured_at": now.isoformat(timespec="seconds"), "day": day}
            if odds:
                books = (odds or {}).get("bookmakerOdds") or {}
                for _b, bd in books.items():
                    if not isinstance(bd, dict):
                        continue
                    for mid in (bd.get("markets") or {}).keys():
                        mid_s = str(mid)
                        slot = census.setdefault(
                            mid_s, {"count": 0, "type": type_map.get(mid_s)})
                        slot["count"] += 1
            # The /odds payload observed on 2026-10-03 carried no participant
            # names, so every emitted row was unjoinable. The /fixtures record
            # we already hold is the identity of record; pass it through and
            # fail closed when neither endpoint names the teams.
            parse_stats: dict = {}
            rows = rows_from_odds_response(
                odds,
                market_type_map=type_map,
                home=fx.get("participant1Name"),
                away=fx.get("participant2Name"),
                stats=parse_stats,
                market_catalog=catalog_entries,
                fixture_id=fid,
                expected_kickoff=fx.get("startTime"),
            ) if odds else []
            for reason, count in parse_stats.items():
                if reason == "_unresolved_1x2_samples":
                    unresolved_samples.extend(count or [])
                    continue
                skips = stats.setdefault("parse_skips", {})
                skips[reason] = int(skips.get(reason) or 0) + int(count)
            if rows:
                stats["matched"] += 1
                stats["quoted_fixtures"].append(_fixture_receipt(fx))
            stats["rows"] += len(rows)
            for r in rows:
                m = str(r.get("market") or "?")
                stats["markets"][m] = stats["markets"].get(m, 0) + 1
            stats["added"] += _append_rows(rows, day)
        # Durable market census: the distinct market ids the payloads
        # actually carried, their classification and catalog label, the
        # expected-vs-loss split of the parse skips, and the provider tuples
        # behind unresolved 1X2 outcomes. Written even when no rows were
        # emitted - a zero-yield capture is exactly when the census matters.
        try:
            census_path = _persist_market_census(
                day, census, stats.get("parse_skips") or {},
                unresolved_samples, catalog_entries, catalog)
            stats["market_census"] = str(census_path.name)
            stats["market_census_distinct"] = len(census)
            stats["parse_skips_classified"] = _classify_parse_skips(
                stats.get("parse_skips") or {})
        except Exception as exc:  # noqa: BLE001 - census must never break capture
            stats["errors"].append(f"census: {type(exc).__name__}")
        try:
            stats["odds_vocabulary"] = _persist_vocabulary_snapshot(day, catalog_entries)
        except Exception as exc:  # noqa: BLE001 - vocabulary must never break capture
            stats["errors"].append(f"vocabulary: {type(exc).__name__}")
        _save_state(state, now)
        _write_receipt(day, stats)
        return stats
    except Exception as exc:  # noqa: BLE001 - never raises
        stats["errors"].append(f"capture: {type(exc).__name__}: {exc}")
        _write_receipt(day, stats)
        return stats


def self_test() -> int:
    """Offline self-test of the write path with a synthetic payload."""
    failures: list[str] = []

    def check(label: str, cond: bool) -> None:
        print(f"  [{'PASS' if cond else 'FAIL'}] {label}")
        if not cond:
            failures.append(label)

    sample = {
        "fixtureId": "fx_test_1",
        "participant1Name": "Halmstads BK",
        "participant2Name": "IK Sirius",
        "startTime": "2026-08-03T17:00:00Z",
        "tournamentName": "Allsvenskan",
        "categoryName": "Sweden",
        "bookmakerOdds": {
            "Pinnacle": {"markets": {
                "101": {"outcomes": {
                    "o1": {"players": {"0": {"bookmakerOutcomeId": "home", "price": 2.10}}},
                    "ox": {"players": {"0": {"bookmakerOutcomeId": "draw", "price": 3.40}}},
                    "o2": {"players": {"0": {"bookmakerOutcomeId": "away", "price": 3.25}}},
                }},
                "103": {"outcomes": {
                    "b1": {"players": {"0": {"name": "Yes", "price": 1.95}}},
                    "b2": {"players": {"0": {"name": "No", "price": 1.80}}},
                }},
                "108": {"outcomes": {
                    "d1": {"players": {"0": {"name": "HomeOrDraw", "price": 1.05}}},
                    "d2": {"players": {"0": {"name": "HomeOrAway", "price": 1.02}}},
                }},
                "115": {"outcomes": {
                    "t1": {"players": {"0": {"name": "Halmstads BK Over 1.5", "price": 1.30}}},
                    "t2": {"players": {"0": {"name": "IK Sirius Under 1.5", "price": 2.10}}},
                }},
                "107": {"outcomes": {
                    "t3": {"players": {"0": {"name": "Over 2.5", "price": 1.85}}},
                }},
            }},
        },
    }
    rows = rows_from_odds_response(sample, market_type_map={
        "101": "1x2", "103": "btts", "108": "double_chance",
        "115": "team_totals", "107": "totals",
    })
    check("10 rows parsed (3x 1x2 + 2x btts + 2x dc + 2x team_totals + 1x totals)",
          len(rows) == 10)
    markets = {(r["market"], r["selection"]) for r in rows}
    check("1x2 home/draw/away", {("1x2", "home"), ("1x2", "draw"), ("1x2", "away")} <= markets)
    check("btts yes/no", {("btts", "yes"), ("btts", "no")} <= markets)
    check("double chance 1x/12", {("dc", "1x"), ("dc", "12")} <= markets)
    check("team totals tt_home_1.5 over", ("tt_home_1.5", "over") in markets)
    check("team totals tt_away_1.5 under", ("tt_away_1.5", "under") in markets)
    check("totals ou_2.5 over", ("ou_2.5", "over") in markets)
    # schema_version is a property of the STORE, stamped on write, so the
    # parser is not expected to supply it. Everything else must be present.
    _PARSER_COLUMNS = [c for c in COLUMNS if c != "schema_version"]
    check("unified schema columns",
          all(set(_PARSER_COLUMNS) <= set(r.keys()) for r in rows))
    check("all source=oddspapi", all(r["source"] == "oddspapi" for r in rows))

    # write-path: append + dedupe
    import tempfile
    with tempfile.TemporaryDirectory() as td:
        # redirect OUT_DIR
        global OUT_DIR
        _orig = OUT_DIR
        OUT_DIR = Path(td)
        try:
            added1 = _append_rows(rows, "2026-08-03")
            added2 = _append_rows(rows, "2026-08-03")
            with gzip.open(_out_path("2026-08-03"), "rt", newline="",
                           encoding="utf-8") as fh:
                stored = [dict(r) for r in csv.DictReader(fh)]
        finally:
            OUT_DIR = _orig
        check("append adds 10 then dedupes to 0", added1 == 10 and added2 == 0)
        check("every stored row carries the current generation",
              bool(stored) and all(
                  r.get("schema_version") == str(SCHEMA_VERSION) for r in stored))

    if failures:
        print(f"self-test: FAIL ({len(failures)} failures)")
        return 1
    print("self-test: PASS (0 failures)")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--date", default=datetime.now(timezone.utc).date().isoformat())
    ap.add_argument("--max-fixtures", type=int, default=MAX_FIXTURES_CEILING)
    ap.add_argument("--self-test", action="store_true")
    args = ap.parse_args()
    if args.self_test:
        return self_test()
    stats = capture(args.date, args.max_fixtures)
    print(json.dumps(stats, indent=2, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
