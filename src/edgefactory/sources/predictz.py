"""PredictZ adapter — Cloudflare-protected, cracked via curl_cffi safari17_0.

URL: https://www.predictz.com/predictions/YYYYMMDD/   (archive reaches ~2026-01-01)
Per match: predicted outcome + scoreline ("Home 2-1"), 1X2 odds, league.
No probabilities — prediction is categorical. Settle by joining scores from
forebet/statarea/zulubet on (date, norm(home), norm(away)).
"""
from __future__ import annotations

import re
import json
import os
import urllib.request
import urllib.error
from datetime import date as local_date

from edgefactory.sources import public_relay

from .cffi_http import SourceDenied, get as cffi_get, is_challenge_body

MIN_DATE = "2026-01-01"  # archive serves nothing before ~this

_BLOCK = re.compile(r'(?=<div class="pttr ptcnt">)')
_LEAGUE = re.compile(r'<div class="pttd ptlg">.*?<h2><a[^>]*>([^<]+)</a></h2>', re.S)
_GAME = re.compile(r'class="pttd ptgame"><a[^>]*>([^<]+?) v ([^<]+?)</a>')
_PRED = re.compile(r'ptpredboxsml">([^<]+)<')
_ODDS = re.compile(r'class="pttd ptodds"><a[^>]*>([\d.]+)</a>')


def _parse_pred(text: str) -> tuple[str | None, str | None]:
    """'Home 2-1' -> ('home', '2-1'); 'Draw 1-1' -> ('draw', '1-1')."""
    m = re.match(r"(Home|Draw|Away)\s*([\d-]*)", text.strip())
    if not m:
        return None, None
    return m.group(1).lower(), m.group(2) or None


# Cloudflare interstitials are detected by the shared marker check in
# cffi_http (is_challenge_body): a protection-layer body is the source
# answering "no", not a prediction page.


class PredictZDenied(RuntimeError):
    """PredictZ explicitly refused the request (HTTP 401/403/429 or challenge).

    Terminal under docs/operator/SOURCES.md stop-on-denial policy: callers must
    not retry with another identity or escalate to relays/browser rendering.
    ``reason`` carries only a bounded classification (``http_<code>`` or
    ``challenge_page``) - never a URL, header or response body.
    """

    def __init__(self, reason: str):
        self.reason = reason
        super().__init__(f"predictz: source denied ({reason}); stop-on-denial policy forbids alternate transports")


def _challenge_body(html: str) -> bool:
    return is_challenge_body(html)


def _validate_html(html: str | None) -> str:
    # An empty response is not evidence of an empty slate. Raise so _get
    # tries configured relays and local_backfill leaves failures retryable.
    if not html or not html.strip():
        raise RuntimeError("predictz: empty response")
    lower = html.lower()
    if "predictz" not in lower and "pttr ptcnt" not in lower:
        raise RuntimeError("predictz: brand marker missing")
    # A branded challenge or shell is not a usable prediction page. Validate
    # before accepting a transport so a broken direct response can fall back
    # to the configured relays, rather than failing only after _get returns.
    if not any(row["pick"] for row in _parse(html, "")):
        raise RuntimeError("predictz: no usable predictions; empty slate not verified")
    return html


def _direct_error(exc: Exception) -> str:
    """Bounded classification of a direct-transport failure. Never raw bodies."""
    if str(exc) == "predictz: no usable predictions; empty slate not verified":
        return "direct=no_usable_predictions"
    if str(exc) == "predictz: empty response":
        return "direct=empty_or_not_found"
    if str(exc) == "predictz: brand marker missing":
        return "direct=invalid_page"
    status = re.search(r"\bHTTP ([1-5][0-9]{2})\b", str(exc))
    if status:
        return f"direct=http_{status.group(1)}"
    return "direct=transport_error"


def _get(url: str) -> str:
    errors: list[str] = []
    # Denials terminate before any fallback is considered: an explicit
    # 401/403/429 (or a challenge interstitial) is the source refusing this
    # client, and relays/browser rendering exist to render pages the source
    # refuses to serve (docs/operator/SOURCES.md: "No solver, paid proxy or
    # silent alternate transport"). Transport failures below are different:
    # there the source never answered, so the configured relays remain the
    # operator's opted-in path.
    try:
        html = cffi_get(url)
    except SourceDenied as exc:
        raise PredictZDenied(f"http_{exc.status}") from None
    except Exception as exc:  # noqa: BLE001 - fall through to independent relays
        errors.append(_direct_error(exc))
    else:
        if html and _challenge_body(html):
            raise PredictZDenied("challenge_page")
        try:
            return _validate_html(html)
        except Exception as exc:  # noqa: BLE001 - fall through to independent relays
            errors.append(_direct_error(exc))
    relay_errors: list[str] = []
    for _, raw in public_relay.fetches(url, diagnostics=relay_errors):
        try:
            return _validate_html(raw.decode("utf-8", "replace"))
        except Exception:  # noqa: BLE001 - try next configured relay
            # Relay URLs may carry sensitive details; never include them.
            errors.append("relay=invalid_or_empty_predictions")
    errors.extend(relay_errors)
    if (os.environ.get("EDGE_FACTORY_PREDICTZ_BROWSER", "").lower() == "on"
            and url.endswith(f"/predictions/{local_date.today():%Y%m%d}/")):
        try:
            return _validate_html(_browser_get(url))
        except BrowserRelayError as exc:
            errors.append(f"browser={exc.reason}")
        except Exception:  # fail closed without leaking relay URL, token or response
            errors.append("browser=unavailable_or_invalid")
    raise RuntimeError(f"PredictZ GET failed {url}: {', '.join(errors)}")


# Fixed vocabulary only: never log arbitrary response bodies or exception text.
_BROWSER_ERRORS = frozenset({
    "source_not_allowed", "missing_binding", "browser_quota_exhausted",
    "daily_budget_used", "budget_check_failed", "navigation_rejected",
    "invalid_or_oversized_body", "no_prediction_markup", "browser_fetch_failed",
})


class BrowserRelayError(RuntimeError):
    def __init__(self, reason: str):
        self.reason = reason
        super().__init__(reason)


def _browser_get(url: str) -> str:
    """Call each operator relay's explicit, opt-in browser operation in turn.

    The 2026-12 PredictZ outage showed the browser fallback is only as good as
    its first relay: ``_urls()`` may list several relays with different egress
    (datacenter vs residential), and a relay that cannot render the page must
    not stop the others from trying. Errors stay classified and aggregated;
    relay URLs and tokens are never logged.
    """
    relays = list(public_relay._urls())
    token = os.environ.get(public_relay.TOKEN_ENV, "").strip()
    if not relays or not token:
        raise RuntimeError("browser relay not configured")
    payload = json.dumps({"token": token, "operation": "predictz_browser", "url": url}).encode()
    reasons: list[str] = []
    for relay in relays:
        request = urllib.request.Request(relay, data=payload, method="POST",
                                         headers={"Content-Type": "application/json"})
        # Longer than the worker's 20-second navigation timeout; allows browser
        # acquisition and envelope transfer. No automatic retries per relay.
        try:
            with urllib.request.urlopen(request, timeout=70) as response:
                raw = response.read(public_relay.MAX_RESPONSE_BYTES + 1)
        except urllib.error.HTTPError as exc:
            # Read only the small, structured Worker error envelope. Do not log
            # arbitrary error strings, URLs, response bodies, or credentials.
            reason = "unavailable_or_invalid"
            try:
                with exc:
                    raw_error = exc.read(4097)
                if len(raw_error) <= 4096:
                    error = json.loads(raw_error.decode("utf-8"))
                    if (isinstance(error, dict)
                            and error.get("operation") == "predictz_browser"
                            and error.get("transport") == "cloudflare_browser_rendering"
                            and error.get("error") in _BROWSER_ERRORS):
                        reason = error["error"]
                        status = error.get("status")
                        if (reason == "navigation_rejected" and error.get("source_url") == url
                                and type(status) is int and 100 <= status <= 599):
                            reason += f"_upstream_{status}"
            except (ValueError, TypeError, OSError):
                pass
            reasons.append(reason)
            continue
        if len(raw) > public_relay.MAX_RESPONSE_BYTES:
            raise ValueError("browser envelope too large")
        try:
            envelope = json.loads(raw.decode("utf-8", "replace"))
        except ValueError:
            raise ValueError("invalid browser envelope") from None
        if not isinstance(envelope, dict) or (
            envelope.get("operation") != "predictz_browser"
            or envelope.get("transport") != "cloudflare_browser_rendering"
            or envelope.get("source_url") != url
            or envelope.get("final_url") != url
            or envelope.get("status") != 200
            or not isinstance(envelope.get("body"), str)
        ):
            # A relay that answers but breaks the envelope contract is an
            # operator misconfiguration, not a transport outage: fail fast on
            # the same request rather than replaying it at every other relay.
            raise ValueError("invalid browser envelope")
        return envelope["body"]
    raise BrowserRelayError(";".join(reasons) if reasons else "unavailable_or_invalid")


def _parse(html: str, date: str) -> list[dict]:
    out = []
    league = None
    # league headers appear in the chunk BEFORE each table's rows
    for chunk in _BLOCK.split(html):
        lm = _LEAGUE.findall(chunk)
        game = _GAME.search(chunk)
        if game:
            pred_m = _PRED.search(chunk)
            odds = _ODDS.findall(chunk)
            sel, score = _parse_pred(pred_m.group(1)) if pred_m else (None, None)
            out.append(
                {
                    "date": date,
                    "league": league,
                    "home": game.group(1).strip(),
                    "away": game.group(2).strip(),
                    "pick": sel,
                    "pred_score": score,
                    "odd1": float(odds[0]) if len(odds) > 0 else None,
                    "oddx": float(odds[1]) if len(odds) > 1 else None,
                    "odd2": float(odds[2]) if len(odds) > 2 else None,
                }
            )
        if lm:
            league = lm[-1].strip().removesuffix(" Tips")
    return out


def fetch_day(date: str) -> list[dict]:
    if date < MIN_DATE:
        return []
    ymd = date.replace("-", "")
    html = _get(f"https://www.predictz.com/predictions/{ymd}/")
    return _parse(html, date)


COLUMNS = ["date", "league", "home", "away", "pick", "pred_score",
           "odd1", "oddx", "odd2"]
