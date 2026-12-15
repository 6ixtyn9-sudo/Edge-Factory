#!/usr/bin/env python3
"""Preserve append-only Phase 5 evidence across cache restore and Git races.

The daily workflow's cache is an optimization, not the source of truth. Before
restoring the remaining tracked localdata, this helper unions the cached and
committed Phase 5 JSONL ledgers. At persistence time it resolves append-only
Phase 5 JSONL conflicts and one deliberately narrow financial case: an
upstream ENH settlement proven to be exactly one step ahead of a stale replay.
Every other financial conflict is left intact for an explicit warning and the
workflow artifact fallback.
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import math
import os
import re
import stat
import subprocess
import sys
import time
import zlib
from datetime import date
from pathlib import Path
from typing import Any

# The workflow invokes this script directly without PYTHONPATH.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
from edgefactory.util import (archive_dated_artifacts, dated_archive_path, dated_artifact_path, cited_paths,
                              ticket_receipt_files, ticket_receipt_path, ticket_receipt_bytes,
                              compact_ticket_receipts, write_ticket_receipt,
                              read_ticket_receipt, freeze_timestamp_matches, encode_ticket_receipt_files)

APPEND_ONLY_JSONL_IDS = {
    "localdata/phase5_shadow/rows.jsonl": "row_id",
    "localdata/phase5_shadow/attempts.jsonl": "attempt_id",
    "localdata/phase5_activation/mutation_receipts.jsonl": "receipt_sha256",
}
PHASE5_ROWS_PATH = "localdata/phase5_shadow/rows.jsonl"
PHASE5_ROWS_ARCHIVE_DIR = "localdata/phase5_shadow/rows_archive"
# Raw records remain available in the runner cache and recovery artifact. Git
# stores deterministic, date-partitioned gzip chunks instead of one ever-growing
# blob. The uncompressed cap keeps even incompressible chunks below GitHub's
# per-file limit with a generous margin.
PHASE5_ROW_CHUNK_BYTES = 16 * 1024 * 1024
PHASE5_ROW_MAX_COMPRESSED_BYTES = 45 * 1024 * 1024
PHASE5_ROW_ARCHIVE_RE = re.compile(
    r"^localdata/phase5_shadow/rows_archive/rows_(\d{4}-\d{2}-\d{2}|undated)_\d{4}\.jsonl\.gz$"
)
PHASE5_CLEAN_EXCLUDES = (
    "/localdata/archive/",
    "/localdata/phase5_shadow/",
    "/localdata/phase5_activation/",
    "/localdata/phase5_reconciliation/",
    "/localdata/card_enrich_call_ledger.jsonl",
    "/localdata/card_enrich_shadow_*.json",
    "/localdata/scored_candidate_shadow_*.jsonl",
    "/localdata/*_decision*.json",
)


class EvidenceMergeError(RuntimeError):
    """An append-only evidence file cannot be merged without ambiguity."""


def _run(
    repo: Path,
    *args: str,
    check: bool = False,
    env: dict[str, str] | None = None,
    input_data: bytes | None = None,
) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", *args],
        cwd=repo,
        input=input_data,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=check,
        env=env,
    )


def _decode_output(value: bytes) -> str:
    return value.decode("utf-8", errors="replace").strip()


def _append_only_identity_field(path: str) -> str | None:
    identity = APPEND_ONLY_JSONL_IDS.get(path)
    if identity is not None:
        return identity
    if PHASE5_ROW_ARCHIVE_RE.fullmatch(path):
        return "row_id"
    return None


def _decode_archived_rows(payload: bytes, *, path: str) -> bytes:
    try:
        return gzip.decompress(payload)
    except (OSError, EOFError, zlib.error) as exc:
        raise EvidenceMergeError(f"{path} is not a valid gzip row shard") from exc


def _encode_archived_rows(payload: bytes, *, path: str) -> bytes:
    encoded = gzip.compress(payload, compresslevel=6, mtime=0)
    if len(encoded) > PHASE5_ROW_MAX_COMPRESSED_BYTES:
        raise EvidenceMergeError(
            f"{path} compressed to {len(encoded)} bytes, above the safe shard limit"
        )
    return encoded


def _merge_persisted_jsonl_payloads(first: bytes, second: bytes, *, path: str) -> tuple[bytes, int]:
    """Merge raw or gzip-encoded approved evidence, preserving its wire format."""
    archived = bool(PHASE5_ROW_ARCHIVE_RE.fullmatch(path))
    if archived:
        first = _decode_archived_rows(first, path=path) if first else b""
        second = _decode_archived_rows(second, path=path) if second else b""
    merged, added = merge_jsonl_payloads(first, second, path=path)
    return (_encode_archived_rows(merged, path=path) if archived else merged), added


def _committed_localdata_files(repo: Path) -> frozenset:
    """localdata paths tracked by the current commit (not the index)."""
    result = _run(repo, "ls-tree", "-r", "--name-only", "-z", "HEAD", "--", "localdata")
    if result.returncode != 0:
        return frozenset()
    return frozenset(p for p in _decode_output(result.stdout).split("\0") if p)


def _compact_receipts(repo: Path):
    """Compaction tolerant of committed manifests whose shards are historical."""
    tracked = _committed_localdata_files(repo)
    return compact_ticket_receipts(
        repo / "localdata",
        committed=lambda p: p.relative_to(repo).as_posix() in tracked,
    )


def _parse_jsonl(payload: bytes, *, path: str) -> list[tuple[str, dict[str, Any], bytes]]:
    records: list[tuple[str, dict[str, Any], bytes]] = []
    for line_number, raw_line in enumerate(payload.splitlines(), start=1):
        if not raw_line.strip():
            continue
        try:
            value = json.loads(raw_line.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise EvidenceMergeError(
                f"{path} line {line_number} is not valid JSON; refusing evidence merge"
            ) from exc
        if not isinstance(value, dict):
            raise EvidenceMergeError(
                f"{path} line {line_number} is not a JSON object; refusing evidence merge"
            )
        records.append((raw_line.decode("utf-8"), value, raw_line))
    return records


def merge_jsonl_payloads(
    first: bytes,
    second: bytes,
    *,
    path: str,
) -> tuple[bytes, int]:
    """Return a stable, duplicate-free union; reject identity collisions.

    ``first`` remains the prefix (committed/upstream in current callers), then
    unseen rows from ``second`` are appended in their original order. Durable
    record IDs deduplicate byte-different encodings of the same event. If a
    record ID maps to different JSON objects, neither version is discarded.
    """
    identity_field = _append_only_identity_field(path)
    if identity_field is None:
        raise EvidenceMergeError(f"{path} is not an approved append-only Phase 5 ledger")

    output: list[bytes] = []
    seen: dict[str, dict[str, Any]] = {}
    added = 0
    for payload in (first, second):
        for original_line, record, raw_line in _parse_jsonl(payload, path=path):
            identifier = record.get(identity_field)
            identity = (
                f"{identity_field}:{identifier}"
                if identifier not in (None, "")
                else "line-sha256:" + hashlib.sha256(raw_line).hexdigest()
            )
            previous = seen.get(identity)
            if previous is not None:
                if previous != record:
                    raise EvidenceMergeError(
                        f"{path} has conflicting records for {identity}; preserving both inputs"
                    )
                continue
            seen[identity] = record
            output.append(original_line.encode("utf-8"))
            added += 1

    merged = b"" if not output else b"\n".join(output) + b"\n"
    return merged, added


def _head_blob(repo: Path, path: str) -> bytes:
    result = _run(repo, "show", f"HEAD:{path}")
    if result.returncode != 0 and Path(path).parent == Path("localdata"):
        archived = dated_archive_path(Path("localdata"), Path(path).name)
        if archived is not None:
            result = _run(repo, "show", f"HEAD:{archived.as_posix()}")
    return result.stdout if result.returncode == 0 else b""


def _checked_phase5_row_files(repo: Path) -> tuple[Path, Path, list[Path]]:
    repo = repo.resolve()
    localdata = repo / "localdata"
    shadow = localdata / "phase5_shadow"
    if shadow.is_symlink() or (shadow.exists() and not shadow.is_dir()):
        raise EvidenceMergeError("Phase 5 shadow path must be a real directory")
    if not shadow.resolve(strict=False).is_relative_to(localdata.resolve()):
        raise EvidenceMergeError("Phase 5 shadow directory escapes localdata")
    raw = shadow / "rows.jsonl"
    archive_dir = shadow / "rows_archive"
    if archive_dir.is_symlink() or (archive_dir.exists() and not archive_dir.is_dir()):
        raise EvidenceMergeError("Phase 5 row archive path must be a real directory")
    if not archive_dir.resolve(strict=False).is_relative_to(shadow.resolve(strict=False)):
        raise EvidenceMergeError("Phase 5 row archive directory escapes the shadow directory")
    if raw.is_symlink():
        raise EvidenceMergeError("Phase 5 raw rows ledger must not be a symlink")
    if raw.exists():
        metadata = raw.stat()
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1:
            raise EvidenceMergeError("Phase 5 raw rows ledger must be a single-link regular file")
    shards = []
    if archive_dir.exists():
        for shard in sorted(archive_dir.glob("rows_*.jsonl.gz")):
            relative = shard.relative_to(repo).as_posix()
            if not PHASE5_ROW_ARCHIVE_RE.fullmatch(relative):
                continue
            if shard.is_symlink():
                raise EvidenceMergeError(f"Phase 5 row shard must not be a symlink: {relative}")
            metadata = shard.stat()
            if not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1:
                raise EvidenceMergeError(
                    f"Phase 5 row shard must be a single-link regular file: {relative}"
                )
            if not shard.resolve().is_relative_to(archive_dir.resolve()):
                raise EvidenceMergeError(
                    f"Phase 5 row shard escapes its archive directory: {relative}"
                )
            shards.append(shard)
    return raw, archive_dir, shards


def _atomic_write(path: Path, payload: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.phase5-merge.tmp")
    with temporary.open("wb") as handle:
        handle.write(payload)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, path)


def _head_phase5_row_archive_blobs(repo: Path) -> dict[str, bytes]:
    listing = _run(
        repo, "ls-tree", "-r", "--name-only", "-z", "HEAD", "--", PHASE5_ROWS_ARCHIVE_DIR
    )
    if listing.returncode != 0:
        return {}
    blobs = {}
    for raw in listing.stdout.split(b"\0"):
        if not raw:
            continue
        relative = os.fsdecode(raw)
        if not PHASE5_ROW_ARCHIVE_RE.fullmatch(relative):
            continue
        result = _run(repo, "show", f"HEAD:{relative}")
        if result.returncode != 0:
            raise EvidenceMergeError(f"could not read committed Phase 5 shard {relative}")
        blobs[relative] = result.stdout
    return blobs


def merge_cached_phase5_evidence(repo: Path | str) -> dict[str, int]:
    """Rebuild the working JSONL ledger from legacy Git, shards and cache evidence."""
    repo = Path(repo).resolve()
    merged_counts: dict[str, int] = {}
    row_file, _archive_dir, cached_shards = _checked_phase5_row_files(repo)
    row_payloads = []
    legacy = _head_blob(repo, PHASE5_ROWS_PATH)
    if legacy:
        row_payloads.append(legacy)
    head_shards = _head_phase5_row_archive_blobs(repo)
    for relative, payload in sorted(head_shards.items()):
        row_payloads.append(_decode_archived_rows(payload, path=relative))
    for shard in cached_shards:
        relative = shard.relative_to(repo).as_posix()
        row_payloads.append(_decode_archived_rows(shard.read_bytes(), path=relative))
    cached_rows = row_file.read_bytes() if row_file.is_file() else b""
    if cached_rows:
        row_payloads.append(cached_rows)

    if row_payloads:
        merged = b""
        for payload in row_payloads:
            merged, _ = merge_jsonl_payloads(merged, payload, path=PHASE5_ROWS_PATH)
        if merged != cached_rows:
            _atomic_write(row_file, merged)
        merged_counts[PHASE5_ROWS_PATH] = len(_parse_jsonl(merged, path=PHASE5_ROWS_PATH))

    for relative, _identity_field in APPEND_ONLY_JSONL_IDS.items():
        if relative == PHASE5_ROWS_PATH:
            continue
        path = repo / relative
        cached = path.read_bytes() if path.exists() else b""
        committed = _head_blob(repo, relative)
        if not cached and not committed:
            continue
        merged, count = merge_jsonl_payloads(committed, cached, path=relative)
        if merged != cached:
            _atomic_write(path, merged)
        merged_counts[relative] = count
    return merged_counts


def _tracked_localdata_paths(repo: Path) -> list[str]:
    result = _run(repo, "ls-files", "-z", "--", "localdata/")
    if result.returncode != 0:
        raise RuntimeError(f"git ls-files failed: {_decode_output(result.stderr)}")
    return [os.fsdecode(path) for path in result.stdout.split(b"\0") if path]


MAIN_STATE = "localdata/auto_tickets_state.json"
# This file is intentionally outside ``localdata``: it must not become part of
# the cache payload which a failed restore just rejected.  A successful restore
# removes it; its presence is a second, process-independent publication guard.
RESTORE_FAILURE_SENTINEL = ".cache/phase5_restore_failed.json"


def _restore_failure_sentinel(repo: Path) -> Path:
    return repo / RESTORE_FAILURE_SENTINEL


def _record_restore_failure(repo: Path, error: Exception) -> None:
    marker = _restore_failure_sentinel(repo)
    head = _run(repo, "rev-parse", "HEAD")
    payload = {
        "schema": 1,
        "action": "restore",
        "recorded_at_epoch": time.time(),
        "head": _decode_output(head.stdout) if head.returncode == 0 else "unavailable",
        "error_type": type(error).__name__,
        "error": str(error),
    }
    try:
        _atomic_write(marker, json.dumps(payload, sort_keys=True, indent=2).encode())
    except OSError as marker_error:
        # The original evidence error is still authoritative, but publish the
        # failure to create the independent publication guard as well.
        print(f"::warning::could not write restore-failure sentinel: {marker_error}")


def _clear_restore_failure(repo: Path) -> None:
    marker = _restore_failure_sentinel(repo)
    try:
        marker.unlink(missing_ok=True)
    except OSError as error:
        raise RuntimeError(f"could not clear successful restore sentinel: {error}") from error


def _financial_rows(state):
    rows = {}
    for row in state.get("history", []):
        day = row["date"]
        if day in rows:
            raise EvidenceMergeError("duplicate financial bet-day")
        rows[day] = {k: row.get(k) for k in ("staked_pct", "returned_pct", "accas")}
    return rows


def _financial_fingerprint(state):
    """Bind a supersession to the full ledger, bank, positions and freeze locks.

    Descriptive floor tables and recovery receipts are not financial state.
    Do not reduce tickets to totals: different legs at equal stakes still differ.
    """
    fields = ("base_pct", "bank", "cycle_base", "history", "events",
              "open_slips", "frozen_by_date")
    payload = json.dumps({k: state.get(k) for k in fields}, sort_keys=True,
                         separators=(",", ":"), allow_nan=False).encode()
    return hashlib.sha256(payload).hexdigest()


def _acca_identity(acca: dict) -> tuple:
    """The money identity of one acca: stake, price and every priced leg.

    Numeric parts are rounded at the precision the ledger itself stores, so a
    re-rounded settling price (book-style ``round(prod, 2)``) is still the same
    bet, while different legs at equal stakes are still different bets.
    """
    return (
        round(float(acca.get("stake_pct") or 0.0), 4),
        round(float(acca.get("odds") or 0.0), 2),
        tuple(
            (str(leg.get("match") or ""), str(leg.get("pick") or ""),
             round(float(leg.get("odds") or 0.0), 3), str(leg.get("label") or ""))
            for leg in (acca.get("legs") or [])
        ),
    )


def _ledger_extends(new_rows: dict, old_rows: dict) -> bool:
    """True when every bet-day of `old_rows` survives unchanged or extended.

    Only the older days are inspected, so a committed ledger that carries days
    the cache never had is still a valid superset. This is the read-only
    direction used to decide that HEAD already contains the cache.
    """
    for day, original in old_rows.items():
        current = new_rows.get(day)
        if current is None:
            return False
        before = original.get("accas") or []
        after = current.get("accas") or []
        if after[:len(before)] != before or len(after) < len(before):
            return False
        extra = after[len(before):]
        for field, key in (("staked_pct", "stake_pct"),
                           ("returned_pct", "returned_pct")):
            expected = float(original.get(field) or 0.0) + sum(
                float(acca.get(key) or 0.0) for acca in extra)
            if abs(float(current.get(field) or 0.0) - expected) > 1e-3:
                return False
    return True


def _settlement_step(newer, older):
    """(settled_accas, draft_accas) when `newer` is one settlement step ahead.

    A settlement step is: the committed ledger, plus newly booked accas on days
    it already carries, plus (optionally) one brand-new bet-day; then every
    committed open position has to be accounted for exactly once -- either it
    was settled by one of those booked accas, or it is still open unchanged.
    Anything else that appears in the open book must be a fresh draft: a day
    that has already been bet cannot gain an unbooked position, and a frozen
    day cannot gain one at all.

    Returns None for anything that is not exactly that, so every refusal stays
    a refusal. The caller never trusts ``newer`` on a truthy result alone: it
    also requires the bank to move by exactly the booked delta.
    """
    unchanged = ("base_pct", "cycle_base", "events", "frozen_by_date",
                 "superseded_by_date")
    if any(newer.get(k) != older.get(k) for k in unchanged):
        return None
    old_rows, new_rows = _financial_rows(older), _financial_rows(newer)
    added: list[tuple[str, dict, bool]] = []      # (day, acca, brand_new_day)
    for day, old in old_rows.items():
        new = new_rows.get(day)
        if new is None:
            return None
        before = old.get("accas") or []
        after = new.get("accas") or []
        if after[:len(before)] != before:
            return None                      # an already-booked acca changed
        extra = after[len(before):]
        for field, key in (("staked_pct", "stake_pct"),
                           ("returned_pct", "returned_pct")):
            expected = float(old.get(field) or 0.0) + sum(
                float(acca.get(key) or 0.0) for acca in extra)
            if abs(float(new.get(field) or 0.0) - expected) > 1e-3:
                return None
        added.extend((day, acca, False) for acca in extra)
    for day, new in new_rows.items():
        if day in old_rows:
            continue
        accas = new.get("accas") or []
        if not accas:
            return None                      # a new bet-day is a settled card
        for field, key in (("staked_pct", "stake_pct"),
                           ("returned_pct", "returned_pct")):
            if abs(float(new.get(field) or 0.0)
                   - sum(float(acca.get(key) or 0.0) for acca in accas)) > 1e-3:
                return None
        added.extend((day, acca, True) for acca in accas)
    if not added or any(type(acca.get("won")) is not bool for _, acca, _ in added):
        return None

    committed: list[tuple[str, dict]] = []
    for slip in older.get("open_slips") or []:
        day = str(slip.get("date") or "")
        if not day:
            return None
        for acca in slip.get("accas") or []:
            committed.append((day, acca))

    settled: set[int] = set()
    for day, acca, new_day in added:
        identity = _acca_identity(acca)
        hits = [i for i, (cday, cacca) in enumerate(committed)
                if cday == day and i not in settled
                and _acca_identity(cacca) == identity]
        if new_day and len(hits) != 1:
            # A whole new bet-day may only book bets that were actually placed.
            # (A day the committed ledger already carries may be topped up by
            # settlements whose slip the ledger no longer lists.)
            return None
        if len(hits) > 1:
            return None                      # ambiguous position
        if hits:
            settled.add(hits[0])

    kept: set[int] = set()
    drafted = 0
    newest_day = max(old_rows) if old_rows else ""
    frozen = older.get("frozen_by_date") or {}
    for slip in newer.get("open_slips") or []:
        day = str(slip.get("date") or "")
        for acca in slip.get("accas") or []:
            same = [i for i, (cday, cacca) in enumerate(committed)
                    if cday == day and i not in kept and cacca == acca]
            if same:
                kept.add(same[0])
                continue
            if not day or day in frozen or (newest_day and day <= newest_day):
                return None                  # an unbooked position on a bet day
            drafted += 1
    if kept & settled or (kept | settled) != set(range(len(committed))):
        return None                          # a position vanished unbooked

    delta = sum(float(acca.get("returned_pct") or 0.0)
                - float(acca.get("stake_pct") or 0.0) for _, acca, _ in added)
    if not math.isfinite(delta):
        return None
    if abs(float(newer["bank"]) - float(older["bank"]) - delta) > 1e-3:
        return None                          # the bank did not move with the bets
    return len(settled), drafted


def _reviewed_financial_projection(repo, state):
    reviewed = _head_blob(repo, "Config/verified_results.json")
    if not reviewed:
        return state
    try:
        facts = json.loads(reviewed).get("rows", [])
        if not isinstance(facts, list) or any(not isinstance(r, dict) for r in facts):
            return state
    except (ValueError, AttributeError):
        return state
    import copy
    # Works for the workflow's plain `python scripts/phase5_persistence.py`
    # invocation as well as package imports; no PYTHONPATH/root assumption.
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from auto_tickets import regrade_verified_settlements
    projected = copy.deepcopy(state)
    lines = regrade_verified_settlements(projected, verified=facts)
    if lines:
        print("PHASE5_PERSISTENCE applied_HEAD_verified_regulation_correction")
        for line in lines:
            print(line)
    return projected


def _approved_cached_freeze(repo, relative, head, cache):
    """Recover ONLY a HEAD-authorized unpublished freeze, not arbitrary cache.

    This explicit one-shot approval is financial authority. Receipt hashes and
    run provenance corroborate its exact card; they never authorize a bank or
    history change. All ordinary unapproved cache conflicts still fail closed.
    """
    approval = (head.get("integrity_recovery") or {}).get("pending_cached_freeze")
    if not approval or approval.get("status") != "approved":
        return None
    day = approval["date"]
    head_locks, cache_locks = head.get("frozen_by_date") or {}, cache.get("frozen_by_date") or {}
    if day in head_locks:
        return None
    if day not in cache_locks:
        raise EvidenceMergeError(f"approved recovery requires the saved freeze for {day}; "
                                 "cache is missing/stale, refusing to rebuild")
    try:
        from datetime import datetime
        from zoneinfo import ZoneInfo
        import copy
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        from auto_tickets import effective_bank, ticket_card_identity
        lane = "main"
        prefix = "auto_tickets"
        # A published restore failure can identify an exact saved financial
        # snapshot even when its artifact cannot be downloaded for a literal
        # card approval. Bind BOTH snapshots; this is not a supersession:
        # all unchanged-money, lock, receipt and text checks below still apply.
        import re
        before_sha = approval.get("committed_financial_sha256")
        cache_sha = approval.get("cached_financial_sha256")
        for key, expected, state in (("committed", before_sha, head), ("cached", cache_sha, cache)):
            if expected is not None and (not isinstance(expected, str)
                    or not re.fullmatch(r"[0-9a-f]{64}", expected)
                    or _financial_fingerprint(state) != expected):
                raise ValueError(f"{key} financial snapshot differs from the explicit approval")
        if cache_sha is not None and before_sha is None:
            raise ValueError("cached snapshot approval must also bind the committed snapshot")
        lock = cache_locks[day]
        stamp = datetime.fromisoformat(lock["frozen_at"])
        if (lock.get("final") is not True or stamp.utcoffset() is None
                or stamp.astimezone(ZoneInfo("Africa/Johannesburg")).strftime("%Y-%m-%dT%H:%M")
                != approval["frozen_minute"]
                or day in (head.get("superseded_by_date") or {})
                or (repo / "localdata" / f"{prefix}_{day}.frozen").exists()
                or b"FROZEN AT " in (_head_blob(repo, f"localdata/{prefix}_{day}.txt") or b"")):
            raise ValueError("freeze lock is outside the approved recovery")
        if {d: v for d, v in cache_locks.items() if d != day} != head_locks:
            raise ValueError("other freeze locks changed")
        for field in ("base_pct", "bank", "cycle_base", "history", "events", "superseded_by_date"):
            if cache.get(field) != head.get(field):
                raise ValueError(f"unapproved financial change: {field}")
        outside = lambda state: [s for s in state.get("open_slips", []) if s.get("date") != day]
        if outside(cache) != outside(head):
            raise ValueError("other open positions changed")
        slips = [s for s in cache.get("open_slips", []) if s.get("date") == day]
        if len(slips) != 1 or not slips[0].get("accas"):
            raise ValueError("missing or duplicate approved frozen slip")
        plan = slips[0]["accas"]
        inventory = [[[l["match"], l["pick"], l["market"], l["odds"]]
                      for l in a["legs"]] for a in plan]
        if "card" in approval:
            if inventory != approval["card"]:
                raise ValueError("card differs from the explicitly approved run output")
        elif cache_sha is None or before_sha is None:
            raise ValueError("recovery requires an explicit card or both exact financial snapshots")
        free = effective_bank(head, exclude_date=day)
        expected = round(free * .25 / len(plan), 4)
        if (not math.isfinite(free) or free <= 0
                or any(not math.isfinite(float(a["stake_pct"])) or a["stake_pct"] <= 0
                       or abs(a["stake_pct"] - expected) > .0002
                       or abs(a["odds"] - round(math.prod(l["odds"] for l in a["legs"]), 2)) > .0001
                       for a in plan)
                or not math.isfinite(slips[0]["staked_pct"])
                or abs(slips[0]["staked_pct"] - sum(a["stake_pct"] for a in plan)) > .0002):
            raise ValueError("frozen stakes do not reconcile to the unchanged bank/day cap")
        receipts = []
        for path in ticket_receipt_files(repo / "localdata", prefix):
            if path.name.removesuffix(".gz") != f"{prefix}_{day}_decision.json":
                continue
            payload = read_ticket_receipt(path)
            digest = payload.pop("sha256")
            if hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":"),
                                         allow_nan=False).encode()).hexdigest() != digest:
                raise ValueError("recovery receipt hash mismatch")
            if payload.get("status") != "frozen":
                continue  # An older draft alias is not the recovered freeze.
            context, provenance = payload["context"], payload["execution_provenance"]
            identity = ticket_card_identity(plan)
            equivalent = lambda a, b: json.dumps(a, sort_keys=True) == json.dumps(b, sort_keys=True)
            if (payload.get("schema") != 1 or context["lane"] != lane or context["date"] != day
                    or str(provenance.get("run_id")) != str(approval["source_run_id"])
                    or provenance.get("checkout_head_at_capture") != approval["source_head"]
                    or not freeze_timestamp_matches(lock["frozen_at"], context["build_at"])
                    or context["bank_total"] != head["bank"] or abs(context["bank_eff"] - free) > .0002
                    or not equivalent(identity, ticket_card_identity(payload["plan"]))
                    or not equivalent(identity, payload["card_identity"])):
                raise ValueError("frozen receipt does not corroborate the approved state/run")
            receipts.append(digest)
        if not receipts or len(set(receipts)) != 1:
            raise ValueError("missing or divergent frozen recovery receipts")
        text = (repo / "localdata" / f"{prefix}_{day}.txt").read_text()
        footer = f"FROZEN AT {stamp.astimezone(ZoneInfo('Africa/Johannesburg')):%H:%M} - FINAL"
        if footer not in text or any(not any(l["match"] in line and f"@ {l['odds']:.2f}" in line
                                            for line in text.splitlines()) for a in plan for l in a["legs"]):
            raise ValueError("saved frozen text does not match the recovered positions")
        retained = copy.deepcopy(head)
        retained.update(open_slips=copy.deepcopy(cache["open_slips"]), frozen_by_date=copy.deepcopy(cache_locks))
        retained["integrity_recovery"]["pending_cached_freeze"].update(
            status="recovered", receipt_sha256=receipts[0], recovered_financial_sha256=_financial_fingerprint(retained))
        print(f"PHASE5_PERSISTENCE validated_approved_cached_freeze lane={lane} date={day} "
              f"source_run={approval['source_run_id']}; bank/history unchanged")
        return json.dumps(retained, indent=2).encode()
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
        raise EvidenceMergeError(f"approved cached freeze recovery refused: {exc}") from exc


def _carry_committed_history_results(head, cache):
    """Carry HEAD's audit-only None-to-result fills into an otherwise stale cache.

    Only confirmed settled accas and byte-equivalent frozen leg metadata match.
    No known result is overwritten, no cache claim changes HEAD, and every
    financial/placement/freeze check still runs on the full projected state.
    """
    import copy

    projected = copy.deepcopy(cache)
    by_day = {row["date"]: row for row in head.get("history", [])}
    for row in projected.get("history", []):
        committed = by_day.get(row["date"], {})
        for acca, prior in zip(row.get("accas") or [], committed.get("accas") or []):
            if type(prior.get("won")) is not bool or acca.get("won") is not prior["won"]:
                continue
            for leg, known in zip(acca.get("legs") or [], prior.get("legs") or []):
                if leg.get("result") is not None or known.get("result") not in ("win", "loss"):
                    continue
                if ({k: v for k, v in leg.items() if k != "result"}
                        == {k: v for k, v in known.items() if k != "result"}):
                    leg["result"] = known["result"]
    return projected


def _retain_financial_state(repo, relative=MAIN_STATE):
    """Cache is never allowed to reset/truncate durable ticket finance.

    A verified extension can survive checkout. Conflicts/new unmergeable stakes
    stop restoration for investigation instead of silently choosing a bank.
    """
    blob = _head_blob(repo, relative)
    if not blob:
        return None
    head = json.loads(blob)
    path = repo / relative
    if not path.exists():
        _approved_cached_freeze(repo, relative, head, {})  # Pending recovery must not silently rebuild.
        return json.dumps(_reviewed_financial_projection(repo, head), indent=2).encode()
    cache = json.loads(path.read_bytes())
    head = _reviewed_financial_projection(repo, head)
    cache = _reviewed_financial_projection(repo, cache)
    blob = json.dumps(head, indent=2).encode()
    hrows, crows = _financial_rows(head), _financial_rows(cache)
    for state in (head, cache):
        bank = state.get("bank")
        if isinstance(bank, bool) or not isinstance(bank, (int, float)) or not math.isfinite(bank):
            raise EvidenceMergeError("non-finite bank")
    approved = _approved_cached_freeze(repo, relative, head, cache)
    if approved is not None:
        return approved
    # A committed correction is not append-only (e.g. replacing a mistakenly
    # settled draft with the actually placed ticket). Only an explicit HEAD
    # receipt binding BOTH exact financial snapshots can supersede that cache.
    # Cached receipts are never trusted, and unknown positions cannot match.
    # Keep prior correction receipts immutable: an older cache can still be
    # restored on a long-lived runner after a newer recovery was published.
    recovery = head.get("integrity_recovery", {})
    if not isinstance(recovery, dict):
        raise EvidenceMergeError("invalid committed integrity recovery record")
    receipts = []
    legacy_receipt = recovery.get("cache_supersession")
    if legacy_receipt is not None:
        if not isinstance(legacy_receipt, dict):
            raise EvidenceMergeError("invalid committed cache supersession receipt")
        receipts.append(legacy_receipt)
    additional_receipts = recovery.get("cache_supersessions", [])
    if not isinstance(additional_receipts, list) or any(
            not isinstance(receipt, dict) for receipt in additional_receipts):
        raise EvidenceMergeError("invalid committed cache supersession receipt list")
    receipts.extend(additional_receipts)
    head_sha, cache_sha = _financial_fingerprint(head), _financial_fingerprint(cache)
    if any(receipt.get("schema") == 1
           and receipt.get("superseded_financial_sha256") == cache_sha
           and receipt.get("retained_financial_sha256") == head_sha
           for receipt in receipts):
        return blob
    # A committed audit backfill must not turn the unchanged cached money
    # ledger into a restore conflict. Exact approvals above still bind their
    # original snapshots; all checks below retain every financial field.
    cache = _carry_committed_history_results(head, cache)
    crows = _financial_rows(cache)
    cache_sha = _financial_fingerprint(cache)
    # A reversed unplaced settlement is not "new history" just because an old
    # cache has more rows. The committed reconciliation book is a durable
    # tombstone even if its original receipt file was later removed. Permit a
    # new settlement on that date ONLY for actual committed frozen positions.
    # Already-committed history is left untouched: this guard never retroactively
    # repairs money, and a legitimate later card on the same day may settle.
    for day, approval in (head.get("settled_reconciliations") or {}).items():
        if not isinstance(approval, dict) or approval.get("confirmed_none_placed") is not True:
            continue
        before = (hrows.get(day) or {}).get("accas") or []
        after = (crows.get(day) or {}).get("accas") or []
        if after[:len(before)] != before:
            continue  # Not an extension; existing conflict/rollback checks decide.
        added = after[len(before):]
        if not added:
            continue
        committed = [_acca_identity(a) for slip in head.get("open_slips") or []
                     if slip.get("date") == day for a in slip.get("accas") or []]
        for acca in added:
            identity = _acca_identity(acca)
            if day not in (head.get("frozen_by_date") or {}) or identity not in committed:
                raise EvidenceMergeError(
                    f"cached settlement on reconciled date {day} does not match "
                    "a committed frozen position; refusing to resurrect an unplaced bet")
            committed.remove(identity)  # One open position cannot settle twice.

    # Equal settled totals do not prove equal bets. Check full position metadata,
    # market/selection, freeze locks and cycle state BEFORE either extension path.
    # Unknown differences must fail closed; only the exact committed receipt
    # above can authorize replacing them. Cached receipts are never authoritative.
    # Pre-freeze plans are replaceable recommendations, not settled money.
    # Only discard cache draft differences when ALL other durable state is
    # identical. Locks from either input protect that date, including legacy
    # per-day markers; a missing lock must never unlock a committed ticket.
    def locked_positions(state):
        locks = set(head.get("frozen_by_date") or {}) | set(cache.get("frozen_by_date") or {})
        positions = state.get("open_slips") or []
        if any(not isinstance(p.get("date"), str) or not p["date"] for p in positions):
            raise EvidenceMergeError("divergent financial histories: undated position")
        return [p for p in positions if p["date"] in locks]

    other_fields = ("base_pct", "bank", "cycle_base", "history", "events",
                    "frozen_by_date", "superseded_by_date")
    if (cache.get("open_slips") != head.get("open_slips")
            and all(cache.get(k) == head.get(k) for k in other_fields)
            and locked_positions(cache) == locked_positions(head)):
        print("PHASE5_PERSISTENCE retained_committed_unfrozen_draft; bank/history/locks unchanged")
        return blob

    # Both lanes, one rule. A run settles the slips it just closed and then
    # drafts the next card; when the push that would have carried that step is
    # rejected, the cache ends up exactly one legitimate step ahead of HEAD.
    # Refusing that step is what wedged the 2026-10-26 run: restore raised on a
    # settlement plus a fresh draft, the workflow died at step one, and every
    # later run restored the same cache and hit the same wall. Accept the step,
    # but only after proving it is one: an exact ledger extension, every
    # committed position either settled by it or still open, and anything new
    # an unfrozen draft for a day that has not been bet yet.
    if cache_sha != head_sha:
        step = _settlement_step(cache, head)
        if step is not None:
            settled, drafted = step
            print("PHASE5_PERSISTENCE retained_cached_settlement_step; "
                  f"settled_accas={settled} draft_accas={drafted}")
            # Keep durable correction/approval metadata from HEAD even when the
            # cache carries the newer settled ledger and the next draft.
            retained = dict(head)
            retained.update(bank=cache["bank"], history=cache.get("history", []),
                            open_slips=cache.get("open_slips") or [])
            return json.dumps(retained, indent=2).encode()
    if cache_sha == head_sha:
        return blob
    # No position changed: the ledger alone decides, as it always has.
    position_fields = ("base_pct", "cycle_base", "events", "open_slips",
                       "frozen_by_date", "superseded_by_date")
    if all(cache.get(k) == head.get(k) for k in position_fields):
        if _ledger_extends(crows, hrows):
            delta = (sum(r["returned_pct"] - r["staked_pct"] for r in crows.values())
                     - sum(r["returned_pct"] - r["staked_pct"] for r in hrows.values()))
            if not math.isfinite(delta) or abs(cache["bank"] - head["bank"] - delta) > .001:
                raise EvidenceMergeError(
                    "cached bank does not reconcile to committed history")
            retained = dict(head)
            retained.update(bank=cache["bank"], history=cache.get("history", []))
            return json.dumps(retained, indent=2).encode()
        if _ledger_extends(hrows, crows):
            # Committed history is newer: the cache is a rollback, keep HEAD.
            return blob
    elif _settlement_step(head, cache) is not None:
        # HEAD is itself one settlement step ahead of the cache: the cache is
        # stale, and the committed ledger already books everything in it.
        return blob
    raise EvidenceMergeError(
        "divergent financial histories: different open positions, "
        "freeze locks or cycle state; no matching committed supersession receipt "
        f"(committed={head_sha}, cached={cache_sha})"
    )


def _receipt_payload_sha256(payload: dict) -> str:
    """Same canonical JSON digest, C-encode bounded subtrees instead of tokens.

    Never serialize the entire huge decision graph a second time. Each C call
    handles at most 512 values / 64 KiB of raw strings (except an individual
    scalar, which the standard encoder also emits whole). JSON-loaded keys are
    strings; separators, ordering, ASCII escaping and finite floats match the
    original signed-payload encoder exactly. Storage/part hashes remain separate.
    """
    def small(value):
        stack = [iter((value,))]
        nodes, chars = 0, 0
        while stack:
            try:
                item = next(stack[-1])
            except StopIteration:
                stack.pop()
                continue
            nodes += 1
            if nodes > 512:
                return False
            if isinstance(item, dict):
                chars += sum(len(k) for k in item)
                stack.append(iter(item.values()))
            elif isinstance(item, list):
                stack.append(iter(item))
            elif isinstance(item, str):
                chars += len(item)
            if chars > 65536:
                return False
        return True

    def encode(value):
        return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)

    def chunks(value):
        if small(value) or not isinstance(value, (dict, list)):
            yield encode(value)
        elif isinstance(value, dict):
            yield "{"
            for index, key in enumerate(sorted(value)):
                if index:
                    yield ","
                yield encode(key)
                yield ":"
                yield from chunks(value[key])
            yield "}"
        else:
            yield "["
            for start in range(0, len(value), 64):
                if start:
                    yield ","
                batch = value[start:start + 64]
                if small(batch):
                    yield encode(batch)[1:-1]
                else:
                    for index, item in enumerate(batch):
                        if index:
                            yield ","
                        yield from chunks(item)
            yield "]"

    hasher = hashlib.sha256()
    buffer = bytearray()
    for chunk in chunks(payload):
        buffer.extend(chunk.encode())
        if len(buffer) >= 1024 * 1024:
            hasher.update(buffer)
            buffer.clear()
    hasher.update(buffer)
    return hasher.hexdigest()


def _retain_ticket_decisions(repo: Path, financial_blobs: dict) -> dict[str, bytes]:
    """Keep cached frozen audit receipts when finance restore retains that freeze.

    Receipt bytes NEVER influence the financial restore. Divergent frozen
    receipts are retained as an artifact-visible conflict, never auto-merged.
    """
    retained = {}
    committed = _committed_localdata_files(repo)
    for prefix in ("auto_tickets",):
        for path in ticket_receipt_files(repo / "localdata", prefix):
            relative = path.relative_to(repo).as_posix()
            cached = path.read_bytes()
            receipt_started = time.monotonic()
            print(f"restore: checking receipt {path.name} ({len(cached)} stored header/stream bytes)", flush=True)
            # Resolve both layouts by logical receipt name, not storage suffix.
            name = path.name.removesuffix(".gz")
            canonical = ticket_receipt_path(repo / "localdata", name).relative_to(repo).as_posix()
            legacy = "localdata/" + name
            head_blob, head_relative = None, relative
            for alternative in dict.fromkeys((canonical, legacy)):
                result = _run(repo, "show", f"HEAD:{alternative}")
                if result.returncode == 0:
                    head_blob, head_relative = result.stdout, alternative
                    break
            try:
                # Seed the canonical destination with HEAD, even when HEAD is
                # legacy JSON and an untracked gzip alias survives git clean.
                # An authorized cached freeze below may upgrade only a draft.
                if head_blob is not None:
                    head_files = {}
                    def head_part(name):
                        part = str(Path(head_relative).with_name(name))
                        if part in committed:
                            result = _run(repo, "show", f"HEAD:{part}")
                            if result.returncode != 0:
                                raise ValueError(f"unreadable committed receipt part: {part}")
                            head_files[part] = result.stdout
                            return result.stdout
                        # Shards deliberately ride cache/artifacts, not Git.
                        # HEAD's manifest derives the name and pins the part's
                        # length/hash AND the complete compressed stream hash.
                        # ticket_receipt_bytes verifies all of those before any
                        # signed JSON is trusted below. Never accept arbitrary
                        # cache metadata, a different part, or a partial bundle.
                        # These unchanged cache-only files already survive clean;
                        # retaining another multi-GB in-memory copy is unnecessary.
                        return (repo / part).read_bytes()
                    head_raw = ticket_receipt_bytes(repo / head_relative, raw=head_blob,
                                                    read_part=head_part)
                    if head_relative == canonical:
                        # Keep the original compressed stream AND envelope,
                        # not a recompression dependent on this runner's zlib.
                        head_files[canonical] = head_blob
                        for destination, blob in head_files.items():
                            retained.setdefault(destination, blob)
                    else:
                        for destination, blob in encode_ticket_receipt_files(repo / canonical, head_raw).items():
                            retained.setdefault(destination.relative_to(repo).as_posix(), blob)
                # Identical storage still receives full signed-payload validation,
                # but never needs two decompressions/two giant JSON object graphs.
                same_storage = (head_blob is not None and head_relative == relative
                                and head_blob == cached and all(
                                    (repo / destination).read_bytes() == blob
                                    for destination, blob in head_files.items()))
                cached_parts = ({p: b for p, b in head_files.items() if p != canonical}
                                if same_storage else {})
                def cached_part(name):
                    part = path.with_name(name)
                    blob = part.read_bytes()
                    cached_parts[part.relative_to(repo).as_posix()] = blob
                    return blob
                candidate = json.loads(head_raw if same_storage else ticket_receipt_bytes(
                    path, raw=cached, read_part=cached_part))
                digest = candidate.pop("sha256")
                if _receipt_payload_sha256(candidate) != digest:
                    raise ValueError("cached decision receipt hash mismatch")
                expected_lane = "main" if prefix == "auto_tickets" else "enh"
                if (candidate["context"]["lane"] != expected_lane
                        or name != f"{prefix}_{candidate['context']['date']}_decision.json"):
                    raise ValueError("cached receipt filename/context mismatch")
                if same_storage:
                    continue  # exact HEAD bundle already retained, payload fully checked
                if head_blob is not None:
                    head = json.loads(head_raw)
                    if candidate["status"] != "frozen" or head.get("sha256") == digest:
                        continue
                    if head.get("status") == "frozen":
                        raise ValueError("divergent frozen decision receipts")
                    day = candidate["context"]["date"]
                    state_path = MAIN_STATE
                    state_blob = financial_blobs.get(state_path)
                    if state_blob is None:
                        state_blob = _run(repo, "show", f"HEAD:{state_path}").stdout
                    state = json.loads(state_blob)
                    freeze = (state.get("frozen_by_date") or {}).get(day) or {}
                    if not freeze_timestamp_matches(freeze.get("frozen_at"), candidate["context"]["build_at"]):
                        raise ValueError("cached receipt is not the independently retained financial freeze")
                if canonical in retained:
                    previous = json.loads(ticket_receipt_bytes(
                        repo / canonical, raw=retained[canonical],
                        read_part=lambda name: retained[str(Path(canonical).with_name(name))]))
                    if previous.get("status") == "frozen":
                        if candidate.get("status") != "frozen":
                            continue
                        if previous.get("sha256") != digest:
                            raise ValueError("divergent cached frozen decision receipts")
                        continue  # identical evidence cannot rewrite HEAD's frozen storage
                if relative == canonical:
                    retained.update(cached_parts)
                    retained[canonical] = cached
                else:
                    for destination, blob in encode_ticket_receipt_files(
                            repo / canonical, ticket_receipt_bytes(path)).items():
                        retained[destination.relative_to(repo).as_posix()] = blob
            except (OSError, EOFError, ValueError, KeyError, TypeError, AttributeError) as exc:
                # Keep HEAD authoritative and the differing cache bytes visible
                # to the report/artifact, without modifying bank or history.
                try:
                    evidence = ticket_receipt_bytes(path)
                except (OSError, EOFError, ValueError):
                    evidence = cached  # retain even malformed gzip/envelope bytes
                    # A HEAD restore may repair a corrupted content-addressed
                    # part at the same path. Preserve its actual damaged bytes
                    # first, just as legacy malformed gzip evidence is kept.
                    for part in path.parent.glob(path.name + ".part-*"):
                        damaged = part.read_bytes()
                        expected = part.name.rsplit(".part-", 1)[-1]
                        actual = hashlib.sha256(damaged).hexdigest()
                        if expected == actual:
                            continue
                        expected = hashlib.sha256(part.name.encode()).hexdigest()
                        backup = path.parent / f"receipt_part_conflict_{expected}_{actual}.bin.gz"
                        write_ticket_receipt(backup, damaged)
                conflict = ticket_receipt_path(repo / "localdata", name.removesuffix(".json")
                    + f"_cache_conflict_{hashlib.sha256(evidence).hexdigest()}.json")
                write_ticket_receipt(conflict, evidence)
                print(f"::warning::Ticket decision receipt conflict: {relative}: {exc}")
            finally:
                # Drop the prior receipt's decoded graphs BEFORE evaluating the
                # next receipt's JSON. Retain only the required compressed bytes.
                head_raw = head = candidate = previous = evidence = None
                print(f"restore: receipt check finished {path.name} ({time.monotonic() - receipt_started:.2f}s)", flush=True)
    return retained


def _validate_dated_claims(repo: Path | str) -> None:
    """Ensure every backing file cited by DATED-CLAIMS.md exists on disk."""
    repo = Path(repo)
    ledger = repo / "docs" / "operator" / "DATED-CLAIMS.md"
    paths = cited_paths(ledger)
    if paths is None:
        raise ValueError("dated claims ledger could not be read")
    missing = [p for p in sorted(paths) if not (repo / p).exists()]
    if missing:
        raise ValueError(f"dated claims evidence missing: {missing}")


def _quarantine_archive_copy(base, path, reason, *, detail=None):
    """Move a divergent cache copy aside instead of halting the restore.

    Dated archives are immutable *logical* files. When the cache copy disagrees
    with the commit, the commit is authoritative -- restore is about to write
    those bytes anyway -- so the cache copy is stale evidence, not a veto. It is
    moved into ``localdata/archive_conflicts/`` byte-for-byte and recorded in a
    ledger, which keeps the audit trail while letting settlement run. Financial
    state is NOT handled here: that path stays fatal.

    Three consecutive 2026-11-30 runs died one step further into this restore
    (retired family -> receipt shards -> this), each time on unrepairable
    evidence, each time before a single slip settled.
    """
    import hashlib
    import time as _time
    target_dir = Path(base) / "archive_conflicts"
    target_dir.mkdir(parents=True, exist_ok=True)
    if path.is_symlink():
        payload, sha, size = None, None, 0
        entry_source = path.relative_to(base).as_posix()
        link_target = os.readlink(path)
        path.unlink()
    else:
        payload = path.read_bytes()
        sha, size = hashlib.sha256(payload).hexdigest(), len(payload)
        entry_source = path.relative_to(base).as_posix()
        link_target = None
        destination = target_dir / f"{sha[:12]}-{entry_source.replace('/', '__')}"
        if not destination.exists():
            _atomic_write(destination, payload)
        path.unlink()
    ledger = target_dir / "ledger.jsonl"
    entry = {
        "recorded_at_epoch": _time.time(),
        "reason": reason,
        "source": entry_source,
        "detail": detail,
        "symlink_target": link_target,
        "sha256": sha,
        "size": size,
        "recovery": "copied to localdata/archive_conflicts/ before removal",
    }
    with ledger.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry, sort_keys=True) + "\n")
    print(f"::warning::dated archive quarantined ({reason}): {entry_source} -> archive_conflicts/")
    return entry


def _validate_cached_dated_archives(repo):
    """Check the cache/HEAD union BEFORE checkout or clean can destroy a copy.

    Dated archives are immutable logical files, unlike current mutable state.
    Cache-only archives are preserved; changed duplicates are *quarantined*, not
    fatal: the committed bytes are authoritative and the restore writes them one
    step later, so a stale cache copy is evidence for a human, never a veto over
    settlement.

    Still fatal, by design: a violation on a path that is itself committed (the
    repository layout would have to change, not the cache) and every financial
    state check downstream. Three consecutive 2026-11-30 runs died one step
    further into this restore, each on unrepairable evidence, none reaching a
    single slip -- that is the failure mode this function now refuses to repeat.
    """
    base = repo / "localdata"
    tracked = set(_tracked_localdata_paths(repo))
    candidates = {p for p in tracked if p.startswith("localdata/archive/")}
    unresolved: list[str] = []

    def quarantine(path, reason, detail=None, *, fatal=False):
        """Quash a stale copy; only a *committed layout* error stays fatal.

        fatal=True is reserved for a mismatch the cache cannot explain: a
        misplaced file that git itself commits would be restored to the same
        wrong shard, so quarantining it would just loop.
        """
        relative = path.relative_to(repo).as_posix()
        if fatal and relative in tracked:
            unresolved.append(f"{reason}: {relative}")
            return False
        _quarantine_archive_copy(base, path, reason, detail=detail)
        return True

    for path in (base / "archive").glob("*/*/*/*"):
        if not path.is_file() or path.name.startswith("."):
            continue
        canonical = dated_archive_path(base, path.name)
        if canonical is None:
            # Not a member of the daily-family allowlist (retired prefixes such
            # as `autobets_enh_tickets`, monthly raw CSVs, receipts, resets):
            # no canonical path by design, cache-only history.
            continue
        if path != canonical:
            quarantine(path, "noncanonical cached dated archive",
                       f"expected {canonical.relative_to(base).as_posix()}", fatal=True)
            continue
        candidates.add(path.relative_to(repo).as_posix())

    for relative in sorted(candidates):
        archived = repo / relative
        legacy_relative = "localdata/" + archived.name
        legacy = repo / legacy_relative
        if (
            legacy.exists() and archived.exists()
            and not legacy.is_symlink() and not archived.is_symlink()
            and legacy.read_bytes() != archived.read_bytes()
        ):
            # Keep whichever copy the commit owns; quarantine the other.
            archived_tracked = relative in tracked
            legacy_tracked = legacy_relative in tracked
            if archived_tracked and not legacy_tracked:
                quarantine(legacy, "conflicting root/archive dated evidence",
                           "archive copy is committed; root dump differs")
            elif legacy_tracked and not archived_tracked:
                quarantine(archived, "conflicting root/archive dated evidence",
                           "root copy is committed; archive copy differs")
            else:
                unresolved.append(f"conflicting root/archive dated evidence: {archived.name}")
                continue
            # The survivor is now checked against HEAD like any other candidate.
        try:
            dated_artifact_path(base, archived.name)
        except ValueError as exc:
            target = archived if archived.exists() else legacy
            if not (target.exists() and quarantine(target, str(exc))):
                unresolved.append(str(exc))
            continue
        committed = _head_blob(repo, relative) if relative in tracked else None
        old_committed = _head_blob(repo, legacy_relative) if legacy_relative in tracked else None
        for path in (archived, legacy):
            if not path.exists():
                continue
            if path.is_symlink():
                quarantine(path, "symlink in dated archive evidence")
                continue
            payload = path.read_bytes()
            if committed is not None and payload != committed:
                quarantine(path, "conflicting cache/HEAD dated archive",
                           f"HEAD blob differs for {relative}")
            if archived.exists() and old_committed is not None and payload != old_committed:
                quarantine(path, "conflicting cached archive/legacy HEAD",
                           f"HEAD blob differs for {legacy_relative}")
    if unresolved:
        shown = unresolved[:20]
        more = len(unresolved) - len(shown)
        detail = "; ".join(shown) + (f"; (+{more} more, see restore-failure sentinel)" if more else "")
        raise EvidenceMergeError(
            f"{len(unresolved)} dated-archive violation(s) on committed paths: {detail}")


def restore_committed_localdata(repo: Path | str) -> dict[str, Any]:
    """Restore state and leave a publication block until every check succeeds.

    The workflow also gates cache-save and Git publication on this step.  The
    sentinel closes the gap for a future workflow edit or a direct ``persist``
    invocation: rejected cache financial evidence may be uploaded for review,
    but never promoted to Git.
    """
    repo = Path(repo)
    try:
        result = _restore_committed_localdata(repo)
    except Exception as error:
        _record_restore_failure(repo, error)
        raise
    _clear_restore_failure(repo)
    return result


def _restore_committed_localdata(repo: Path) -> dict[str, Any]:
    """Restore ordinary tracked state without overwriting cached append-only evidence."""
    started = time.monotonic()
    # Retire the cold backlog BEFORE validation: those files are committed in
    # older revisions, so a cache-only copy would otherwise be classified as
    # dated-archive drift and quarantined into archive_conflicts wholesale.
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
    from edgefactory.util import retire_dated_archive
    retire_dated_archive(repo / "localdata")
    _validate_cached_dated_archives(repo)
    print("restore: validating Main financial evidence", flush=True)
    # Validate the financial ledger before checkout/clean mutates evidence.
    financial_blobs = {relative: _retain_financial_state(repo, relative)
                       for relative in (MAIN_STATE,)}
    print(f"restore: financial evidence checked ({time.monotonic() - started:.2f}s)", flush=True)
    # Save original human cards before checkout, only after BOTH lanes passed
    # the explicit recovery checks. Never replace a committed frozen card.
    recovered_cards = {}
    for relative, blob in financial_blobs.items():
        if blob is None:
            continue
        state = json.loads(blob)
        record = (state.get("integrity_recovery") or {}).get("pending_cached_freeze") or {}
        committed = json.loads(_head_blob(repo, relative) or b"{}")
        if record.get("status") == "recovered" and record["date"] not in (committed.get("frozen_by_date") or {}):
            prefix = "auto_tickets"
            card = f"localdata/{prefix}_{record['date']}.txt"
            recovered_cards[card] = dated_artifact_path(repo / "localdata", Path(card).name).read_bytes()
    print(f"restore: retaining ticket decision evidence ({time.monotonic() - started:.2f}s)", flush=True)
    decision_blobs = _retain_ticket_decisions(repo, financial_blobs)
    try:
        merge_counts = merge_cached_phase5_evidence(repo)
    except (OSError, EvidenceMergeError) as exc:
        # Fail closed: do not check out or clean the Phase 5 directories below.
        # The untouched cache copy is still uploaded by the workflow artifact step.
        merge_counts = {"merge_warning": 1}
        print(f"::warning::Phase 5 cache/HEAD union was not applied: {exc}")

    print(f"restore: evidence union complete ({time.monotonic() - started:.2f}s); restoring tracked files", flush=True)
    restored: list[str] = []
    protected = set(APPEND_ONLY_JSONL_IDS)
    for relative in _tracked_localdata_paths(repo):
        if relative in protected or (
            relative.startswith("localdata/archive/")
            and (repo / relative).exists()
        ):
            # Cached cold evidence is preserved; missing files restore from HEAD.
            continue
        restored.append(relative)
    # Same allowlisted paths, after the same financial/evidence validations;
    # bounded batches avoid spawning Git and refreshing its index per file.
    for offset in range(0, len(restored), 128):
        batch = restored[offset:offset + 128]
        result = _run(repo, "checkout", "HEAD", "--", *batch)
        if result.returncode != 0:
            raise RuntimeError(
                f"could not restore committed localdata batch at {batch[0]}: "
                f"{_decode_output(result.stderr)}"
            )
    print(f"restore: {len(restored)} tracked files restored ({time.monotonic() - started:.2f}s)", flush=True)

    for relative, blob in recovered_cards.items():
        _atomic_write(repo / relative, blob)
    # An authorized draft upgrade may have inserted its manifest before new
    # part keys. Always publish dependencies before ANY logical receipt.
    for relative, blob in sorted(decision_blobs.items(), key=lambda item: ".part-" not in item[0]):
        _atomic_write(repo / relative, blob)

    for relative, financial_blob in financial_blobs.items():
        if financial_blob is not None:
            _atomic_write(repo / relative, financial_blob)
    clean = _run(
        repo,
        "clean", "-fd", "localdata/",
        *sum((("-e", pattern) for pattern in PHASE5_CLEAN_EXCLUDES), ()),
    )
    if clean.returncode != 0:
        raise RuntimeError(f"git clean failed: {_decode_output(clean.stderr)}")
    print(f"restore: compacting ticket receipts ({time.monotonic() - started:.2f}s)", flush=True)
    compacted = _compact_receipts(repo)
    print(f"restore: complete ({time.monotonic() - started:.2f}s)", flush=True)
    return {
        "compacted_ticket_receipts": compacted,
        "phase5_ledgers": merge_counts,
        "restored_tracked_files": len(restored),
        "clean_output": _decode_output(clean.stdout),
    }


def _unmerged_paths(repo: Path) -> list[str]:
    result = _run(repo, "diff", "--name-only", "--diff-filter=U", "-z")
    if result.returncode != 0:
        return []
    return [os.fsdecode(path) for path in result.stdout.split(b"\0") if path]


def _stage_blob(repo: Path, stage: int, path: str) -> bytes | None:
    result = _run(repo, "show", f":{stage}:{path}")
    return result.stdout if result.returncode == 0 else None


def resolve_phase5_jsonl_conflicts(repo: Path | str) -> tuple[bool, list[str], str | None]:
    """Resolve allowlisted append-only JSONL conflicts; nothing else.

    It is not a generic JSON merge: a financial state file in conflict stays an
    unresolved conflict for an operator.
    """
    repo = Path(repo)
    paths = _unmerged_paths(repo)
    if not paths:
        return True, [], None
    path_set = set(paths)
    jsonl_paths = {path for path in path_set if _append_only_identity_field(path) is not None}
    unsupported = sorted(path_set - jsonl_paths)
    if unsupported:
        # Keep the exact paths in the warning/artifact-visible failure: an
        # unknown conflict never becomes an implicit choice of cache or remote.
        return False, [], "unsupported conflicts: " + ", ".join(unsupported)

    merged_payloads: dict[str, bytes] = {}
    try:
        for path in sorted(jsonl_paths):
            upstream = _stage_blob(repo, 2, path) or b""
            replayed = _stage_blob(repo, 3, path) or b""
            merged, _count = _merge_persisted_jsonl_payloads(upstream, replayed, path=path)
            merged_payloads[path] = merged
    except EvidenceMergeError as exc:
        return False, [], str(exc)

    for relative, payload in merged_payloads.items():
        _atomic_write(repo / relative, payload)
    for relative in paths:
        staged = _run(repo, "add", "--", relative)
        if staged.returncode != 0:
            detail = _decode_output(staged.stderr)
            return False, [], f"could not stage merged evidence {relative}: {detail}"
    if PHASE5_ROWS_PATH in merged_payloads:
        try:
            archive_phase5_rows(repo)
        except (OSError, ValueError, EvidenceMergeError) as exc:
            return False, [], f"could not shard merged Phase 5 rows during rebase: {exc}"
        staged = _run(repo, "add", "-A", "--", PHASE5_ROWS_ARCHIVE_DIR)
        if staged.returncode != 0:
            return False, [], (
                "could not stage Phase 5 row shards after rebase merge: "
                + _decode_output(staged.stderr)
            )
        removed = _run(
            repo, "rm", "--cached", "--ignore-unmatch", "--force", "--", PHASE5_ROWS_PATH
        )
        if removed.returncode != 0:
            return False, [], (
                "could not untrack legacy Phase 5 rows after rebase merge: "
                + _decode_output(removed.stderr)
            )
    return True, sorted(paths), None


def _rebase_in_progress(repo: Path) -> bool:
    result = _run(repo, "rev-parse", "--git-path", "rebase-merge")
    if result.returncode == 0 and (repo / _decode_output(result.stdout)).exists():
        return True
    result = _run(repo, "rev-parse", "--git-path", "rebase-apply")
    return result.returncode == 0 and (repo / _decode_output(result.stdout)).exists()


def _index_and_worktree_clean(repo: Path) -> bool:
    return (
        _run(repo, "diff", "--quiet").returncode == 0
        and _run(repo, "diff", "--cached", "--quiet").returncode == 0
    )


def finish_rebase(repo: Path | str, *, max_steps: int = 32) -> tuple[bool, str | None]:
    """Continue a rebase with tightly authorized Phase 5 conflict handling."""
    repo = Path(repo)
    for _ in range(max_steps):
        if not _rebase_in_progress(repo):
            return True, None
        conflicts = _unmerged_paths(repo)
        if conflicts:
            resolved, paths, reason = resolve_phase5_jsonl_conflicts(repo)
            if not resolved:
                return False, reason
            print("PHASE5_PERSISTENCE merged_rebase_conflicts=" + ",".join(paths))

        env = os.environ.copy()
        env["GIT_EDITOR"] = "true"
        continued = _run(repo, "rebase", "--continue", env=env)
        if continued.returncode == 0:
            continue
        if _unmerged_paths(repo):
            continue
        if _index_and_worktree_clean(repo) and _rebase_in_progress(repo):
            # The local patch was a byte/record duplicate of upstream. Skipping
            # its now-empty commit loses no evidence and avoids a false failure.
            skipped = _run(repo, "rebase", "--skip", env=env)
            if skipped.returncode == 0:
                continue
        detail = _decode_output(continued.stderr) or _decode_output(continued.stdout)
        return False, f"git rebase --continue failed: {detail}"
    return False, "rebase exceeded the bounded conflict-resolution step count"


# Upstream 5xx and transport blips are not review findings. On 2026-10-25 a
# state push was rejected with "remote: Internal Server Error" and the whole
# settlement step was left cache-only; the next run then had to reconcile it.
# Those failures are retried in place instead of being reported as terminal.
_TRANSIENT_PUSH_MARKERS = (
    "internal server error", "bad gateway", "service unavailable",
    "gateway timeout", "timed out", "timeout", "connection reset",
    "connection refused", "rpc failed", "early eof", "unexpected eof",
    "remote end hung up", "unexpected disconnect", "http 500", "http 502",
    "http 503", "http 504", "sideband",
)


def _is_transient_push_failure(detail: str) -> bool:
    lower = detail.lower()
    return any(marker in lower for marker in _TRANSIENT_PUSH_MARKERS)


def _warn_not_persisted(reason: str) -> None:
    print(
        "::warning::Pipeline state commit was not pushed. "
        "Phase 5 evidence is included in the always-uploaded artifact. "
        + reason
    )


def _validate_staged_blob_sizes(
    repo: Path,
    *,
    max_bytes: int = 45 * 1024 * 1024,
    max_parts: int = 0,
) -> None:
    """Unstage oversized staged artifacts to prevent repository bloat."""
    staged = _run(repo, "diff", "--cached", "--name-only", "-z")
    if staged.returncode != 0 or not staged.stdout:
        return
    allowlist = {
        "localdata/statarea.csv.gz",
        "localdata/forebet.csv.gz",
        "localdata/zulubet.csv.gz",
        "localdata/purity_registry.json",
    }
    paths = [p for p in staged.stdout.split(b"\0") if p]
    staged_parts = [p.decode("utf-8", "surrogateescape") for p in paths if b".part-" in p]
    if len(staged_parts) > max_parts:
        print(
            f"::warning::Too many staged multipart shards ({len(staged_parts)} > {max_parts}); "
            f"unstaging excess shards to protect repository history"
        )
        for part in staged_parts[max_parts:]:
            _run(repo, "reset", "HEAD", "--", part)

    for raw in paths:
        relative = raw.decode("utf-8", "surrogateescape")
        if relative in allowlist or ".part-" in relative:
            continue
        full_path = repo / relative
        if full_path.is_file() and not full_path.is_symlink():
            try:
                size = full_path.stat().st_size
                if size > max_bytes:
                    print(
                        f"::warning::Staged file {relative} is {size / 1024 / 1024:.1f} MiB "
                        f"(exceeds {max_bytes / 1024 / 1024:.1f} MiB limit); unstaging from git"
                    )
                    _run(repo, "reset", "HEAD", "--", relative)
            except OSError:
                continue

    # Ignore-contract lane (2026-11 lean-baseline lesson): a staged path that
    # matches an .gitignore rule reached the index only by force-add or a
    # rename slip, and unstaging it here keeps raw dumps, dated caches and
    # *.part-* shards out of history no matter which bot step staged them.
    # Paths already tracked in HEAD (e.g. localdata/picks_audit_rolling.json)
    # keep updating normally -- their presence predates the rule.
    tracked = _run(repo, "ls-tree", "-r", "--name-only", "-z", "HEAD")
    if tracked.returncode == 0:
        tracked_in_head = {p for p in tracked.stdout.split(b"\0") if p}
        # *.part-* shards are governed by the dedicated max_parts lane above
        # (production default 0: no shard ever re-enters history), so they are
        # not double-counted by the ignore lane.
        non_shard = [p for p in paths if b".part-" not in p]
        payload = b"".join(p + b"\0" for p in non_shard)
        ignored = _run(repo, "check-ignore", "--no-index", "--stdin", "-z", input_data=payload)
        if ignored.returncode == 0:
            for raw_hit in ignored.stdout.split(b"\0"):
                if raw_hit and raw_hit not in tracked_in_head:
                    hit = raw_hit.decode("utf-8", "surrogateescape")
                    print(
                        f"::warning::Staged path {hit} matches an .gitignore rule; "
                        "unstaging to protect repository history"
                    )
                    _run(repo, "reset", "HEAD", "--", hit)


def _report_localdata_root_entries(repo: Path) -> dict[str, int | None]:
    """GitHub's listing is the index tree, not ignored runner/cache files."""
    root = repo / "localdata"
    filesystem = sum(1 for _ in root.iterdir()) if root.exists() else 0
    indexed = _run(repo, "ls-files", "--cached", "-z", "--", "localdata/")
    if indexed.returncode != 0:
        print(f"::warning::localdata root inventory unavailable; filesystem={filesystem}; "
              "Git listing size was not verified")
        return {"filesystem": filesystem, "indexed": None}
    names = {p.split(b"/")[1] for p in indexed.stdout.split(b"\0")
             if p.startswith(b"localdata/") and len(p.split(b"/")) >= 2}
    count = len(names)
    print(f"LOCALDATA_ROOT indexed={count} filesystem={filesystem} "
          "(indexed includes directory entries; filesystem includes ignored/cache-only entries)")
    if count >= 900:
        print(f"::warning::localdata has {count} indexed root entries; "
              "review new/unmanaged families before GitHub's 1000-entry listing limit")
    return {"filesystem": filesystem, "indexed": count}


def archive_phase5_rows(repo: Path | str) -> list[str]:
    """Publish bounded date-partitioned row shards while retaining the raw cache ledger."""
    repo = Path(repo).resolve()
    raw_path, _archive_dir, shards = _checked_phase5_row_files(repo)
    payloads: list[bytes] = []
    if raw_path.is_file():
        payloads.append(raw_path.read_bytes())
    for shard in shards:
        relative = shard.relative_to(repo).as_posix()
        payloads.append(_decode_archived_rows(shard.read_bytes(), path=relative))

    merged = b""
    for payload in payloads:
        merged, _ = merge_jsonl_payloads(merged, payload, path=PHASE5_ROWS_PATH)
    if not merged:
        return []

    grouped: dict[str, list[bytes]] = {}
    for _line, record, raw_line in _parse_jsonl(merged, path=PHASE5_ROWS_PATH):
        day = str(
            record.get("capture_day") or (record.get("identity") or {}).get("date") or ""
        )[:10]
        try:
            day = date.fromisoformat(day).isoformat()
        except ValueError:
            day = "undated"
        grouped.setdefault(day, []).append(raw_line)

    written: list[str] = []
    for day, records in sorted(grouped.items()):
        chunk: list[bytes] = []
        chunk_bytes = 0
        chunk_number = 1
        for record in records:
            record_size = len(record) + 1
            if record_size > PHASE5_ROW_CHUNK_BYTES:
                raise EvidenceMergeError(f"one Phase 5 row exceeds the safe shard limit ({day})")
            if chunk and chunk_bytes + record_size > PHASE5_ROW_CHUNK_BYTES:
                relative = _write_phase5_row_chunk(repo, day, chunk_number, chunk)
                written.append(relative)
                chunk_number += 1
                chunk, chunk_bytes = [], 0
            chunk.append(record)
            chunk_bytes += record_size
        if chunk:
            relative = _write_phase5_row_chunk(repo, day, chunk_number, chunk)
            written.append(relative)
    return written


def _write_phase5_row_chunk(repo: Path, day: str, chunk_number: int, records: list[bytes]) -> str:
    relative = f"{PHASE5_ROWS_ARCHIVE_DIR}/rows_{day}_{chunk_number:04d}.jsonl.gz"
    payload = b"\n".join(records) + b"\n"
    encoded = _encode_archived_rows(payload, path=relative)
    destination = repo / relative
    if not destination.is_file() or destination.read_bytes() != encoded:
        _atomic_write(destination, encoded)
    return relative


def persist_localdata(
    repo: Path | str,
    *,
    run_id: str | None = None,
    max_push_attempts: int = 3,
    push_backoff: tuple[int, ...] = (5, 15, 30),
) -> dict[str, Any]:
    """Commit, rebase with safe JSONL unions, and push without force."""
    repo = Path(repo)
    # A failed restore leaves the cache filesystem untouched for the always-run
    # artifact path.  It is evidence, not publishable pipeline state.  Refuse
    # a direct invocation too, so this remains true even if a workflow guard is
    # accidentally weakened later.
    restore_failure = _restore_failure_sentinel(repo)
    if restore_failure.exists():
        try:
            detail = json.loads(restore_failure.read_text()).get("error", "unreadable restore failure")
        except (OSError, ValueError, TypeError):
            detail = "unreadable restore failure sentinel"
        reason = ("refusing persistence after failed committed restore; "
                  f"preserving cache only for artifact review ({detail})")
        _warn_not_persisted(reason)
        return {"status": "not_persisted", "reason": reason}
    # Capture BEFORE commit/pull/rebase. This identifies this persistence
    # invocation, not the revision used by every earlier pipeline subprocess.
    revision = _run(repo, "rev-parse", "HEAD")
    pre_persist_head = _decode_output(revision.stdout) if revision.returncode == 0 else "unavailable"
    verified_path = repo / "Config" / "verified_results.json"
    try:
        verified_sha = hashlib.sha256(verified_path.read_bytes()).hexdigest()
    except OSError:
        verified_sha = "unavailable"
    # Oversized cached receipts must become complete, size-bounded bundles
    # BEFORE staging, not merely be omitted from the state commit. The same
    # audit directory already survives cache restore and artifact upload.
    try:
        _compact_receipts(repo)
        archived = archive_dated_artifacts(repo / "localdata")
        print(f"DATED_ARCHIVE rolled_over={len(archived)}", flush=True)
        _validate_dated_claims(repo)
        row_shards = archive_phase5_rows(repo)
        print(f"PHASE5_ROWS archived_shards={len(row_shards)}", flush=True)
    except (OSError, ValueError, EvidenceMergeError) as exc:
        reason = f"storage validation failed: {exc}"
        _warn_not_persisted(reason)
        return {"status": "not_persisted", "reason": reason}
    # Raw candidate ledgers can exceed GitHub's per-blob limit in one day.
    # Keep working copies for the cache + dedicated 30-day artifact, including
    # files tracked by older revisions. Do not delete or truncate evidence.
    staged = _run(repo, "add", "-A", "--", "localdata/",
                  ":(exclude)localdata/scored_candidate_shadow_*.jsonl")
    if staged.returncode != 0:
        reason = _decode_output(staged.stderr)
        _warn_not_persisted(f"git add failed: {reason}")
        return {"status": "not_persisted", "reason": reason}
    # Keep the full plain-text working ledger for cache/artifact readers, but
    # remove it from Git's index. The bounded gzip shards are the durable Git
    # representation and are reconstructed on restore.
    untracked = _run(repo, "rm", "--cached", "--ignore-unmatch", "--force", "--", PHASE5_ROWS_PATH)
    if untracked.returncode != 0:
        reason = _decode_output(untracked.stderr)
        _warn_not_persisted(f"could not untrack raw Phase 5 rows ledger: {reason}")
        return {"status": "not_persisted", "reason": reason}
    _validate_staged_blob_sizes(repo)
    _report_localdata_root_entries(repo)
    if _run(repo, "diff", "--cached", "--quiet").returncode == 0:
        print("PHASE5_PERSISTENCE no_localdata_changes")
        return {"status": "no_changes"}

    run_id = run_id or os.environ.get("GITHUB_RUN_ID", "local")
    commit = _run(repo, "commit", "-m", f"chore: persist pipeline state (run {run_id})",
                  "-m", f"pre_persist_head={pre_persist_head}\nverified_results_sha256={verified_sha}\n"
                        f"event_sha={os.environ.get('GITHUB_SHA', 'unavailable')}\n"
                        "scope=persistence invocation; earlier subprocess revisions not inferred")
    if commit.returncode != 0:
        reason = _decode_output(commit.stderr) or _decode_output(commit.stdout)
        _warn_not_persisted(f"git commit failed: {reason}")
        return {"status": "not_persisted", "reason": reason}

    push_error = "no push attempted"
    for attempt in range(1, max_push_attempts + 1):
        transient = False
        pull = _run(repo, "pull", "--rebase", "--autostash")
        if pull.returncode != 0:
            if not _rebase_in_progress(repo):
                reason = _decode_output(pull.stderr) or _decode_output(pull.stdout)
                _warn_not_persisted(f"git pull --rebase failed: {reason}")
                return {"status": "not_persisted", "reason": reason}
            resolved, reason = finish_rebase(repo)
            if not resolved:
                _run(repo, "rebase", "--abort")
                _warn_not_persisted(reason or "Phase 5 rebase conflict was not safely mergeable")
                return {"status": "not_persisted", "reason": reason}

        pushed = _run(repo, "push")
        if pushed.returncode == 0:
            print(f"PHASE5_PERSISTENCE pushed attempt={attempt}")
            return {"status": "pushed", "attempt": attempt}
        push_error = _decode_output(pushed.stderr) or _decode_output(pushed.stdout)
        lower = push_error.lower()
        transient = _is_transient_push_failure(push_error)
        if transient:
            print(f"PHASE5_PERSISTENCE push_transient_failure attempt={attempt} "
                  f"of {max_push_attempts}: "
                  + push_error.splitlines()[0][:200], flush=True)
        if not transient and not any(marker in lower for marker in
                                     ("non-fast-forward", "fetch first")):
            _warn_not_persisted(f"git push failed: {push_error}")
            return {"status": "not_persisted", "reason": push_error}
        if transient and attempt < max_push_attempts:
            walk = push_backoff[min(attempt - 1, len(push_backoff) - 1)] if push_backoff else 0
            if walk:
                time.sleep(walk)

    kind = "push race" if not transient else "transient push failure"
    reason = (f"{kind} persisted after {max_push_attempts} bounded synchronization attempts: "
              f"{push_error}")
    _warn_not_persisted(reason)
    return {"status": "not_persisted", "reason": reason}


# Same operational evidence families as the reports upload, plus preserved
# conflicts and cold archives. Raw scored candidates retain their separate lane.
REPORT_ARTIFACT_PATTERNS = (
    "localdata/*.txt", "localdata/*.json", "localdata/*.md",
    "localdata/phase5_shadow/**", "localdata/phase5_activation/**",
    "localdata/phase5_reconciliation/**", "localdata/archive/**",
)


def _published_artifact_reference(repo):
    """Use a fetched/pushed remote ref, NEVER an unpublished local state commit.

    If persist failed after committing locally, HEAD can be newer than origin.
    Those bytes must ride the artifact, not a pointer to an unpushed commit.
    With no known remote ref the safe fallback is a complete artifact.
    """
    branch = _run(repo, "symbolic-ref", "--quiet", "--short", "HEAD")
    if branch.returncode != 0:
        return None
    reference = "refs/remotes/origin/" + _decode_output(branch.stdout)
    result = _run(repo, "rev-parse", "--verify", reference + "^{commit}")
    return _decode_output(result.stdout) if result.returncode == 0 else None


def _reachable_evidence_blobs(repo):
    """Blob ids a cold clone can still read: anything reachable from origin refs.

    A payload file whose bytes already live in published Git history is not new
    evidence. Referencing that blob keeps the artifact thin without inventing a
    commit: restore reads the object directly. Only reachable objects qualify,
    because an unreachable object can be pruned by git gc after we point at it.
    """
    result = _run(repo, "rev-list", "--objects", "--remotes=origin", "--", "localdata/")
    if result.returncode != 0:
        return set()
    reachable = set()
    for line in result.stdout.splitlines():
        oid = line.split(b" ", 1)[0].decode()
        if len(oid) in (40, 64):
            reachable.add(oid)
    return reachable


def _artifact_file_identity(path, *, git_algorithm="sha1"):
    size = path.stat().st_size
    sha = hashlib.sha256()
    git_sha = hashlib.new(git_algorithm, f"blob {size}\0".encode())
    read = 0
    with path.open("rb") as handle:
        while chunk := handle.read(1024 * 1024):
            sha.update(chunk)
            git_sha.update(chunk)
            read += len(chunk)
    if read != size:
        raise ValueError(f"artifact source changed while hashing: {path}")
    return size, sha.hexdigest(), git_sha.hexdigest()


def prepare_report_artifact(repo, output, *, run_id=None):
    """Lossless thin recovery bundle; no evidence is deleted or rewritten.

    Byte-identical historical Git files become pinned commit/blob references.
    Cache-only shards, unpublished/changed files and damaged evidence remain
    payloads. Identical payloads are stored once, with every original path in
    the manifest. Large text is gzip level 1 ONCE; upload-artifact must use 0
    rather than spending minutes deflating already compressed receipt shards.
    This inventory attests storage, NOT receipt validity, parity or ROI.
    """
    import gzip
    import re

    repo, output = Path(repo).resolve(), Path(output).resolve()
    if (output == repo or output.is_relative_to(repo / "localdata")
            or output.is_relative_to(repo / ".git")):
        raise ValueError("artifact output must be outside evidence and Git metadata")
    # Refuse to mix a previous run's files/report with the new inventory.
    output.mkdir(parents=True, exist_ok=False)
    reference = _published_artifact_reference(repo)
    tree = {}
    if reference is not None:
        result = _run(repo, "ls-tree", "-r", "-z", reference, "--", "localdata/")
        if result.returncode != 0:
            raise ValueError("could not verify published artifact reference")
        for line in result.stdout.split(b"\0"):
            if line:
                meta, name = line.split(b"\t", 1)
                mode, kind, oid = meta.split()
                if kind == b"blob" and mode in (b"100644", b"100755"):
                    tree[os.fsdecode(name)] = oid.decode()
    object_format = _run(repo, "rev-parse", "--show-object-format")
    algorithm = _decode_output(object_format.stdout) if object_format.returncode == 0 else "sha1"
    files = sorted({p for pattern in REPORT_ARTIFACT_PATTERNS
                    for p in repo.glob(pattern + "/*" if pattern.endswith("/**") else pattern)
                    if not p.is_dir() and p.name != "replay_parity.json"})
    entries, payloads, identities = [], {}, {}
    totals = dict(files=0, original_bytes=0, git_bytes=0, history_bytes=0, duplicate_bytes=0,
                  payload_files=0, payload_bytes=0, payload_by_family={}, largest_payload=[])
    # Hash every source once, then decide what to store. Measuring first lets a
    # single batched reachability walk cover every candidate, instead of one Git
    # call per file on a bundle that routinely holds ~2000 files.
    measured = []
    for source in files:
        relative = source.relative_to(repo).as_posix()
        if source.is_symlink() or not source.is_file() or not source.resolve().is_relative_to(repo / "localdata"):
            raise ValueError(f"artifact source must be a regular evidence file: {relative}")
        size, sha, git_sha = _artifact_file_identity(source, git_algorithm=algorithm)
        identities[relative] = (size, sha)
        measured.append((source, relative, size, sha, git_sha))
    # Cache-only bytes that were published earlier (rotated archives, superseded
    # drafts, re-sharded receipts) are not new evidence. Point at the reachable
    # blob rather than re-uploading it. Root-level reports stay payload on
    # purpose: the current financial snapshot must be readable without Git.
    history_refs = set()
    if reference is not None:
        candidates = {git_sha for source, relative, size, sha, git_sha in measured
                      if source.parent != repo / "localdata" and tree.get(relative) != git_sha}
        if candidates:
            history_refs = candidates & _reachable_evidence_blobs(repo)
    for source, relative, size, sha, git_sha in measured:
        entry = dict(path=relative, size=size, sha256=sha)
        totals["files"] += 1
        totals["original_bytes"] += size
        # Current root reports/financial snapshots stay directly inspectable,
        # even when committed. Only verified historical/nested evidence is thin.
        if source.parent != repo / "localdata" and tree.get(relative) == git_sha:
            entry.update(source="git", commit=reference, blob=git_sha)
            totals["git_bytes"] += size
        elif git_sha in history_refs and source.parent != repo / "localdata":
            # Unreachable objects can be pruned by gc, so only published history
            # qualifies. No commit is pinned: restore reads the blob directly.
            # Root reports stay payload for the same reason they skip tree
            # thinning: the live financial snapshot must not need Git at all.
            entry.update(source="git", blob=git_sha, reachable="history")
            totals["history_bytes"] += size
        elif sha in payloads:
            entry.update(payloads[sha])
            totals["duplicate_bytes"] += size
        else:
            compress = source.suffix in {".json", ".jsonl", ".txt", ".md"} and size >= 1024 * 1024
            artifact_file = f"compressed/{sha}.gz" if compress else relative
            destination = output / artifact_file
            destination.parent.mkdir(parents=True, exist_ok=True)
            linked = False
            if re.fullmatch(r".+\.part-[0-9a-f]{64}", source.name):
                # Immutable content-addressed shards can be staged without a
                # second multi-GB disk allocation. Writers replace, never edit,
                # these blobs. Upload still contains real bytes, not symlinks.
                try:
                    os.link(source, destination)
                    linked = True
                except OSError:
                    pass  # cross-device output: fall back to a verified copy
            if not linked:
                copied = hashlib.sha256()
                with source.open("rb") as src, destination.open("wb") as dest:
                    # Close/flush the gzip footer before upload.
                    from contextlib import nullcontext
                    with (gzip.GzipFile(filename="", mode="wb", fileobj=dest, mtime=0,
                                        compresslevel=1) if compress else nullcontext(dest)) as stream:
                        while chunk := src.read(1024 * 1024):
                            copied.update(chunk)
                            stream.write(chunk)
                    dest.flush()
                    os.fsync(dest.fileno())
                if copied.hexdigest() != sha:
                    raise ValueError(f"artifact source changed while copying: {relative}")
            payload = dict(source="artifact", file=artifact_file,
                           encoding="gzip" if compress else "identity")
            entry.update(payload)
            payloads[sha] = payload
            stored = destination.stat().st_size
            totals["payload_files"] += 1
            totals["payload_bytes"] += stored
            parts = relative.split("/")
            # Group by directory, not by file: a family name must stay stable as
            # receipts rotate, and a bare filename is not a family.
            family = "/".join(parts[:3]) if len(parts) > 3 else "/".join(parts[:-1]) or "localdata"
            totals["payload_by_family"][family] = totals["payload_by_family"].get(family, 0) + stored
            totals["largest_payload"].append({"path": relative, "bytes": size})
        entries.append(entry)

    # Missing historical shards must stay visible, not acquire a recovery claim
    # just because their small committed manifest exists. All available parts,
    # including orphaned/damaged ones, are retained by the family glob above.
    unavailable = []
    from edgefactory.util import _TICKET_RECEIPT_PARTS_MAGIC
    for source in files:
        if not source.name.endswith(".json.gz"):
            continue
        with source.open("rb") as handle:
            header = handle.read(len(_TICKET_RECEIPT_PARTS_MAGIC))
            if header != _TICKET_RECEIPT_PARTS_MAGIC:
                continue
            try:
                raw = handle.read(1024 * 1024 + 1)
                if len(raw) > 1024 * 1024:
                    raise ValueError("oversized manifest")
                parts = json.loads(raw)["parts"]
                if not isinstance(parts, list) or not parts:
                    raise ValueError("invalid parts")
                for part in parts:
                    sha, size = part["sha256"], part["size"]
                    if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{64}", sha):
                        raise ValueError("invalid part hash")
                    relative = source.with_name(source.name + ".part-" + sha).relative_to(repo).as_posix()
                    if identities.get(relative) != (size, sha):
                        unavailable.append(relative)
            except (ValueError, KeyError, TypeError) as exc:
                unavailable.append(f"{source.relative_to(repo)}: {exc}")
    # Shards nobody can address by path are the one part of the payload that is
    # neither recoverable-by-reference nor deletable. Report them as their own
    # figure so the bundle names them instead of absorbing them into a family.
    orphan_index = repo / "localdata" / "phase5_reconciliation" / "ticket_decisions" / "orphan_shards.json"
    if orphan_index.is_file():
        try:
            inventory = json.loads(orphan_index.read_bytes())
            totals["orphan_shard_files"] = int(inventory["orphans"])
            totals["orphan_shard_bytes"] = int(inventory["orphan_bytes"])
        except (OSError, ValueError, KeyError, TypeError):
            pass
    totals["payload_by_family"] = dict(sorted(totals["payload_by_family"].items(), key=lambda item: -item[1]))
    totals["largest_payload"] = sorted(totals["largest_payload"], key=lambda item: -item["bytes"])[:10]
    manifest = dict(schema="edgefactory_report_bundle_v1", run_id=run_id or os.environ.get("GITHUB_RUN_ID"),
                    run_attempt=os.environ.get("GITHUB_RUN_ATTEMPT"), published_git_commit=reference,
                    caveat="Byte-preserving storage inventory, not receipt validity or parity certification. "
                           "Git entries require the pinned repository commit, or for history references any "
                           "clone holding that published blob. No original evidence was deleted.",
                    status="INCOMPLETE_DEPENDENCIES" if unavailable else "BYTES_INVENTORIED_NOT_AUDITED",
                    totals=totals, unavailable_receipt_parts=sorted(set(unavailable)), files=entries)
    _atomic_write(output / "recovery_manifest.json", json.dumps(manifest, indent=2, sort_keys=True).encode())
    headline = {key: value for key, value in totals.items()
                if key not in ("payload_by_family", "largest_payload")}
    print("REPORT_ARTIFACT " + json.dumps(headline, sort_keys=True), flush=True)
    if totals["payload_files"]:
        # Naming the families is what makes a size alarm actionable. Without it
        # "payload too big" is a number nobody can act on.
        print("REPORT_ARTIFACT_FAMILIES " + json.dumps(totals["payload_by_family"]), flush=True)
        print("REPORT_ARTIFACT_LARGEST " + json.dumps(totals["largest_payload"]), flush=True)
    if unavailable:
        print(f"::warning::Report recovery remains incomplete: {len(set(unavailable))} missing/corrupt receipt dependencies")
    if totals["payload_bytes"] > 2 * 1024**3:
        # Visibility, NOT permission to throw evidence away or block money saves.
        biggest = ", ".join(f"{name} {size / 1024**3:.2f} GiB"
                            for name, size in list(totals["payload_by_family"].items())[:3])
        print(f"::warning::Report recovery payload is {totals['payload_bytes'] / 1024**3:.2f} GiB, "
              f"over the 2 GiB review line; largest families: {biggest}. No evidence omitted by this warning.")
    return manifest


def restore_report_artifact(repo, bundle, destination):
    """Verify and reconstruct a downloaded report into a NEW scratch directory.

    Never restore over production/localdata or merge financial ledgers. The
    reconstructed shard paths can then be supplied to the existing validated
    receipt reader/restore. Missing dependencies remain explicitly missing.
    """
    import gzip
    import re

    repo, bundle, destination = Path(repo).resolve(), Path(bundle).resolve(), Path(destination).resolve()
    if (destination == repo or destination.is_relative_to(repo / "localdata")
            or destination.is_relative_to(repo / ".git") or destination.is_relative_to(bundle)):
        raise ValueError("recovery destination must be a new scratch directory")
    manifest = json.loads((bundle / "recovery_manifest.json").read_bytes())
    if manifest.get("schema") != "edgefactory_report_bundle_v1" or not isinstance(manifest.get("files"), list):
        raise ValueError("unsupported report recovery manifest")
    planned = []
    for entry in manifest["files"]:
        relative = Path(entry["path"])
        if relative.is_absolute() or ".." in relative.parts or relative.parts[:1] != ("localdata",):
            raise ValueError("unsafe report recovery path")
        if (type(entry.get("size")) is not int or entry["size"] < 0
                or not isinstance(entry.get("sha256"), str)
                or not re.fullmatch(r"[0-9a-f]{64}", entry["sha256"])):
            raise ValueError("invalid report recovery content identity")
        if entry.get("source") not in {"artifact", "git"}:
            raise ValueError("unknown report recovery source")
        if entry["source"] == "git" and (
                not isinstance(entry.get("blob"), str)
                or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", entry["blob"])
                or (entry.get("commit") is not None and (
                    not isinstance(entry["commit"], str)
                    or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", entry["commit"])))):
            # A history reference names a published blob only; a pinned commit is
            # optional and, when present, must still be a real object id.
            raise ValueError("invalid report recovery Git identity")
        if entry["source"] == "artifact":
            source = bundle / entry["file"]
            if not source.resolve().is_relative_to(bundle) or source.is_symlink():
                raise ValueError("unsafe report artifact payload path")
            if entry.get("encoding") not in {"identity", "gzip"}:
                raise ValueError("unknown report artifact encoding")
        planned.append((entry, destination / relative))
    if len({path for _, path in planned}) != len(planned):
        raise ValueError("duplicate report recovery paths")
    destination.mkdir(parents=True, exist_ok=False)
    for entry, path in planned:
        path.parent.mkdir(parents=True, exist_ok=True)
        if entry["source"] == "git":
            if entry.get("commit"):
                result = _run(repo, "show", f"{entry['commit']}:{entry['path']}")
            else:
                result = _run(repo, "cat-file", "blob", entry["blob"])
            if result.returncode != 0:
                raise ValueError(f"published Git evidence unavailable: {entry['path']}")
            raw = result.stdout
            if len(raw) != entry["size"] or hashlib.sha256(raw).hexdigest() != entry["sha256"]:
                raise ValueError(f"pinned Git evidence integrity mismatch: {entry['path']}")
            algorithm = "sha1" if len(entry["blob"]) == 40 else "sha256"
            if hashlib.new(algorithm, f"blob {len(raw)}\0".encode() + raw).hexdigest() != entry["blob"]:
                raise ValueError(f"pinned Git blob mismatch: {entry['path']}")
            _atomic_write(path, raw)
        else:
            source = bundle / entry["file"]
            sha, size = hashlib.sha256(), 0
            with (gzip.open(source, "rb") if entry["encoding"] == "gzip" else source.open("rb")) as src, path.open("xb") as dest:
                while chunk := src.read(1024 * 1024):
                    sha.update(chunk)
                    size += len(chunk)
                    if size > entry["size"]:
                        raise ValueError(f"artifact evidence size mismatch: {entry['path']}")
                    dest.write(chunk)
            if size != entry["size"] or sha.hexdigest() != entry["sha256"]:
                raise ValueError(f"artifact evidence integrity mismatch: {entry['path']}")
    return manifest


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("restore", "persist", "history-prepare", "history-recover", "history-check",
                                                   "artifact-bundle", "artifact-recover"))
    parser.add_argument("--repo", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--run-id", default=None)
    parser.add_argument("--reference-hit", choices=("true", "false"), default="false")
    parser.add_argument("--output", type=Path, help="new report bundle directory")
    parser.add_argument("--bundle", type=Path, help="downloaded report bundle directory")
    parser.add_argument("--destination", type=Path, help="NEW scratch recovery directory (never live localdata)")
    args = parser.parse_args(argv)

    if args.action == "artifact-bundle":
        prepare_report_artifact(args.repo, args.output or args.repo / ".cache/edgefactory-reports", run_id=args.run_id)
        return 0
    if args.action == "artifact-recover":
        if args.bundle is None or args.destination is None:
            parser.error("artifact-recover requires --bundle and --destination")
        manifest = restore_report_artifact(args.repo, args.bundle, args.destination)
        if manifest.get("unavailable_receipt_parts"):
            print("::warning::Artifact bytes recovered, but required receipt dependencies remain missing/corrupt")
            return 3
        return 0
    if args.action.startswith("history-"):
        sys.path.insert(0, str(args.repo / "src"))
        from edgefactory import prediction_history as history
        if args.action == "history-prepare":
            result = history.prepare(args.repo)
        elif args.action == "history-recover":
            result = history.recover(args.repo, reference_hit=args.reference_hit == "true")
        else:
            result = history.check(args.repo)
        print("PREDICTION_HISTORY " + json.dumps(result, sort_keys=True))
        return 0
    if args.action == "restore":
        result = restore_committed_localdata(args.repo)
        print(
            "PHASE5_PERSISTENCE restored "
            f"tracked_files={result['restored_tracked_files']} "
            f"phase5_ledgers={json.dumps(result['phase5_ledgers'], sort_keys=True)}"
        )
        return 0
    result = persist_localdata(args.repo, run_id=args.run_id)
    # The CLI is the workflow publication gate. A warning/artifact fallback
    # preserves evidence, but is NOT successful publication of the registry.
    return 0 if result["status"] in {"pushed", "no_changes"} else 1


if __name__ == "__main__":
    raise SystemExit(main())
