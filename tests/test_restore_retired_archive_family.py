"""A retired archive family must never fail the runner restore.

2026-11-30 16:00Z run 46456752308 died in `restore_committed_localdata` on
`localdata/archive/autobets_enh_tickets/2026/10/autobets_enh_tickets_2026-10-15.txt`
("noncanonical cached dated archive") before any slip was settled: the ENH
ticket prefix is not in `DATED_ARCHIVE_FAMILIES`, so `dated_archive_path()`
returns None for it and the canonical-layout check rejected cache-only history
that the allowlist deliberately excludes.
"""
from __future__ import annotations

import json

import pytest
from test_phase5_persistence_audit import _git, _persistence_module, _seed_repo

from edgefactory.util import DATED_ARCHIVE_FAMILIES, dated_archive_path


def test_retired_family_in_cold_tree_does_not_block_restore(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _seed_repo(repo)
    base = repo / "localdata"

    name = "autobets_enh_tickets_2026-10-15.txt"
    assert "autobets_enh_tickets" not in DATED_ARCHIVE_FAMILIES
    assert dated_archive_path(base, name) is None  # allowlist says: no canonical path

    # This is exactly the cache-only path that killed the run: canonical *shape*,
    # family outside the allowlist, never committed to Git.
    retired = base / "archive" / "autobets_enh_tickets" / "2026" / "10" / name
    retired.parent.mkdir(parents=True)
    retired.write_text("ENH card text\n", encoding="utf-8")

    _persistence_module().restore_committed_localdata(repo)
    assert retired.read_text(encoding="utf-8") == "ENH card text\n"


def test_misplaced_allowlisted_dated_archive_is_quarantined_not_fatal(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _seed_repo(repo)
    base = repo / "localdata"
    persistence = _persistence_module()

    # picks IS an allowlisted dated family, so a 2026-10-15 file parked in the
    # 2026/09 shard is real drift. It is cache-only, so it is quarantined (bytes
    # intact) and the restore still completes.
    wrong = base / "archive" / "picks" / "2026" / "09" / "picks_2026-10-15.json"
    wrong.parent.mkdir(parents=True)
    wrong.write_bytes(b"[]")

    persistence.restore_committed_localdata(repo)
    assert not wrong.exists()
    conflicts = sorted((base / "archive_conflicts").glob("*picks_2026-10-15.json"))
    assert [p.read_bytes() for p in conflicts] == [b"[]"]
    ledger = [json.loads(line) for line in
              (base / "archive_conflicts" / "ledger.jsonl").read_text().splitlines()]
    assert any(e["reason"].startswith("noncanonical cached dated archive") for e in ledger)


def test_canonical_allowlisted_archive_still_restores(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _seed_repo(repo)
    base = repo / "localdata"

    name = "picks_2026-09-02.json"
    target = dated_archive_path(base, name)
    assert target is not None
    target.parent.mkdir(parents=True)
    target.write_bytes(b"[1]")
    _git(repo, "add", target.relative_to(repo).as_posix())
    _git(repo, "commit", "-qm", "archived evidence")

    _persistence_module().restore_committed_localdata(repo)
    assert target.read_bytes() == b"[1]"


def test_runner_cache_shape_restores_with_retired_families_and_root_dumps(tmp_path):
    """The real cache carries shapes the allowlist never named. None may halt.

    This is the population that killed 46456752308: a retired family in the cold
    tree, an allowlisted family with an extension the allowlist excludes, a root
    dump with no archive twin, and a canonical cache-only dated file written by
    a run whose bytes never reached Git.
    """
    repo = tmp_path / "repo"
    repo.mkdir()
    _seed_repo(repo)
    base = repo / "localdata"
    archive = base / "archive"

    shapes = {
        # retired ENH prefix, canonical shape, cache-only
        archive / "autobets_enh_tickets" / "2026" / "10" / "autobets_enh_tickets_2026-10-15.txt": b"enh card\n",
        # allowlisted family, extension outside DATED_ARCHIVE_FAMILIES
        archive / "auto_tickets" / "2026" / "10" / "auto_tickets_2026-10-15.json": b"{}",
        # allowlisted family, canonical shard, cache-only (never committed)
        archive / "picks" / "2026" / "11" / "picks_2026-11-20.json": b"[]",
        # an older cold card of the main lane that a run wrote but never committed
        archive / "auto_tickets" / "2026" / "10" / "auto_tickets_2026-10-09.txt": b"main card\n",
    }
    for path, payload in shapes.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(payload)

    _persistence_module().restore_committed_localdata(repo)
    # Untracked *root* dumps are deliberately removed by `git clean -fd localdata/`,
    # so only cold-tree shapes are asserted here (a root dump's bytes live on in
    # the archive copy that archiving makes first).
    for path, payload in shapes.items():
        assert path.read_bytes() == payload, f"restore destroyed {path}"


def test_every_violation_is_quarantined_in_one_restore(tmp_path):
    """Three bad files used to cost three consecutive failed runs (3h apart)."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _seed_repo(repo)
    base = repo / "localdata"
    persistence = _persistence_module()

    bad = {
        "picks_2026-10-15.json": ("picks", "2026", "09"),      # wrong month shard
        "picks_2026-11-02.json": ("picks", "2026", "10"),      # wrong month shard
        "source_health_2026-09-03.json": ("source_health", "2026", "08"),
    }
    for name, parts in bad.items():
        path = base / "archive" / parts[0] / parts[1] / parts[2] / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"[]")

    persistence.restore_committed_localdata(repo)
    ledger = [json.loads(line) for line in
              (base / "archive_conflicts" / "ledger.jsonl").read_text().splitlines()]
    quarantined = {entry["source"].rsplit("/", 1)[-1] for entry in ledger}
    assert quarantined == set(bad), ledger
    for name, parts in bad.items():
        assert not (base / "archive" / parts[0] / parts[1] / parts[2] / name).exists()
