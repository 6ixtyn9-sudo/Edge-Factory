"""PredictZ adapter — Cloudflare-protected, cracked via curl_cffi safari17_0.

URL: https://www.predictz.com/predictions/YYYYMMDD/   (archive reaches ~2026-01-01)
Per match: predicted outcome + scoreline ("Home 2-1"), 1X2 odds, league.
No probabilities — prediction is categorical. Settle by joining scores from
forebet/statarea/zulubet on (date, norm(home), norm(away)).
"""
from __future__ import annotations

import re

from edgefactory.sources import public_relay

from .cffi_http import get as cffi_get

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


def _get(url: str) -> str:
    errors: list[str] = []
    try:
        return _validate_html(cffi_get(url))
    except Exception as exc:  # noqa: BLE001 - fall through to independent relays
        # cffi_http includes an upstream HTTP code, but not all error strings
        # are safe to log. Emit only bounded classifications, never raw bodies.
        status = re.search(r"\bHTTP ([1-5][0-9]{2})\b", str(exc))
        if status:
            errors.append(f"direct=http_{status.group(1)}")
        elif str(exc) == "predictz: no usable predictions; empty slate not verified":
            errors.append("direct=no_usable_predictions")
        elif str(exc) == "predictz: empty response":
            errors.append("direct=empty_or_not_found")
        elif str(exc) == "predictz: brand marker missing":
            errors.append("direct=invalid_page")
        else:
            errors.append("direct=transport_error")
    relay_errors: list[str] = []
    for _, raw in public_relay.fetches(url, diagnostics=relay_errors):
        try:
            return _validate_html(raw.decode("utf-8", "replace"))
        except Exception:  # noqa: BLE001 - try next configured relay
            # Relay URLs may carry sensitive details; never include them.
            errors.append("relay=invalid_or_empty_predictions")
    errors.extend(relay_errors)
    raise RuntimeError(f"PredictZ GET failed {url}: {', '.join(errors)}")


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
