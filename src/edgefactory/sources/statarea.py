"""Statarea adapter — best solo model. Archive reaches 2015-2017!

URL: https://old.statarea.com/predictions/YYYY-MM-DD
Per match: 1x2 probs, HT 1x2 probs, OU 1.5/2.5/3.5 probs, FT+HT result
in a tooltip cell: '<span class="tool">2:4<span class="tip">Half time results: 0:0</span></span>'.
"""
from __future__ import annotations

import hashlib
import re
import urllib.error
import urllib.request

from . import cffi_http, public_relay

LAST_FETCH_RECEIPT: dict[str, object] = {}
_CHALLENGE_MARKERS = (
    "captcha",
    "verify you are human",
    "checking your browser",
    "security verification",
    "access denied",
    "cf-chl-",
)

HEADERS = {"User-Agent": "EdgeFactory/1.0", "Accept": "text/html,application/xhtml+xml"}

BASE_URL = "https://old.statarea.com/predictions/"
MAX_RESPONSE_BYTES = 6_000_000
LAST_DIAGNOSTICS: dict[str, object] = {"status": "not_run", "http_statuses": []}

_HOST = re.compile(r'results_t\.php\?team_host=([^"]+?)\s*"\s*>([^<]+)</a>&nbsp;-')
_GUEST = re.compile(r'results_t\.php\?team_host=([^"]+?)\s*"\s*>([^<]+)</a></td>')
_PCT = re.compile(r"align=\"center\">(\d+)%</td>")
_RESULT = re.compile(
    r'class="tool">(\d+):(\d+)<span class="tip">Half time results: (\d+):(\d+)'
)
_RESULT_PLAIN = re.compile(r'width="40" align="center"[^>]*>\s*(\d+):(\d+)\s*<')
_LEAGUE = re.compile(r"&nbsp<b>([^<]+)</b>")
_TIME = re.compile(r'<td width="35" align="center">(\d{2}:\d{2})</td>')
_TIPS = re.compile(r"images/prd([12X])\.gif")


def _parse_page(html: str, date: str) -> list[dict]:
    """Parse one listing page; the transport layer validates it before use."""
    out = []
    league = None
    chunks = re.split(r'(?=<td width="35" align="center">\d{2}:\d{2}</td>)', html)
    for chunk in chunks:
        lm = _LEAGUE.findall(chunk)
        host = _HOST.search(chunk)
        guest = _GUEST.search(chunk)
        if host is None or guest is None:
            if lm:
                league = lm[-1].strip()
            continue
        pcts = _PCT.findall(chunk)
        if len(pcts) < 9:
            if lm:
                league = lm[-1].strip()
            continue
        res = _RESULT.search(chunk)
        if res:
            hs, gs, hths, htgs = (int(res.group(i)) for i in range(1, 5))
        else:
            rp = _RESULT_PLAIN.search(chunk)
            hs, gs = (int(rp.group(1)), int(rp.group(2))) if rp else (None, None)
            hths = htgs = None
        t = _TIME.search(chunk)
        tips = _TIPS.findall(chunk)
        values = [float(x) for x in pcts[:9]]
        out.append({
            "date": date,
            "time": t.group(1) if t else None,
            "league": league,
            "home": host.group(2).strip(),
            "away": guest.group(2).strip(),
            "home_full": host.group(1).strip(),
            "away_full": guest.group(1).strip(),
            "tip": "".join(tips) or None,
            "p1": values[0], "px": values[1], "p2": values[2],
            "p1_ht": values[3], "px_ht": values[4], "p2_ht": values[5],
            "p_o15": values[6], "p_o25": values[7], "p_o35": values[8],
            "hs": hs, "gs": gs, "ht_hs": hths, "ht_gs": htgs,
        })
        if lm:
            league = lm[-1].strip()
    return out


class _ProtectionPage(RuntimeError):
    """Challenge content is terminal for this fetch, even when status is 200."""


def _validated_listing(html: str, date: str) -> list[dict]:
    """Reject chrome/shell pages before they can masquerade as an empty day."""
    lower = html.lower()
    if any(marker in lower for marker in _CHALLENGE_MARKERS) or cffi_http.is_challenge_body(html):
        raise _ProtectionPage("challenge/interstitial page")
    if "statarea" not in lower:
        raise RuntimeError("Statarea brand marker missing")
    rows = _parse_page(html, date)
    if not rows:
        raise RuntimeError("no validated prediction rows in HTTP 200 page")
    return rows


def _record_error(exc: BaseException) -> str:
    text = " ".join(str(exc).split())
    return f"{type(exc).__name__}: {text[:180]}" if text else type(exc).__name__


def _urllib_get(url: str) -> tuple[int, str]:
    request = urllib.request.Request(url, headers=HEADERS)
    try:
        with urllib.request.urlopen(request, timeout=40) as response:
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


def _cffi_get(url: str, identity: str) -> tuple[int, str]:
    from curl_cffi import requests as cr
    response = cr.get(url, impersonate=identity, timeout=40,
                      headers={"User-Agent": HEADERS["User-Agent"],
                               "Accept-Language": "en-US,en;q=0.9"})
    status = int(response.status_code)
    if status in cffi_http.DENIAL_STATUSES:
        raise cffi_http.SourceDenied(status)
    if status in (404, 410):
        return status, ""
    if status != 200:
        raise RuntimeError(f"HTTP {status}")
    raw = response.content
    if len(raw) > MAX_RESPONSE_BYTES:
        raise RuntimeError("response exceeds size limit")
    return status, response.text


def _empty_day(date: str, status: int) -> list[dict]:
    global LAST_FETCH_RECEIPT, LAST_DIAGNOSTICS
    LAST_FETCH_RECEIPT = {"url": BASE_URL + date, "date": date, "status": status}
    LAST_DIAGNOSTICS = {"status": "empty", "http_statuses": [status], "rows": 0}
    return []


def fetch_day(date: str, retries: int = 3) -> list[dict]:
    """Fetch a validated listing through a bounded, stop-on-denial ladder.

    A shell or challenge served with HTTP 200 is a transport/content failure,
    not a successful empty slate. Only 404/410 is recorded as a completed
    absence. An explicit 401/403/429 is terminal and never advances the ladder.
    """
    global LAST_FETCH_RECEIPT, LAST_DIAGNOSTICS
    url = BASE_URL + date
    LAST_FETCH_RECEIPT = {"url": url, "date": date, "status": "not_fetched"}
    statuses: list[int] = []
    errors: list[str] = []
    transports = [("urllib", lambda: _urllib_get(url))]
    for identity in (cffi_http.IMPERSONATE, cffi_http.FALLBACK):
        transports.append((f"curl_cffi:{identity}",
                           lambda identity=identity: _cffi_get(url, identity)))
    limit = max(1, min(int(retries), len(transports)))
    for name, request in transports[:limit]:
        try:
            status, html = request()
            statuses.append(status)
            LAST_FETCH_RECEIPT = {
                "url": url, "date": date, "status": status,
                "bytes": len(html.encode("utf-8")),
                "sha256": hashlib.sha256(html.encode("utf-8")).hexdigest(),
                "transport": name,
            }
            if status in cffi_http.DENIAL_STATUSES:
                raise cffi_http.SourceDenied(status)
            if status in (404, 410):
                return _empty_day(date, status)
            if status != 200:
                raise RuntimeError(f"HTTP {status}")
            try:
                rows = _validated_listing(html, date)
            except _ProtectionPage as exc:
                LAST_DIAGNOSTICS = {"status": "blocked", "http_statuses": statuses,
                                    "rows": 0, "errors": [_record_error(exc)]}
                raise
            except Exception as exc:
                errors.append(f"{name}={_record_error(exc)}")
                # A non-challenge shell is not an explicit source denial;
                # continue only to the next bounded ordinary transport.
                continue
            LAST_DIAGNOSTICS = {"status": "ok", "http_statuses": statuses,
                                "rows": len(rows)}
            return rows
        except cffi_http.SourceDenied as exc:
            LAST_FETCH_RECEIPT = {"url": url, "date": date, "status": exc.status,
                                  "transport": name}
            LAST_DIAGNOSTICS = {"status": "blocked", "http_statuses": [exc.status],
                                "rows": 0}
            raise
        except _ProtectionPage:
            raise
        except Exception as exc:
            errors.append(f"{name}={_record_error(exc)}")
    # Operator relays are last-resort transports only after ordinary transports
    # failed without an explicit denial. public_relay is told to stop after
    # any observed 401/403/429 and never rotate past that upstream refusal.
    relay_diagnostics: list[str] = []
    for relay_name, raw in public_relay.fetches(
        url, diagnostics=relay_diagnostics, stop_on_denial=True, max_relays=2
    ):
        html = raw.decode("utf-8", "replace")
        statuses.append(200)
        try:
            rows = _validated_listing(html, date)
        except _ProtectionPage as exc:
            LAST_DIAGNOSTICS = {"status": "blocked", "http_statuses": statuses,
                                "rows": 0, "errors": [_record_error(exc)]}
            raise
        except Exception as exc:
            errors.append(f"operator_relay={_record_error(exc)}")
            continue
        LAST_FETCH_RECEIPT = {
            "url": url, "date": date, "status": 200,
            "bytes": len(raw), "sha256": hashlib.sha256(raw).hexdigest(),
            "transport": "operator_relay",
        }
        LAST_DIAGNOSTICS = {"status": "ok", "http_statuses": statuses,
                            "rows": len(rows)}
        return rows
    denied = re.search(r"(?:upstream_|http_)(401|403|429)", " ".join(relay_diagnostics))
    if denied:
        code = int(denied.group(1))
        LAST_DIAGNOSTICS = {"status": "blocked", "http_statuses": [code],
                            "rows": 0, "errors": relay_diagnostics}
        raise cffi_http.SourceDenied(code)
    errors.extend(relay_diagnostics)
    LAST_DIAGNOSTICS = {"status": "error", "http_statuses": statuses,
                        "rows": 0, "errors": errors}
    raise RuntimeError("Statarea page unavailable or unvalidated: " + "; ".join(errors))


def diagnostics() -> dict:
    """Minimal safe receipt for local_backfill's retryable-zero contract."""
    return dict(LAST_DIAGNOSTICS)


COLUMNS = [
    "date", "time", "league", "home", "away", "home_full", "away_full", "tip",
    "p1", "px", "p2", "p1_ht", "px_ht", "p2_ht", "p_o15", "p_o25", "p_o35",
    "hs", "gs", "ht_hs", "ht_gs",
]
