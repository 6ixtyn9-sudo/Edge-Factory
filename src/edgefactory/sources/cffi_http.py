"""Shared curl_cffi fetcher for Cloudflare-protected sources.

KEY INTEL (2026-06-11): predictz/windrawwin block chrome124/chrome131/edge101
impersonation (403) but ACCEPT safari17_0 and firefox133. Don't change without
re-testing.

Stop-on-denial policy (docs/operator/SOURCES.md, README.md): an explicit
401/403/429 is the source refusing THIS client. Retrying with a different
impersonation fingerprint or escalating to an alternate transport is a denial
bypass, so :class:`SourceDenied` is raised immediately - no further attempts,
no sleep-and-rotate. Transport-level failures (timeouts, 5xx, resets) are not
denials and keep the bounded retry, and 404/410 still mean "no such page".
"""
from __future__ import annotations

import time

from curl_cffi import requests as cr

IMPERSONATE = "safari17_0"
FALLBACK = "firefox133"

# Explicit refusals. 429 is a rate-limit denial: respect it and stop; the next
# scheduled capture may try again through the same ordinary transport.
DENIAL_STATUSES = frozenset({401, 403, 429})

# Cloudflare interstitial markers. A body matching these is the protection
# layer answering, not a content page: treating it as usable evidence (or
# forwarding it to another transport) would be a denial bypass.
CHALLENGE_MARKERS = (
    "just a moment",
    "cf-browser-verification",
    "challenge-platform",
    "cf_chl_",
    "attention required",
)


def is_challenge_body(html: str | None) -> bool:
    if not html:
        return False
    lower = html.lower()
    return any(marker in lower for marker in CHALLENGE_MARKERS)


class SourceDenied(RuntimeError):
    """The source explicitly refused this client (401/403/429).

    Terminal for the calling fetch: callers must not retry with a different
    identity or fall back to relays/proxies/browser rendering. Carries only
    the numeric status - never a URL, header or response body.
    """

    def __init__(self, status: int):
        self.status = int(status)
        super().__init__(f"source denied: HTTP {self.status}")


def get(url: str, retries: int = 3, timeout: int = 25) -> str | None:
    """GET with browser impersonation. Returns text or None for 404-ish."""
    last = None
    for attempt in range(retries):
        imp = IMPERSONATE if attempt < 2 else FALLBACK
        try:
            r = cr.get(url, impersonate=imp, timeout=timeout,
                       headers={"Accept-Language": "en-US,en;q=0.9"})
            if r.status_code in (404, 410):
                return None
            if r.status_code in DENIAL_STATUSES:
                # A refusal is an answer, not a transport hiccup: raising
                # here (instead of recording and rotating) is what makes the
                # denial terminal across every consumer of this module.
                raise SourceDenied(r.status_code)
            if r.status_code == 200:
                return r.text
            last = f"HTTP {r.status_code}"
        except SourceDenied:
            raise
        except Exception as e:  # noqa: BLE001
            last = f"{type(e).__name__}"
        time.sleep(1.5 * (attempt + 1))
    raise RuntimeError(f"GET {url} failed after {retries} tries: {last}")
