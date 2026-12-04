"""Authenticated transport for operator-owned, public-source fetch relays.

The relay is transport only: callers still validate provider JSON/schema.  A
POST body keeps the shared token out of URLs, proxy logs, and referrers.
"""
from __future__ import annotations

import json
import os
import urllib.request
import urllib.error
from typing import Iterator

URLS_ENV = "EDGE_FACTORY_RELAY_URLS"
TOKEN_ENV = "EDGE_FACTORY_RELAY_TOKEN"
MAX_RESPONSE_BYTES = 12 * 1024 * 1024


def configured() -> bool:
    return bool(os.environ.get(URLS_ENV, "").strip() and os.environ.get(TOKEN_ENV, "").strip())


def _urls() -> list[str]:
    return [url.strip() for url in os.environ.get(URLS_ENV, "").split(",") if url.strip()]


def fetches(source_url: str, *, timeout: int = 40,
            diagnostics: list[str] | None = None) -> Iterator[tuple[str, bytes]]:
    """Yield validated relay responses in configured order.

    Individual relay failures are skipped so Cloudflare and Apps Script form
    independent egress paths.  The exact source URL must be echoed by the
    relay; an HTTP success with the wrong provenance is rejected.
    """
    token = os.environ.get(TOKEN_ENV, "").strip()
    if not token or not _urls():
        if diagnostics is not None:
            diagnostics.append("relay_not_configured")
        return
    payload = json.dumps({"token": token, "url": source_url}).encode()
    for index, relay_url in enumerate(_urls(), 1):
        try:
            request = urllib.request.Request(
                relay_url,
                data=payload,
                method="POST",
                headers={"Content-Type": "application/json", "User-Agent": "EdgeFactory/1.0"},
            )
            with urllib.request.urlopen(request, timeout=timeout) as response:
                raw = response.read(MAX_RESPONSE_BYTES + 1)
            if len(raw) > MAX_RESPONSE_BYTES:
                raise ValueError("relay response exceeds size limit")
            envelope = json.loads(raw.decode("utf-8", "replace"))
            if not isinstance(envelope, dict) or envelope.get("source_url") != source_url:
                raise ValueError("relay source URL mismatch")
            status_value = envelope.get("status")
            try:
                status = int(status_value) if not isinstance(status_value, bool) else 0
            except (TypeError, ValueError):
                status = 0
            if 100 <= status <= 599 and status != 200:
                if diagnostics is not None:
                    diagnostics.append(f"relay_{index}=upstream_{status}")
                continue
            if status != 200 or not isinstance(envelope.get("body"), str):
                raise ValueError("relay upstream failure")
            yield relay_url, envelope["body"].encode()
        except Exception as exc:
            if diagnostics is not None:
                # Never include URLs, response bodies, exception strings or
                # relay tokens in logs. A Worker returns an upstream status in
                # its error envelope; only use it when provenance matches.
                detail = "transport_error"
                if isinstance(exc, urllib.error.HTTPError):
                    detail = f"http_{exc.code}"
                    try:
                        raw = exc.read(MAX_RESPONSE_BYTES + 1)
                        envelope = json.loads(raw.decode("utf-8", "replace")) if len(raw) <= MAX_RESPONSE_BYTES else None
                        if isinstance(envelope, dict) and envelope.get("source_url") == source_url:
                            status = envelope.get("status")
                            if type(status) is int and 100 <= status <= 599:
                                detail += f"_upstream_{status}"
                    except Exception:  # diagnostics must never interrupt relay failover
                        pass
                elif isinstance(exc, ValueError):
                    detail = "invalid_response"
                diagnostics.append(f"relay_{index}={detail}")
            continue
