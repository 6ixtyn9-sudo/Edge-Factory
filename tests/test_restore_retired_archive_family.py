"""A retired archive family must never fail the runner restore.

2026-11-30 16:00Z run 46456752308 died in `restore_committed_localdata` on
`localdata/archive/autobets_enh_tickets/2026/10/autobets_enh_tickets_2026-10-15.txt`
("noncanonical cached dated archive") before any slip was settled: the ENH
ticket prefix is not in `DATED_ARCHIVE_FAMILIES`, so `dated_archive_path()`
returns None for it and the canonical-layout check rejected cache-only history
that the allowlist deliberately excludes.
"""
from __future__ import annotations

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


def test_misplaced_allowlisted_dated_archive_still_fails_closed(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _seed_repo(repo)
    base = repo / "localdata"
    persistence = _persistence_module()

    # picks IS an allowlisted dated family, so a 2026-10-15 file parked in the
    # 2026/09 shard is a real conflict and must keep raising.
    wrong = base / "archive" / "picks" / "2026" / "09" / "picks_2026-10-15.json"
    wrong.parent.mkdir(parents=True)
    wrong.write_bytes(b"[]")

    with pytest.raises(persistence.EvidenceMergeError, match="noncanonical cached dated archive"):
        persistence.restore_committed_localdata(repo)
    assert wrong.read_bytes() == b"[]"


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
