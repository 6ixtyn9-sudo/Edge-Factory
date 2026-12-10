"""Feedinco current-calendar-year prediction-grid capture.

Only the server-rendered dated grid is in scope; preview/detail URLs are never
requested. The 2026 robots review documented in docs/operator/SOURCES.md allows
current-year /predictions/YYYY-MM-DD pages and disallows prior years. This
adapter fails closed at a year boundary until that rule is reviewed again.

The grid publishes a categorical tip and a confidence for that tip, not a
normalized 1X2 probability triple. Only unambiguous single-outcome 1X2 tips are
eligible as categorical candidate votes. Double-chance and totals tips remain
captured but are not converted into 1X2 votes. Feedinco odds price the published
tip and are never exposed as 1X2 prices. Embedded final scores are observations,
not settlement truth.
"""
from __future__ import annotations

import math
import re
import time
import urllib.error
import urllib.request
from datetime import date as _date
from html.parser import HTMLParser
from urllib.parse import unquote, urlparse

from . import cffi_http

BASE = "https://www.feedinco.com"
ARCHIVE = BASE + "/predictions/{}"
ROBOTS_REVIEWED_YEAR = 2026
ROBOTS_REVIEWED_AS_OF = "2026-12-10"
AUTHORIZED_BACKFILL_START = "2026-06-13"
HEADERS = {
    "User-Agent": "EdgeFactory/1.0",
    "Accept": "text/html,application/xhtml+xml",
    "Accept-Language": "en",
}
MAX_RESPONSE_BYTES = 5_000_000
MIN_REQUEST_INTERVAL_SECONDS = 1.0
LAST_REQUEST_MONOTONIC: float | None = None
LAST_FETCH_RECEIPT: dict[str, object] = {}


class _Node:
    __slots__ = ("tag", "attrs", "parent", "children", "parts")

    def __init__(self, tag: str, attrs: dict[str, str], parent: _Node | None):
        self.tag = tag
        self.attrs = attrs
        self.parent = parent
        self.children: list[_Node] = []
        self.parts: list[str | _Node] = []

    def text(self) -> str:
        values = [part if isinstance(part, str) else part.text() for part in self.parts]
        return " ".join(" ".join(values).split())


_VOID = frozenset({"area", "base", "br", "col", "embed", "hr", "img", "input",
                   "link", "meta", "param", "source", "track", "wbr"})


class _Tree(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.root = _Node("document", {}, None)
        self.stack = [self.root]
        self.preview_nodes: list[_Node] = []

    def handle_starttag(self, tag, attrs):
        node = _Node(tag.lower(), {k.lower(): v or "" for k, v in attrs}, self.stack[-1])
        self.stack[-1].children.append(node)
        self.stack[-1].parts.append(node)
        href = node.attrs.get("href", "")
        if node.tag == "a" and _prediction_href(href):
            self.preview_nodes.append(node)
        if node.tag not in _VOID:
            self.stack.append(node)

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag.lower() not in _VOID:
            self.handle_endtag(tag)

    def handle_endtag(self, tag):
        tag = tag.lower()
        for index in range(len(self.stack) - 1, 0, -1):
            if self.stack[index].tag == tag:
                del self.stack[index:]
                break

    def handle_data(self, data):
        if data.strip():
            self.stack[-1].parts.append(data.strip())


def _prediction_href(href: str) -> tuple[str, str] | None:
    path = urlparse(href).path
    match = re.fullmatch(r"/predictions/(\d{4}-\d{2}-\d{2})/([^/]+)", path)
    if not match:
        return None
    slug = unquote(match.group(2)).lower()
    if "-vs-" not in slug or "prediction" not in slug:
        return None
    return match.group(1), slug


def _teams_from_slug(slug: str) -> tuple[str, str] | None:
    slug = re.sub(r"-prediction(?:-[a-z0-9-]+)?$", "", slug)
    home, marker, away = slug.partition("-vs-")
    if not marker or not home or not away:
        return None
    # The URL slug is only a fallback name source when the page's team labels
    # are not separately marked; identity normalization is performed downstream.
    pretty = lambda value: " ".join(part.capitalize() for part in value.split("-") if part)
    return pretty(home), pretty(away)


def _label_value(text: str, label: str, next_labels: tuple[str, ...]) -> str | None:
    boundary = "|".join(re.escape(value) for value in next_labels)
    match = re.search(rf"\b{re.escape(label)}\s*:?\s*(.+?)(?=\s*(?:{boundary})\s*:?|$)",
                      text, re.IGNORECASE)
    return " ".join(match.group(1).split()).strip(" :|·") if match else None


def _decimal(value: str | None) -> float | None:
    if not value:
        return None
    match = re.search(r"(?<!\d)(\d{1,3}(?:[.,]\d{1,3})?)(?!\d)", value)
    if not match:
        return None
    try:
        number = float(match.group(1).replace(",", "."))
    except ValueError:
        return None
    return number if math.isfinite(number) else None


def _confidence(value: str | None) -> float | None:
    if not value or not re.search(r"%", value):
        return None
    number = _decimal(value)
    return number if number is not None and 0 <= number <= 100 else None


def _team_key(value: str) -> str:
    return "".join(re.findall(r"[a-z0-9]+", value.casefold()))


def _single_outcome_pick(tip: str | None, home: str, away: str) -> str | None:
    if not tip:
        return None
    raw = " ".join(tip.casefold().split()).strip(" .,:;!")
    # Do not collapse double-chance shorthand into one 1X2 outcome.
    if raw in {"1x", "x1", "12", "21", "x2", "2x", "double chance"}:
        return None
    if raw in {"1", "home", "home win", "home wins", "home team to win"}:
        return "home"
    if raw in {"x", "draw", "tie", "draw no bet"}:
        return "draw" if raw != "draw no bet" else None
    if raw in {"2", "away", "away win", "away wins", "away team to win"}:
        return "away"
    if "draw" in raw or raw == "x":
        return "draw"
    cleaned = re.sub(r"\b(?:to win|win|wins|winner|will win|fc)\b", " ", raw)
    cleaned_key = _team_key(cleaned)
    home_key, away_key = _team_key(home), _team_key(away)
    if cleaned_key and cleaned_key == home_key:
        return "home"
    if cleaned_key and cleaned_key == away_key:
        return "away"
    # Explicitly handle common "Home Win"/"Away Win" forms without guessing
    # from a substring that might match both teams.
    if re.search(r"\bhome\b", raw) and re.search(r"\bwin\b", raw):
        return "home"
    if re.search(r"\baway\b", raw) and re.search(r"\bwin\b", raw):
        return "away"
    return None


def _score_pair(text: str, home: str, away: str) -> tuple[int | None, int | None]:
    # The day grid can show settled scores inline. Use them only when they sit
    # between the two fixture names; never infer settlement from tip result text.
    h = re.escape(" ".join(home.split())).replace(r"\ ", r"\s+")
    a = re.escape(" ".join(away.split())).replace(r"\ ", r"\s+")
    pattern = rf"{h}\s+(\d{{1,2}})\s+(?:vs?\.?|[-–])\s*(\d{{1,2}})\s+{a}"
    match = re.search(pattern, text, re.IGNORECASE)
    if not match:
        return None, None
    return int(match.group(1)), int(match.group(2))


def parse_page(html: str, requested_date: str) -> list[dict]:
    """Parse only day-grid cards linked to their dated preview; no detail fetch.

    The parser requires a dated preview link, a recognizable Tip label, a
    Chance percentage, and teams embedded in that preview slug. Layout drift
    raises rather than turning a full HTML 200 into a false empty slate.
    """
    tree = _Tree()
    tree.feed(html)
    cards: list[dict] = []
    seen: set[tuple[str, str]] = set()
    for preview in tree.preview_nodes:
        target = _prediction_href(preview.attrs.get("href", ""))
        if not target or target[0] != requested_date:
            continue
        pair = _teams_from_slug(target[1])
        if not pair:
            continue
        home, away = pair
        node = preview
        while node is not None:
            preview_count = sum(
                1 for child in _walk(node)
                if child.tag == "a" and _prediction_href(child.attrs.get("href", ""))
            )
            text = node.text()
            tip = _label_value(text, "Tip", ("Odds", "Chance", "Preview"))
            chance = _confidence(_label_value(text, "Chance", ("Preview",)))
            odds_text = _label_value(text, "Odds", ("Chance", "Preview"))
            if preview_count == 1 and tip and chance is not None:
                kickoff_match = re.search(r"(?<!\d)(\d{1,2}:\d{2})(?!\d)", text)
                score = _score_pair(text, home, away)
                identity = (_team_key(home), _team_key(away))
                if identity not in seen:
                    seen.add(identity)
                    cards.append({
                        "date": requested_date,
                        "kickoff": kickoff_match.group(1) if kickoff_match else None,
                        "league": None,
                        "home": home,
                        "away": away,
                        "tip": tip,
                        "pick": _single_outcome_pick(tip, home, away),
                        "tip_odds": _decimal(odds_text),
                        "chance": chance,
                        "p_pick": chance / 100.0,
                        "hs": score[0],
                        "gs": score[1],
                    })
                break
            node = node.parent
    if not cards and tree.preview_nodes:
        raise RuntimeError("Feedinco dated preview links found but no complete prediction cards parsed")
    return cards


def _walk(root: _Node):
    yield root
    for child in root.children:
        yield from _walk(child)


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
        if exc.code in cffi_http.DENIAL_STATUSES:
            raise cffi_http.SourceDenied(exc.code) from None
        if exc.code in (404, 410):
            return exc.code, ""
        raise RuntimeError(f"HTTP {exc.code}") from None


def fetch_day(day: str) -> list[dict]:
    """Fetch a single current-year grid; deny prior years and future dates.

    No request is made for dates outside the current calendar year. At the next
    year boundary operators must re-check robots and update the reviewed-year
    constant before another dated page can be requested.
    """
    global LAST_FETCH_RECEIPT, LAST_REQUEST_MONOTONIC
    target = _date.fromisoformat(day)
    today = _date.today()
    LAST_FETCH_RECEIPT = {"date": day, "status": "not_fetched", "http_statuses": []}
    if target > today:
        LAST_FETCH_RECEIPT["status"] = "empty"
        return []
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
        now = time.monotonic()
        if LAST_REQUEST_MONOTONIC is not None:
            wait = MIN_REQUEST_INTERVAL_SECONDS - (now - LAST_REQUEST_MONOTONIC)
            if wait > 0:
                time.sleep(wait)
        LAST_REQUEST_MONOTONIC = time.monotonic()
        status, html = _get(ARCHIVE.format(day))
        LAST_FETCH_RECEIPT["http_statuses"] = [status]
        if status in (404, 410):
            LAST_FETCH_RECEIPT["status"] = "empty"
            return []
        if status != 200:
            raise RuntimeError(f"HTTP {status}")
        if cffi_http.is_challenge_body(html):
            raise RuntimeError("challenge body returned with HTTP 200")
        if not re.search(r"/predictions/\d{4}-\d{2}-\d{2}/[^\"']+-prediction", html, re.I):
            raise RuntimeError("dated Feedinco prediction-card marker missing")
        rows = parse_page(html, day)
        if not rows:
            raise RuntimeError("no valid Feedinco prediction cards in HTTP 200 page")
        LAST_FETCH_RECEIPT.update(status="ok", rows=len(rows))
        return rows
    except cffi_http.SourceDenied as exc:
        LAST_FETCH_RECEIPT.update(status="blocked", http_statuses=[exc.status])
        raise
    except Exception:
        if LAST_FETCH_RECEIPT.get("status") != "blocked":
            LAST_FETCH_RECEIPT["status"] = "error"
        raise


def diagnostics() -> dict:
    return dict(LAST_FETCH_RECEIPT)


COLUMNS = ["date", "kickoff", "league", "home", "away", "tip", "pick",
           "tip_odds", "chance", "p_pick", "hs", "gs"]
