"""Feedinco current-calendar-year prediction-grid capture.

Only the server-rendered dated grid is fetched; preview/detail URLs are never
requested. The 2026 robots review permits current-year /predictions/ pages and
disallows the 2020–2025 archive. The adapter fails closed at a year boundary
until robots is reviewed again.

A grid row is a categorical tip plus its published Chance%, not a normalized
1X2 triple. Every tip whose class has a bettable market receives ``p_pick`` =
its published Chance% and may vote for its own side: 1X2 tips vote 1X2,
totals tips vote their own line, BTTS tips vote their own side. The
probability is the one the provider published for that tip - never a
complement, never inferred. Double-chance tips remain capture-only (no
bettable dc market). Tip odds are not 1X2 prices, and embedded scores are
not settlement evidence.
"""
from __future__ import annotations

import gzip
import math
import re
import time
import urllib.error
import urllib.request
from datetime import date as _date, datetime, timezone
from email.utils import parsedate_to_datetime
from html import unescape
from pathlib import Path

from . import cffi_http

BASE = "https://www.feedinco.com"
ARCHIVE = BASE + "/predictions/{}"
ROBOTS_REVIEWED_YEAR = 2026
ROBOTS_REVIEWED_AS_OF = "2026-12-10"
AUTHORIZED_BACKFILL_START = "2026-06-13"
MIN_REQUEST_INTERVAL_SECONDS = 3.0
RATE_LIMIT_FALLBACK_SECONDS = 3.0
RATE_LIMIT_MAX_RETRIES = 2
RATE_LIMIT_MAX_INLINE_WAIT_SECONDS = 30.0
MAX_RESPONSE_BYTES = 5_000_000
HEADERS = {
    "User-Agent": "EdgeFactory/1.0",
    "Accept": "text/html,application/xhtml+xml",
    "Accept-Language": "en",
}
ROOT = Path(__file__).resolve().parents[3]
RAW_DIR = ROOT / "localdata" / "raw_feedinco"

COLUMNS = [
    "date", "kickoff", "league", "home", "away", "event_id",
    "tip", "tip_class", "chance", "p_pick", "tip_odds", "hs", "gs",
]

# Card structures are pinned by the two real HTML fixtures in tests/fixtures/feedinco.
_CARD = re.compile(r'itemprop="broadcastOfEvent"', re.IGNORECASE)
_URL = re.compile(
    r'itemprop="url"\s+content="[^"]*/predictions/(\d{4}-\d{2}-\d{2})/([^"?]+?)-prediction"',
    re.IGNORECASE,
)
_HOME = re.compile(r'itemprop="homeTeam">\s*([^<]+?)\s*</div>', re.IGNORECASE)
_AWAY = re.compile(r'itemprop="awayTeam">\s*([^<]+?)\s*</div>', re.IGNORECASE)
_LEAGUE = re.compile(
    r'itemprop="location".{0,500}?itemprop="name"\s+content="([^"]+)"',
    re.IGNORECASE | re.DOTALL,
)
_KICKOFF = re.compile(r'class="TCC"[^>]*>[^<]*?(\d{1,2}:\d{2})', re.IGNORECASE)
_TIP_ODDS = re.compile(
    r'<div class="[^"]*tips_odds[^"]*">\s*<div>\s*([^<]+?)\s*</div>\s*'
    r'<div[^>]*>\s*([^<]*?)\s*</div>',
    re.IGNORECASE,
)
_CHANCE = re.compile(
    r'Chance</div>\s*<div class="tips_odds"[^>]*>\s*(\d{1,3})\s*%',
    re.IGNORECASE | re.DOTALL,
)
_SINGLE = frozenset({"1", "x", "2"})
_DOUBLE = frozenset({"1x", "x2", "12"})
_TOTALS = re.compile(r"^[ou]\d(?:\.\d)?$", re.IGNORECASE)

LAST_REQUEST_MONOTONIC: float | None = None
LAST_FETCH_RECEIPT: dict[str, object] = {}
_BLOCKED_STATUS: int | None = None


def _classify(tip: str) -> str:
    normalized = tip.strip().casefold()
    if normalized in _SINGLE:
        return "1x2"
    if normalized in _DOUBLE:
        return "double_chance"
    if _TOTALS.fullmatch(normalized):
        return "totals"
    if normalized.startswith("btts"):
        return "btts"
    return "other"


def _home_score(text: str) -> tuple[str, int | None]:
    match = re.fullmatch(r"(.+?)[\s\u00a0]+(\d{1,2})", text.strip())
    if not match:
        return text.strip(), None
    score = int(match.group(2))
    return (match.group(1).strip(), score) if score <= 20 else (text.strip(), None)


def _away_score(text: str) -> tuple[str, int | None]:
    match = re.fullmatch(r"(\d{1,2})[\s\u00a0]+(.+)", text.strip())
    if not match:
        return text.strip(), None
    score = int(match.group(1))
    return (match.group(2).strip(), score) if score <= 20 else (text.strip(), None)


def _number(value: str | None) -> float | None:
    if not value:
        return None
    normalized = value.strip().replace(",", ".")
    if not re.fullmatch(r"\d+(?:\.\d+)?", normalized):
        return None
    try:
        number = float(normalized)
    except ValueError:
        return None
    return number if math.isfinite(number) and number >= 0 else None


def parse_page(html: str, requested_date: str) -> list[dict]:
    """Parse every server-rendered match card on one dated page.

    Each card must expose the verified event URL and both participant fields.
    Incomplete cards raise so a partial parse is never mistaken for a full day.
    Scores are accepted only when both team fields contain a score; otherwise
    the original team names (including digits such as ``Schalke 04``) survive.
    """
    markers = list(_CARD.finditer(html))
    if not markers:
        raise RuntimeError("Feedinco broadcastOfEvent card marker missing")
    rows: list[dict] = []
    for index, marker in enumerate(markers):
        end = markers[index + 1].start() if index + 1 < len(markers) else marker.start() + 6000
        card = html[marker.start():end]
        event = _URL.search(card)
        home_match, away_match = _HOME.search(card), _AWAY.search(card)
        if not event or not home_match or not away_match:
            raise RuntimeError("incomplete Feedinco event card identity")
        if event.group(1) != requested_date:
            raise RuntimeError("Feedinco card date does not match requested day")

        raw_home, raw_away = unescape(home_match.group(1)).strip(), unescape(away_match.group(1)).strip()
        home_scored, hs = _home_score(raw_home)
        away_scored, gs = _away_score(raw_away)
        if hs is None or gs is None:
            home, away, hs, gs = raw_home, raw_away, None, None
        else:
            home, away = home_scored, away_scored

        league_match = _LEAGUE.search(card)
        kickoff_match = _KICKOFF.search(card)
        tip_odds_match = _TIP_ODDS.search(card)
        tip = unescape(tip_odds_match.group(1)).strip() if tip_odds_match else ""
        odds_text = tip_odds_match.group(2).strip() if tip_odds_match else None
        chance_match = _CHANCE.search(card)
        chance = int(chance_match.group(1)) if chance_match else None
        if chance is not None and not 0 <= chance <= 100:
            chance = None
        tip_class = _classify(tip)
        rows.append({
            "date": requested_date,
            "kickoff": kickoff_match.group(1) if kickoff_match else "",
            "league": unescape(league_match.group(1)).strip() if league_match else "",
            "home": home,
            "away": away,
            # Keep the path slug (including punctuation/apostrophes) as identity.
            "event_id": unescape(event.group(2)),
            "tip": tip,
            "tip_class": tip_class,
            "chance": float(chance) if chance is not None else None,
            "p_pick": (float(chance)
                       if tip_class in ("1x2", "totals", "btts") and chance is not None
                       else None),
            "tip_odds": _number(odds_text),
            "hs": hs,
            "gs": gs,
        })
    return rows


def _archive_raw(day: str, html: str) -> None:
    RAW_DIR.mkdir(parents=True, exist_ok=True)
    path = RAW_DIR / f"{day}.html.gz"
    with gzip.open(path, "wt", encoding="utf-8", compresslevel=6) as output:
        output.write(html)


class _RateLimited(RuntimeError):
    """Feedinco asked this client to slow down; safe to retry same request."""

    def __init__(self, retry_after: float | None):
        self.retry_after = retry_after
        super().__init__("Feedinco rate limited this request (HTTP 429)")


def _retry_after_seconds(value: str | None) -> float | None:
    """Parse either form of Retry-After without shortening server guidance."""
    if not value:
        return None
    try:
        return max(0.0, float(value.strip()))
    except (TypeError, ValueError):
        pass
    try:
        retry_at = parsedate_to_datetime(value)
        if retry_at.tzinfo is None:
            retry_at = retry_at.replace(tzinfo=timezone.utc)
        return max(0.0, (retry_at - datetime.now(timezone.utc)).total_seconds())
    except (TypeError, ValueError, OverflowError):
        return None


def _get(url: str) -> tuple[int, str]:
    request = urllib.request.Request(url, headers=HEADERS)
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            status = int(getattr(response, "status", 200))
            if status in cffi_http.DENIAL_STATUSES:
                raise cffi_http.SourceDenied(status)
            if status in (404, 410):
                return status, ""
            if status != 200:
                raise RuntimeError(f"HTTP {status}")
            raw = response.read(MAX_RESPONSE_BYTES + 1)
            if len(raw) > MAX_RESPONSE_BYTES:
                raise RuntimeError("response exceeds size limit")
            return status, raw.decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        if exc.code == 429:
            retry_after = _retry_after_seconds(
                exc.headers.get("Retry-After") if exc.headers else None
            )
            raise _RateLimited(retry_after) from None
        if exc.code in cffi_http.DENIAL_STATUSES:
            raise cffi_http.SourceDenied(exc.code) from None
        if exc.code in (404, 410):
            return exc.code, ""
        raise RuntimeError(f"HTTP {exc.code}") from None


def fetch_day(day: str) -> list[dict]:
    """Fetch one authorized current-year grid; never request detail pages.

    Feedinco's 2026 robots review limits collection to 2026 dated paths. The
    adapter also enforces the operator-approved 2026-06-13 start and holds all
    later years until a fresh robots review updates ``ROBOTS_REVIEWED_YEAR``.
    """
    global LAST_FETCH_RECEIPT, LAST_REQUEST_MONOTONIC, _BLOCKED_STATUS
    target = _date.fromisoformat(day)
    today = _date.today()
    LAST_FETCH_RECEIPT = {"date": day, "status": "not_fetched", "http_statuses": []}
    if target > today:
        LAST_FETCH_RECEIPT["status"] = "empty"
        return []
    if _BLOCKED_STATUS is not None:
        LAST_FETCH_RECEIPT.update(status="blocked", http_statuses=[_BLOCKED_STATUS])
        raise cffi_http.SourceDenied(_BLOCKED_STATUS)
    if today.year != ROBOTS_REVIEWED_YEAR:
        LAST_FETCH_RECEIPT.update(status="blocked", reason="robots_review_required_at_year_boundary")
        raise RuntimeError("Feedinco robots.txt must be reviewed for the current calendar year")
    if target.year != today.year:
        LAST_FETCH_RECEIPT.update(status="blocked", reason="robots_disallows_prior_year_archive")
        raise RuntimeError("Feedinco adapter is limited to the robots-reviewed current calendar year")
    if target.isoformat() < AUTHORIZED_BACKFILL_START:
        LAST_FETCH_RECEIPT.update(status="blocked", reason="outside_operator_approved_date_window")
        raise RuntimeError("Feedinco date is before the operator-approved 2026-06-13 window")

    try:
        statuses: list[int] = []
        status = 0
        html = ""
        rate_limit_retries = 0
        for attempt in range(RATE_LIMIT_MAX_RETRIES + 1):
            now = time.monotonic()
            if LAST_REQUEST_MONOTONIC is not None:
                wait = MIN_REQUEST_INTERVAL_SECONDS - (now - LAST_REQUEST_MONOTONIC)
                if wait > 0:
                    time.sleep(wait)
            LAST_REQUEST_MONOTONIC = time.monotonic()
            try:
                status, html = _get(ARCHIVE.format(day))
                statuses.append(status)
                break
            except _RateLimited as exc:
                statuses.append(429)
                if attempt >= RATE_LIMIT_MAX_RETRIES:
                    _BLOCKED_STATUS = 429
                    LAST_FETCH_RECEIPT.update(
                        status="rate_limited_retryable",
                        http_statuses=statuses,
                        rate_limit_retries=rate_limit_retries,
                        reason="bounded same-transport retries exhausted",
                    )
                    raise cffi_http.SourceDenied(429) from None

                retry_after = exc.retry_after
                # If the provider asks us to wait longer than this short inline
                # budget, defer rather than retrying early or holding the daily
                # capture job open. The next official capture is later still.
                if retry_after is not None and retry_after > RATE_LIMIT_MAX_INLINE_WAIT_SECONDS:
                    _BLOCKED_STATUS = 429
                    LAST_FETCH_RECEIPT.update(
                        status="rate_limited_retryable",
                        http_statuses=statuses,
                        rate_limit_retries=rate_limit_retries,
                        retry_after_seconds=retry_after,
                        reason="Retry-After exceeds inline retry budget; deferred",
                    )
                    raise cffi_http.SourceDenied(429) from None

                delay = max(
                    MIN_REQUEST_INTERVAL_SECONDS,
                    retry_after if retry_after is not None else RATE_LIMIT_FALLBACK_SECONDS,
                )
                rate_limit_retries += 1
                LAST_FETCH_RECEIPT.update(
                    status="rate_limit_retrying",
                    http_statuses=statuses,
                    rate_limit_retries=rate_limit_retries,
                    retry_after_seconds=retry_after,
                    retry_wait_seconds=delay,
                )
                time.sleep(delay)
        LAST_FETCH_RECEIPT["http_statuses"] = statuses
        if status in (404, 410):
            LAST_FETCH_RECEIPT["status"] = "empty"
            return []
        if status != 200:
            raise RuntimeError(f"HTTP {status}")
        # Feedinco's normal rendered pages include Cloudflare's auxiliary
        # challenge-platform script; the dated event-card structure is the
        # content contract, and parse_page fails closed if that content is absent.
        rows = parse_page(html, day)
        if not rows:
            raise RuntimeError("no Feedinco prediction cards in HTTP 200 page")
        _archive_raw(day, html)
        LAST_FETCH_RECEIPT.update(status="ok", rows=len(rows))
        return rows
    except cffi_http.SourceDenied as exc:
        _BLOCKED_STATUS = exc.status
        if LAST_FETCH_RECEIPT.get("status") != "rate_limited_retryable":
            LAST_FETCH_RECEIPT.update(status="blocked", http_statuses=[exc.status])
        raise
    except Exception:
        if LAST_FETCH_RECEIPT.get("status") != "blocked":
            LAST_FETCH_RECEIPT["status"] = "error"
        raise


def diagnostics() -> dict:
    return dict(LAST_FETCH_RECEIPT)
