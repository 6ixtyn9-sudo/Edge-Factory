"""SoccerPredictions.net capture-forward probability feed.

The dated archive is a short rolling window (scouting measured 2026-11-24 as
available and 2026-11-23 as gone on 2026-12-10). This adapter intentionally
uses only one aggregate page per requested date: no match-detail crawling.
Scores are retained as provider observations, but settlement uses the
warehouse's independent results donor. The source is vote-eligible only through
post-Forebet candidate contracts; its tip odds are never 1X2 prices.
"""
from __future__ import annotations

import math
import re
import urllib.error
import urllib.request
from datetime import date as _date
from html.parser import HTMLParser

from . import cffi_http

BASE = "https://www.soccerpredictions.net"
ARCHIVE = BASE + "/predictions/date/{}"
TODAY_URL = BASE + "/today-football-predictions"
HEADERS = {
    "User-Agent": "EdgeFactory/1.0",
    "Accept": "text/html,application/xhtml+xml",
    "Accept-Language": "en",
}

LAST_FETCH_RECEIPT: dict[str, object] = {}


def _number(value: str | None) -> float | None:
    try:
        number = float(value) if value is not None else None
    except (TypeError, ValueError):
        return None
    return number if number is not None and math.isfinite(number) and number >= 0 else None


def _score(text: str) -> tuple[int | None, int | None]:
    match = re.search(r"(?<!\d)(\d{1,2})\s*[-:]\s*(\d{1,2})(?!\d)", text)
    return (int(match.group(1)), int(match.group(2))) if match else (None, None)


class _PredictionRows(HTMLParser):
    """Small event parser for the documented ``.comp`` / ``li.fx`` shape."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.league = None
        self.heading = None
        self.heading_skip = 0
        self.row = None
        self.sink = None
        self.context_stack: list[tuple[str, str | None]] = []
        self.p_text = None
        self.rows: list[dict] = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        classes = set(attrs.get("class", "").split())
        if tag == "a" and "comp-h" in classes and self.row is None:
            self.heading = []
            self.heading_skip = 0
        elif self.heading is not None and tag == "small":
            self.heading_skip += 1
        if tag == "li" and "data-odds" in attrs and self.row is None:
            self.row = {
                "tip_odds": _number(attrs.get("data-odds")),
                "league": self.league,
                "home": "", "away": "", "event_id": None,
                "kickoff": "", "probabilities": [], "tip": "", "result": "",
            }
        if self.row is None:
            return
        field = None
        if tag == "a" and "teams" in classes:
            self.row["event_id"] = self._event_id(attrs.get("href", ""))
            field = "teams"
        elif tag == "span" and "ko" in classes:
            field = "kickoff"
        elif tag == "span" and "p" in classes:
            self.p_text = []
            self.context_stack.append((tag, self.sink))
            self.sink = "probability"
        elif tag == "span" and "tip" in classes:
            field = "tip"
        elif tag == "span" and "res" in classes:
            field = "result"
        if field:
            self.context_stack.append((tag, self.sink))
            self.sink = field

    @staticmethod
    def _event_id(href: str) -> str | None:
        match = re.search(r"-(\d+)(?:\D*)$", href)
        return match.group(1) if match else None

    def handle_endtag(self, tag):
        if self.heading is not None and tag == "small" and self.heading_skip:
            self.heading_skip -= 1
        if self.row is not None and tag == "span" and self.sink == "probability":
            # A span.p wraps its nested <b>; normalize the captured full text.
            text = " ".join(self.p_text or ())
            match = re.search(r"\b(1|X|2)\s*(\d{1,3})\s*%", text, re.IGNORECASE)
            if match:
                value = int(match.group(2))
                if value <= 100:
                    self.row["probabilities"].append((match.group(1).upper(), value))
            self.p_text = None
            self.sink = self.context_stack.pop()[1] if self.context_stack else None
        elif self.row is not None and self.context_stack and self.context_stack[-1][0] == tag:
            self.sink = self.context_stack.pop()[1]
        if tag == "a" and self.heading is not None and self.row is None:
            self.league = " ".join("".join(self.heading).split()) or None
            self.heading = None
        if tag == "li" and self.row is not None:
            self._finish_row()

    def handle_data(self, data):
        if self.heading is not None and not self.heading_skip:
            self.heading.append(data)
        if self.row is None or self.sink is None:
            return
        value = data.strip()
        if not value:
            return
        if self.sink == "probability":
            self.p_text.append(value)
        elif self.sink == "teams":
            if not self.row["home"]:
                self.row["home"] = value
            else:
                self.row["away"] += (" " if self.row["away"] else "") + value
        elif self.sink == "kickoff":
            self.row["kickoff"] += value
        else:
            self.row[self.sink] += (" " if self.row[self.sink] else "") + value

    def _finish_row(self):
        row, self.row = self.row, None
        probs = dict(row.pop("probabilities"))
        vector = [probs.get(key) for key in ("1", "X", "2")]
        if (not row["home"] or not row["away"]
                or not re.fullmatch(r"\d{2}:\d{2}", row["kickoff"])
                or any(value is None for value in vector)
                or not 95 <= sum(vector) <= 105):
            return
        row.update(p1=probs["1"], px=probs["X"], p2=probs["2"])
        hs, gs = _score(row.pop("result"))
        row["hs"], row["gs"] = hs, gs
        row["tip"] = row["tip"].strip() or None
        self.rows.append(row)


def parse_page(html: str, requested_date: str) -> list[dict]:
    parser = _PredictionRows()
    parser.feed(html)
    return [dict(row, date=requested_date) for row in parser.rows]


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
            raw = response.read(5_000_001)
            if len(raw) > 5_000_000:
                raise RuntimeError("response exceeds size limit")
            return status, raw.decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        if exc.code in cffi_http.DENIAL_STATUSES:
            raise cffi_http.SourceDenied(exc.code) from None
        if exc.code in (404, 410):
            return exc.code, ""
        raise RuntimeError(f"HTTP {exc.code}") from None


def fetch_day(day: str) -> list[dict]:
    """Fetch today's board or one past aggregate archive page.

    Future dates are an honest no-op. Archive 404/410 is a completed absence;
    malformed/empty 200 content is retryable and never recorded as empty.
    """
    global LAST_FETCH_RECEIPT
    target = _date.fromisoformat(day)
    today = _date.today()
    LAST_FETCH_RECEIPT = {"date": day, "status": "not_fetched", "http_statuses": []}
    if target > today:
        LAST_FETCH_RECEIPT = {"date": day, "status": "empty", "http_statuses": []}
        return []
    url = TODAY_URL if target == today else ARCHIVE.format(day)
    try:
        status, html = _get(url)
        LAST_FETCH_RECEIPT["http_statuses"] = [status]
        if status in (404, 410):
            LAST_FETCH_RECEIPT["status"] = "empty"
            return []
        if status != 200:
            raise RuntimeError(f"HTTP {status}")
        lowered = html.lower()
        if "data-odds" not in lowered or "teams" not in lowered:
            raise RuntimeError("prediction-listing marker missing")
        rows = parse_page(html, day)
        if not rows:
            raise RuntimeError("no valid prediction rows in HTTP 200 page")
        LAST_FETCH_RECEIPT.update(status="ok", rows=len(rows))
        return rows
    except cffi_http.SourceDenied as exc:
        LAST_FETCH_RECEIPT.update(status="blocked", http_statuses=[exc.status])
        raise
    except Exception:
        LAST_FETCH_RECEIPT["status"] = "error"
        raise


def diagnostics() -> dict:
    return dict(LAST_FETCH_RECEIPT)


COLUMNS = [
    "date", "kickoff", "league", "home", "away", "event_id",
    "p1", "px", "p2", "tip", "tip_odds", "hs", "gs",
]
