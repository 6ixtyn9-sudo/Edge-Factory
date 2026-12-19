"""First-seen bet-time price repair for the ML-fade research ledger.

WHY THIS EXISTS
---------------
The frozen checkpoint monitoring (``edgefactory.ml_fade_checkpoint``) grades
settled ml-fade rows on **first-seen bet-time quotes** —
``first_odds_zulubet`` / ``first_odds_forebet`` — and warns below the 90%
coverage threshold. Capture can miss a source's quote at first observation
even though the source DID publish it for that fixture's bet day:

  * the ~00:15 SAST picks run reads zulubet's tips page before the new
    day's slate is fully populated (or the fetch transiently fails), so the
    row's first observation freezes ``None`` while later re-observations
    find the quote (it lands in ``latest_odds_*`` only — first-seen is
    frozen by design and must not be overwritten from a later price);
  * Forebet left the production fetch path after 2026-06-12
    (``source_health.FOREBET_LIVE_LAST_DAY``), so rows captured afterwards
    never saw a Forebet quote even for fixtures Forebet covered.

THE REPAIR — EXISTING MACHINERY ONLY
------------------------------------
ZuluBet: read the **tracked capture archives** (``localdata/zulubet*.csv.gz``
— the rolling capture_daily/local_backfill pass keeps these complete for
every recent fixture date; page ``D`` also carries late kickoffs the ledger
dates to ``D-1``, so archive dates ``D`` and ``D+1`` are both consulted).
No new fetch path and no cache: the archives are the source of truth.

Forebet: the archives stop at the 2026-06-12 retirement and the pipeline
parks Forebet capture (``--source-group forebet-resilience``), so the
existing source adapter is called directly for **historical dates only**
(``forebet.fetch_day(date, markets=("1x2",))`` — "historical rebuilds
only", never a production fetch/price/vote). Results are cached under
``localdata/archive/fade_price_backfill/`` (git-ignored, and deliberately
NOT a ``forebet*.csv.gz`` file: the warehouse globs that pattern, and a
monthly archive file would enter ``forebet_settled`` and silently change
consensus/miner evidence). The primary day ``D`` is tried first; ``D-1``
and ``D+1`` are fetched only for dates that still have unmatched rows
(day-partition conventions differ by a day for late kickoffs).

Safety invariants (data-path repair, not a policy change):

  * existing first-seen values are never overwritten;
  * only dates strictly **before today** are touched;
  * ambiguous identity (0 or >1 source matches) fails closed — the row is
    left untouched and counted;
  * each Forebet page is fetched at most once (cache), a failed fetch is
    retried on a later run, and a per-run fetch cap bounds the first sweep
    (capped rows are judged on a later run, never on a partial read);
  * no threshold, price variant, grid or checkpoint constant changes — the
    frozen policy's coverage expectation is made true, not relaxed.
"""

from __future__ import annotations

import csv
import gzip
import json
import math
from datetime import date, timedelta
from pathlib import Path

from edgefactory import ml_fade_research as mfr

# Source -> ledger field holding the first-seen quote.
PRICE_FIELDS: dict[str, str] = {
    "zulubet": "first_odds_zulubet",
    "forebet": "first_odds_forebet",
}
# Row pick side -> source odds column (same mapping the collector used).
PICK_COLUMNS: dict[str, str] = {"home": "odd1", "draw": "oddx", "away": "odd2"}
BACKFILL_MARKER = "first_odds_backfilled_at"
CACHE_DIRNAME = Path("localdata") / "archive" / "fade_price_backfill"
# ZuluBet page D serves [D-1 18:00, D ~18:00): a fixture the ledger dates to
# D but kicked off in the evening is archived under page date D+1.
ZULUBET_NEXT_DAY_WINDOW = True
MAX_NEW_FETCHES = 120


def _quote(value: object) -> float | None:
    """Parse a source odds cell; unparseable or non-odds stays None, never 0."""
    if value is None or value == "":
        return None
    try:
        v = float(str(value).replace(",", "."))
    except (TypeError, ValueError):
        return None
    if v <= 1.0 or math.isnan(v):  # <=1.0 or NaN is not a real quote
        return None
    return v


def _coverage(rows: list[dict], field: str) -> tuple[int, int]:
    """(priced, settled) counts for one field over settled fade rows."""
    settled = [r for r in rows if r.get("status") == mfr.STATUS_SETTLED]
    priced = sum(1 for r in settled if _quote(r.get(field)) is not None)
    return priced, len(settled)


def _cache_path(root: Path, day: str) -> Path:
    return root / CACHE_DIRNAME / "forebet" / f"{day}.json"


def _load_cache(path: Path) -> list[dict] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, list) else None


def _store_cache(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(rows, ensure_ascii=False), encoding="utf-8")


def _ensure_forebet_pages(days: list[str], *, stats: dict, root: Path,
                          fetchers: dict | None) -> set[str]:
    """Make each requested day's cache available; return days ready to judge.

    A day is ready when its cache exists. Network fetches are counted
    against ``MAX_NEW_FETCHES``; failures and capped days stay unready and
    are retried on a later run.
    """
    ready: set[str] = set()
    for day in days:
        path = _cache_path(root, day)
        if _load_cache(path) is not None:
            ready.add(day)
            continue
        if stats["fetches"] >= MAX_NEW_FETCHES:
            continue  # budget spent: judged on a later run
        stats["fetches"] += 1
        try:
            if fetchers and "forebet" in fetchers:
                payload = list(fetchers["forebet"](day))
            else:
                from edgefactory.sources import forebet
                # 1x2 payload only: it already carries best_odd_1/X/2.
                payload = list(forebet.fetch_day(day, markets=("1x2",)))
        except Exception as exc:  # noqa: BLE001 — any transport failure is
            # visible here and retried on the next run (cache stays absent)
            stats["fetch_failures"] += 1
            print(
                f"price backfill: forebet {day} fetch failed "
                f"({type(exc).__name__}: {exc})"
            )
            continue
        _store_cache(path, payload)
        ready.add(day)
    return ready


def _read_zulubet_archives(root: Path) -> dict[str, list[dict]]:
    """All tracked zulubet capture rows indexed by their page date."""
    by_date: dict[str, list[dict]] = {}
    seen: set[tuple[str, str, str]] = set()
    for path in sorted((root / "localdata").glob("zulubet*.csv.gz")):
        try:
            with gzip.open(path, "rt", encoding="utf-8", newline="") as fh:
                for row in csv.DictReader(fh):
                    day = str(row.get("date") or "")[:10]
                    sig = (
                        day,
                        str(row.get("home") or "").strip().lower(),
                        str(row.get("away") or "").strip().lower(),
                    )
                    if len(day) != 10 or not sig[1] or not sig[2] or sig in seen:
                        continue
                    seen.add(sig)
                    by_date.setdefault(day, []).append(row)
        except (OSError, ValueError, csv.Error):
            continue  # an unreadable archive is visible as missing rows
    return by_date


def _match_source_row(matcher: mfr.TeamMatcher, source_rows: list[dict],
                      row: dict) -> tuple[dict | None, str]:
    """Oriented both-teams match; fails closed on 0 or >1 distinct fixtures."""
    home_keys = matcher.keyset(row.get("home"))
    away_keys = matcher.keyset(row.get("away"))
    if not home_keys or not away_keys:
        return None, "bad_identity"
    hits: list[dict] = []
    seen: set[tuple[str, str]] = set()
    for sr in source_rows:
        sig = (
            str(sr.get("home") or "").strip().lower(),
            str(sr.get("away") or "").strip().lower(),
        )
        if not sig[0] or not sig[1] or sig in seen:
            continue
        sr_home = matcher.keyset(sr.get("home"))
        sr_away = matcher.keyset(sr.get("away"))
        if sr_home and sr_away and (home_keys & sr_home) and (away_keys & sr_away):
            seen.add(sig)
            hits.append(sr)
    if not hits:
        return None, "not_found"
    if len(hits) > 1:
        return None, "ambiguous"
    return hits[0], "matched"


def _fill_rows(needs: list[dict], source_rows: list[dict],
               matcher: mfr.TeamMatcher, *, source: str, now: str,
               stats: dict) -> None:
    """Fill NULL first-seen fields for the rows of one date/page set.

    ``not_found`` is deliberately not counted here: the caller judges it
    once all pages for the date have been consulted.
    """
    for row in needs:
        if row.get(PRICE_FIELDS[source]) is not None:
            continue  # filled by an earlier page of this same pass
        hit, verdict = _match_source_row(matcher, source_rows, row)
        if hit is None:
            if verdict != "not_found":
                stats[verdict] = stats.get(verdict, 0) + 1
            continue
        pick = str(row.get("pick") or "").strip().lower()
        col = PICK_COLUMNS.get(pick)
        quote = _quote(hit.get(col)) if col else None
        if quote is None:
            stats["no_side_quote"] += 1
            continue
        row[PRICE_FIELDS[source]] = quote
        row[BACKFILL_MARKER] = now
        stats["filled"][source] += 1
        stats["changed"] = True


def _unfilled(rows: list[dict], field: str) -> list[dict]:
    return [r for r in rows if r.get(field) is None]


def run(
    ledger: dict,
    *,
    today: date,
    now: str,
    root: Path,
    aliases_path: Path | None = None,
    fetchers: dict | None = None,
) -> dict:
    """Fill missing first-seen quotes from existing source machinery.

    Mutates ``ledger`` rows in place (NULL fields only) and returns stats;
    the caller persists the ledger when ``stats["changed"]`` is true.
    """
    rows = ledger.get("rows", [])
    today_s = today.isoformat()
    matcher = mfr.TeamMatcher(
        mfr.load_alias_groups(
            aliases_path or (root / "localdata" / "team_aliases.json")
        )
    )

    stats: dict = {
        "changed": False,
        "filled": {src: 0 for src in PRICE_FIELDS},
        "fetches": 0,
        "fetch_failures": 0,
        "ambiguous": 0,
        "not_found": 0,
        "bad_identity": 0,
        "no_side_quote": 0,
        "deferred": 0,
        "capped": 0,
        "coverage": {},
    }
    before = {src: _coverage(rows, field) for src, field in PRICE_FIELDS.items()}

    needs_by_source: dict[str, dict[str, list[dict]]] = {}
    for source, field in PRICE_FIELDS.items():
        needs: dict[str, list[dict]] = {}
        for row in rows:
            if row.get(field) is not None:
                continue
            day = str(row.get("date") or "")
            try:
                day_d = date.fromisoformat(day)
            except (TypeError, ValueError):
                continue
            if day_d >= today:
                continue  # only historical bet days are repaired
            needs.setdefault(day, []).append(row)
        needs_by_source[source] = needs
    stats["deferred"] = sum(
        1 for row in rows
        if any(row.get(f) is None for f in PRICE_FIELDS.values())
        and _row_day(row) is not None and _row_day(row) >= today
    )

    # ---- ZuluBet: the tracked capture archives (no network) --------------
    zb_needs = needs_by_source["zulubet"]
    if zb_needs:
        archive = _read_zulubet_archives(root)
        for day, day_rows in sorted(zb_needs.items()):
            window = list(archive.get(day, []))
            if ZULUBET_NEXT_DAY_WINDOW:
                nxt = (date.fromisoformat(day) + timedelta(days=1)).isoformat()
                window.extend(archive.get(nxt, []))
            if not window:
                stats["not_found"] += len(day_rows)
                continue
            _fill_rows(day_rows, window, matcher, source="zulubet",
                       now=now, stats=stats)
            stats["not_found"] += len(_unfilled(day_rows, "first_odds_zulubet"))

    # ---- Forebet: existing adapter, historical dates only, cached --------
    fb_needs = needs_by_source["forebet"]
    if fb_needs:
        primary_days = sorted(fb_needs)
        ready = _ensure_forebet_pages(primary_days, stats=stats,
                                      root=root, fetchers=fetchers)
        for day in primary_days:
            day_rows = fb_needs[day]
            if day not in ready:
                stats["capped"] += len(day_rows)
                continue
            source_rows = _load_cache(_cache_path(root, day)) or []
            _fill_rows(day_rows, source_rows, matcher, source="forebet",
                       now=now, stats=stats)

        # Rows the primary day left unmatched: consult neighbouring days
        # (day-partition conventions), fetched at most once each.
        residual = {
            day: _unfilled(day_rows, "first_odds_forebet")
            for day, day_rows in sorted(fb_needs.items())
            if day in ready
        }
        residual = {d: rs for d, rs in residual.items() if rs}
        if residual:
            neighbours: dict[str, set[str]] = {}
            for day in residual:
                for shift in (-1, 1):
                    nb = (date.fromisoformat(day)
                          + timedelta(days=shift)).isoformat()
                    if nb < today_s:
                        neighbours.setdefault(nb, set()).add(day)
            nb_ready = _ensure_forebet_pages(sorted(neighbours), stats=stats,
                                             root=root, fetchers=fetchers)
            for day, day_rows in sorted(residual.items()):
                pages = [day] + sorted(
                    nb for nb in neighbours if day in neighbours[nb]
                )
                if any(p not in nb_ready and p != day for p in pages):
                    stats["capped"] += len(day_rows)
                    continue
                source_rows: list[dict] = []
                for page in pages:
                    source_rows.extend(_load_cache(_cache_path(root, page)) or [])
                _fill_rows(day_rows, source_rows, matcher, source="forebet",
                           now=now, stats=stats)
                stats["not_found"] += len(
                    _unfilled(day_rows, "first_odds_forebet")
                )

    stats["coverage"] = {
        src: {"before": before[src], "after": _coverage(rows, field)}
        for src, field in PRICE_FIELDS.items()
    }
    return stats


def _row_day(row: dict) -> date | None:
    try:
        return date.fromisoformat(str(row.get("date") or ""))
    except (TypeError, ValueError):
        return None


def _pct(pair: tuple[int, int]) -> str:
    priced, total = pair
    if not total:
        return "n/a"
    return f"{priced}/{total} ({priced / total:.0%})"


def format_line(stats: dict) -> str:
    """One audit line for the pipeline log."""
    cov = stats.get("coverage", {})

    def part(src: str) -> str:
        c = cov.get(src, {})
        return (
            f"{src} {stats['filled'][src]} filled "
            f"[settled {_pct(tuple(c.get('before', (0, 0))))} -> "
            f"{_pct(tuple(c.get('after', (0, 0))))}]"
        )

    return (
        "ml-fade price backfill: "
        + " | ".join(part(src) for src in PRICE_FIELDS)
        + f" [fetches={stats['fetches']} failures={stats['fetch_failures']} "
        f"ambiguous={stats['ambiguous']} not_found={stats['not_found']} "
        f"deferred={stats['deferred']} capped={stats.get('capped', 0)}]"
    )
