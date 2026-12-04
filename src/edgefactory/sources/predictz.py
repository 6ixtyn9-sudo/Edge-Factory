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
    return html


def _get(url: str) -> str:
    errors: list[str] = []
    try:
        return _validate_html(cffi_get(url))
    except Exception as exc:  # noqa: BLE001 - fall through to independent relays
        errors.append(f"direct={type(exc).__name__}")
    for relay_name, raw in public_relay.fetches(url):
        try:
            return _validate_html(raw.decode("utf-8", "replace"))
        except Exception as exc:  # noqa: BLE001 - try next configured relay
            errors.append(f"operator:{relay_name}={type(exc).__name__}")
    raise RuntimeError(f"PredictZ GET failed {url}: {', '.join(errors)}")


def fetch_day(date: str) -> list[dict]:
    if date < MIN_DATE:
        return []
    ymd = date.replace("-", "")
    html = _get(f"https://www.predictz.com/predictions/{ymd}/")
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
    # A branded response alone cannot distinguish an empty slate from a
    # changed layout or challenge page. Keep the date retryable rather than
    # silently declaring a successful capture with no usable predictions.
    if not out or not any(row["pick"] for row in out):
        raise RuntimeError("predictz: no usable predictions; empty slate not verified")
    return out


COLUMNS = ["date", "league", "home", "away", "pick", "pred_score",
           "odd1", "oddx", "odd2"]
