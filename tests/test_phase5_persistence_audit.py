from __future__ import annotations

import gzip
import importlib.util
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from edgefactory.phase5_shadow import append_capture_attempt, append_shadow_rows
from edgefactory.util import ticket_receipt_path, ticket_receipt_bytes, ticket_receipt_files, encode_ticket_receipt

ROOT = Path(__file__).resolve().parent.parent
WORKFLOW = ROOT / ".github" / "workflows" / "daily.yml"
LEDGER = "localdata/phase5_shadow/rows.jsonl"
ATTEMPTS = "localdata/phase5_shadow/attempts.jsonl"


def _git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", *args], cwd=repo, check=check,
        text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )


def _configure(repo: Path) -> None:
    _git(repo, "config", "user.name", "Phase5 Persistence Test")
    _git(repo, "config", "user.email", "phase5-persistence-test@example.invalid")


def _append_fixture(root: Path, team: str, day: str = "2026-10-07") -> None:
    append_shadow_rows(
        "vitibet",
        [{
            "date": day,
            "home": f"{team} Home FC",
            "away": f"{team} Away FC",
            "p1": 0.7, "px": 0.2, "p2": 0.1,
            "kickoff": f"{day}T20:00:00Z",
        }],
        capture_day=day,
        captured_at=f"{day}T10:00:00Z",
        capture_context="official_daily_pipeline",
        root=root / "localdata",
    )


def _append_attempt(root: Path, actor: str, second: int) -> None:
    stamp = f"2026-10-07T10:00:{second:02d}Z"
    append_capture_attempt(
        "vitibet",
        capture_day="2026-10-07",
        status="ok",
        started_at=stamp,
        completed_at=stamp,
        source_status=actor,
        capture_context="official_daily_pipeline",
        rows_fetched=1,
        root=root / "localdata",
    )


def _seed_repo(root: Path) -> None:
    _git(root, "init", "-q", "--initial-branch=main")
    _configure(root)
    shutil.copy2(ROOT / ".gitignore", root / ".gitignore")
    _append_fixture(root, "Seed")
    localdata = root / "localdata"
    localdata.mkdir(exist_ok=True)
    (localdata / "edges_consensus.json").write_text('{"edges":[]}\n', encoding="utf-8")
    _git(root, "add", ".gitignore", "localdata/edges_consensus.json")
    # Legacy tracked path; current .gitignore intentionally keeps it out of new commits.
    _git(root, "add", "-f", LEDGER)
    _git(root, "commit", "-qm", "seed committed Phase 5 row")


def _persistence_module():
    name = "phase5_persistence_audit_module"
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / "phase5_persistence.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def test_first_capture_successful_commit_and_cache_loss_restore_are_isolated(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _seed_repo(repo)

    committed = _git(repo, "show", f"HEAD:{LEDGER}").stdout.splitlines()
    assert len(committed) == 1
    assert _git(repo, "ls-files", LEDGER).stdout.strip() == LEDGER
    assert _git(repo, "check-ignore", "--no-index", "-q", LEDGER, check=False).returncode == 0

    # Simulate an empty/lost runner cache: Git restores the committed evidence.
    (repo / LEDGER).unlink()
    result = _persistence_module().restore_committed_localdata(repo)
    assert result["phase5_ledgers"][LEDGER] == 1
    assert len((repo / LEDGER).read_text(encoding="utf-8").splitlines()) == 1


def test_phase5_row_shards_restore_full_working_ledger_after_cache_loss(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _seed_repo(repo)
    _append_fixture(repo, "CachedBeforeMigration")

    module = _persistence_module()
    shards = module.archive_phase5_rows(repo)
    assert len(shards) == 1
    shard_path = repo / shards[0]
    shard_bytes = shard_path.read_bytes()
    assert len(shard_bytes) < module.PHASE5_ROW_MAX_COMPRESSED_BYTES
    assert gzip.decompress(shard_bytes).count(b"phase5_shadow_prediction") == 2

    _git(repo, "add", "-A", "--", module.PHASE5_ROWS_ARCHIVE_DIR)
    _git(repo, "rm", "--cached", "--ignore-unmatch", "--force", "--", LEDGER)
    _git(repo, "commit", "-qm", "migrate Phase 5 rows to bounded shards")
    assert _git(repo, "ls-files", LEDGER).stdout.strip() == ""

    # Simulate a cold runner with no localdata cache: restore recreates the
    # plain JSONL reader file from committed compressed shards.
    (repo / LEDGER).unlink()
    result = module.restore_committed_localdata(repo)
    rows = (repo / LEDGER).read_text(encoding="utf-8")
    assert rows.count("phase5_shadow_prediction") == 2
    assert "Seed Home FC" in rows and "CachedBeforeMigration Home FC" in rows
    assert result["phase5_ledgers"][LEDGER] == 2


def test_cache_restore_unions_committed_rows_and_preserves_untracked_phase5_evidence(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _seed_repo(repo)

    # A newer cache contains an append that failed to reach Git on the prior
    # run. The merge must happen before tracked-file restoration or git clean.
    _append_fixture(repo, "Cached")
    _append_attempt(repo, "Cached", 3)
    attempts_path = repo / ATTEMPTS
    assert attempts_path.exists()
    assert _git(repo, "check-ignore", "--no-index", "-q", ATTEMPTS, check=False).returncode == 1

    candidate_path = repo / "localdata" / "scored_candidate_shadow_2026-10-08.jsonl"
    candidate_payload = '{"captured_at":"2026-10-08T10:00:00Z","candidate":"cached"}\n'
    candidate_path.write_text(candidate_payload, encoding="utf-8")
    reconciliation_path = (
        repo / "localdata" / "phase5_reconciliation" / "20261008T-incumbent-reconcile-01" / "audit.json"
    )
    reconciliation_payload = '{"status":"read_only_audit","preserved":true}\n'
    reconciliation_path.parent.mkdir(parents=True)
    reconciliation_path.write_text(reconciliation_payload, encoding="utf-8")

    # card_enrich receipts are intentionally unignored so persist_localdata can
    # commit them, but the restore-time git clean must not erase a cache copy
    # before the next capture has had a chance to use it.
    card_ledger = repo / "localdata" / "card_enrich_call_ledger.jsonl"
    card_ledger_payload = '{"charged":false,"family_remaining":31}\n'
    card_ledger.write_text(card_ledger_payload, encoding="utf-8")
    card_shadow = repo / "localdata" / "card_enrich_shadow_2026-10-08.json"
    card_shadow_payload = '{"schema":1,"snapshots":[]}\n'
    card_shadow.write_text(card_shadow_payload, encoding="utf-8")

    for evidence_path in (candidate_path, reconciliation_path, card_ledger, card_shadow):
        relative = evidence_path.relative_to(repo).as_posix()
        assert _git(repo, "check-ignore", "--no-index", "-q", relative, check=False).returncode == (0 if evidence_path == candidate_path else 1)

    stale_core = repo / "localdata" / "edges_consensus.json"
    stale_core.write_text('{"edges":[{"rule":"stale-cache"}]}\n', encoding="utf-8")

    result = _persistence_module().restore_committed_localdata(repo)
    rows = (repo / LEDGER).read_text(encoding="utf-8").splitlines()
    attempts = [json.loads(line) for line in attempts_path.read_text(encoding="utf-8").splitlines()]
    assert len(rows) == 2
    assert "Cached Home FC" in "\n".join(rows)
    assert len(attempts) == 1 and attempts[0]["source_status"] == "Cached"
    assert stale_core.read_text(encoding="utf-8") == '{"edges":[]}\n'
    assert candidate_path.read_text(encoding="utf-8") == candidate_payload
    assert reconciliation_path.read_text(encoding="utf-8") == reconciliation_payload
    assert card_ledger.read_text(encoding="utf-8") == card_ledger_payload
    assert card_shadow.read_text(encoding="utf-8") == card_shadow_payload
    assert (repo / "localdata" / "phase5_shadow").exists()
    assert result["phase5_ledgers"][LEDGER] == 2
    assert result["phase5_ledgers"][ATTEMPTS] == 1


def test_concurrent_append_conflict_is_unioned_rebased_and_pushed(tmp_path):
    repo = tmp_path / "runner"
    repo.mkdir()
    _seed_repo(repo)

    bare = tmp_path / "origin.git"
    _git(tmp_path, "init", "-q", "--bare", "--initial-branch=main", str(bare))
    _git(repo, "remote", "add", "origin", str(bare))
    _git(repo, "push", "-q", "-u", "origin", "main")
    concurrent = tmp_path / "concurrent"
    _git(tmp_path, "clone", "-q", str(bare), str(concurrent))
    _configure(concurrent)

    # Two runner snapshots append to the same end position. Include a first-time
    # attempts.jsonl add/add conflict as well as a rows.jsonl append conflict.
    _append_fixture(repo, "Runner")
    _append_attempt(repo, "Runner", 1)
    _append_fixture(concurrent, "Concurrent")
    _append_attempt(concurrent, "Concurrent", 2)
    _git(concurrent, "add", "-A", "localdata/")
    _git(concurrent, "commit", "-qm", "concurrent forward capture")
    _git(concurrent, "push", "-q", "origin", "main")

    executed = _git(repo, "rev-parse", "HEAD").stdout.strip()
    result = _persistence_module().persist_localdata(repo, run_id="runner-capture")
    assert result["status"] == "pushed"
    message = _git(repo, "log", "-1", "--format=%B").stdout
    assert f"pre_persist_head={executed}" in message
    assert "verified_results_sha256=" in message
    assert "earlier subprocess revisions not inferred" in message
    assert _git(repo, "rev-parse", "HEAD").stdout.strip() != executed

    module = _persistence_module()
    remote_rows = b"".join(
        gzip.decompress(payload)
        for payload in module._head_phase5_row_archive_blobs(repo).values()
    ).decode("utf-8")
    assert remote_rows.count("Seed Home FC") == 1
    assert remote_rows.count("Runner Home FC") == 1
    assert remote_rows.count("Concurrent Home FC") == 1
    assert _git(repo, "ls-files", LEDGER).stdout.strip() == ""
    assert (repo / LEDGER).is_file()  # raw cache copy survives the Git migration
    remote_attempts = [
        json.loads(line)
        for line in _git(repo, "show", f"origin/main:{ATTEMPTS}").stdout.splitlines()
    ]
    assert {record["source_status"] for record in remote_attempts} == {"Runner", "Concurrent"}
    assert _git(repo, "status", "--short").stdout.strip() == ""


def test_concurrent_compressed_row_shard_updates_rebase_as_lossless_union(tmp_path):
    repo = tmp_path / "runner"
    repo.mkdir()
    _seed_repo(repo)
    module = _persistence_module()
    module.archive_phase5_rows(repo)
    _git(repo, "add", "-A", "--", module.PHASE5_ROWS_ARCHIVE_DIR)
    _git(repo, "rm", "--cached", "--ignore-unmatch", "--force", "--", LEDGER)
    _git(repo, "commit", "-qm", "migrate Phase 5 rows to compressed shards")

    bare = tmp_path / "origin.git"
    _git(tmp_path, "init", "-q", "--bare", "--initial-branch=main", str(bare))
    _git(repo, "remote", "add", "origin", str(bare))
    _git(repo, "push", "-q", "-u", "origin", "main")
    concurrent = tmp_path / "concurrent"
    _git(tmp_path, "clone", "-q", str(bare), str(concurrent))
    _configure(concurrent)
    module.restore_committed_localdata(repo)
    module.restore_committed_localdata(concurrent)

    _append_fixture(repo, "CompressedRunner")
    _append_fixture(concurrent, "CompressedConcurrent")
    module.archive_phase5_rows(concurrent)
    _git(concurrent, "add", "-A", "--", module.PHASE5_ROWS_ARCHIVE_DIR)
    _git(concurrent, "commit", "-qm", "concurrent compressed Phase 5 capture")
    _git(concurrent, "push", "-q", "origin", "main")

    result = module.persist_localdata(repo, run_id="compressed-row-race")
    assert result["status"] == "pushed"
    remote_blobs = module._head_phase5_row_archive_blobs(repo)
    remote_rows = b"".join(gzip.decompress(blob) for blob in remote_blobs.values()).decode("utf-8")
    assert remote_rows.count("Seed Home FC") == 1
    assert remote_rows.count("CompressedRunner Home FC") == 1
    assert remote_rows.count("CompressedConcurrent Home FC") == 1


def test_upload_artifact_patterns_cover_nested_phase5_evidence():
    # The installed workflow is canonical; do not keep a second deployment copy.
    yaml = WORKFLOW.read_text(encoding="utf-8")
    full_upload = ("Upload full report recovery fallback" if "- name: Upload full report recovery fallback" in yaml
                   else "Upload Pick Ledgers & Reports as Artifacts")
    upload = yaml.split("- name: " + full_upload, 1)[1]
    upload = upload.split("retention-days:", 1)[0]
    assert "localdata/*.json" in upload
    assert "localdata/phase5_shadow/**" in upload
    assert "localdata/phase5_activation/**" in upload
    assert "localdata/phase5_reconciliation/**" in upload
    assert "retention-days: 7" in yaml
    scored_candidates = yaml.split("- name: Upload Scored-Candidate Audit Ledgers", 1)[1]
    assert "localdata/scored_candidate_shadow_*.jsonl" in scored_candidates
    persistence = yaml.split("- name: Persist pipeline state to git", 1)[1]
    assert "scripts/phase5_persistence.py persist" in persistence
    assert "dropping regenerable state commit" not in persistence


@pytest.mark.parametrize("status,expected", [
    ("pushed", 0), ("no_changes", 0), ("not_persisted", 1), ("unexpected", 1),
])
def test_persistence_cli_only_reports_actual_publication_success(tmp_path, monkeypatch, status, expected):
    module = _persistence_module()
    calls = []

    def persist(repo, *, run_id):
        calls.append((repo, run_id))
        return {"status": status}

    monkeypatch.setattr(module, "persist_localdata", persist)
    assert module.main(["persist", "--repo", str(tmp_path), "--run-id", "publication-test"]) == expected
    assert calls == [(tmp_path, "publication-test")]


def test_rejected_git_push_fails_workflow_cli_and_preserves_local_evidence(tmp_path):
    repo = tmp_path / "runner"
    repo.mkdir()
    _seed_repo(repo)
    bare = tmp_path / "origin.git"
    _git(tmp_path, "init", "-q", "--bare", "--initial-branch=main", str(bare))
    _git(repo, "remote", "add", "origin", str(bare))
    _git(repo, "push", "-q", "-u", "origin", "main")
    before = _git(bare, "rev-parse", "main").stdout
    hook = bare / "hooks/pre-receive"
    hook.write_text("#!/bin/sh\necho 'test publication rejection' >&2\nexit 1\n")
    hook.chmod(0o755)
    _append_fixture(repo, "Unpublished")
    evidence = (repo / LEDGER).read_bytes()

    cli = subprocess.run([
        sys.executable, str(ROOT / "scripts/phase5_persistence.py"),
        "persist", "--repo", str(repo), "--run-id", "rejected-publication",
    ], text=True, capture_output=True)
    assert cli.returncode == 1, cli.stdout + cli.stderr
    assert "Pipeline state commit was not pushed" in cli.stdout
    assert "PHASE5_PERSISTENCE pushed" not in cli.stdout
    assert _git(bare, "rev-parse", "main").stdout == before
    assert (repo / LEDGER).read_bytes() == evidence
    assert b"Unpublished Home FC" in evidence  # retained for always-uploaded artifacts


def test_raw_candidate_updates_stay_in_cache_not_git(tmp_path):
    repo = tmp_path / 'runner'
    repo.mkdir()
    _seed_repo(repo)
    relative = 'localdata/scored_candidate_shadow_2026-10-24.jsonl'
    raw = repo / relative
    raw.write_text('old tracked snapshot\n')
    _git(repo, 'add', '-f', relative)
    _git(repo, 'commit', '-qm', 'legacy raw snapshot')
    bare = tmp_path / 'origin.git'
    _git(tmp_path, 'init', '-q', '--bare', '--initial-branch=main', str(bare))
    _git(repo, 'remote', 'add', 'origin', str(bare))
    _git(repo, 'push', '-q', '-u', 'origin', 'main')
    raw.write_text('new raw evidence that may exceed GitHub blob limits\n')
    new_raw = repo / 'localdata/scored_candidate_shadow_2026-10-25.jsonl'
    new_raw.write_text('new day evidence\n')
    assert _persistence_module().persist_localdata(repo)['status'] == 'pushed'
    assert _git(repo, 'show', f'HEAD:{relative}').stdout == 'old tracked snapshot\n'
    assert raw.read_text().startswith('new raw evidence')
    assert new_raw.read_text() == 'new day evidence\n'
    assert _git(repo, 'diff', '--cached', '--name-only').stdout == ''


def test_terminal_push_rejection_is_not_retried_and_keeps_detail(tmp_path, monkeypatch):
    repo = tmp_path / 'runner'
    repo.mkdir()
    _seed_repo(repo)
    _append_fixture(repo, 'Unpublished')
    module = _persistence_module()
    real_run = module._run
    pushes = []
    def run(repo, *args, **kwargs):
        if args[0] == 'pull':
            return subprocess.CompletedProcess(args, 0, b'', b'')
        if args[0] == 'push':
            pushes.append(args)
            return subprocess.CompletedProcess(args, 1, b'', b'remote: GH001 file exceeds 100 MB\n! [remote rejected] main (pre-receive hook declined)')
        return real_run(repo, *args, **kwargs)
    monkeypatch.setattr(module, '_run', run)
    result = module.persist_localdata(repo)
    assert len(pushes) == 1
    assert 'GH001' in result['reason']
    assert 'push race' not in result['reason']


def test_exhausted_push_race_keeps_last_rejection(tmp_path, monkeypatch):
    repo = tmp_path / 'runner'
    repo.mkdir()
    _seed_repo(repo)
    _append_fixture(repo, 'Unpublished')
    module = _persistence_module()
    real_run = module._run
    def run(repo, *args, **kwargs):
        if args[0] == 'pull':
            return subprocess.CompletedProcess(args, 0, b'', b'')
        if args[0] == 'push':
            return subprocess.CompletedProcess(args, 1, b'', b'! [rejected] main (fetch first); diagnostic retained')
        return real_run(repo, *args, **kwargs)
    monkeypatch.setattr(module, '_run', run)
    result = module.persist_localdata(repo, max_push_attempts=2)
    assert '2 bounded' in result['reason']
    assert 'diagnostic retained' in result['reason']


def test_transient_upstream_error_is_retried_in_place(tmp_path, monkeypatch):
    """A remote 500 must not turn a finished settlement step into a dead run.

    2026-10-25: `git push` was rejected with "remote: Internal Server Error".
    The pushed state was correct and complete; the run only had to try again.
    """
    repo = tmp_path / 'runner'
    repo.mkdir()
    _seed_repo(repo)
    _append_fixture(repo, 'Unpublished')
    module = _persistence_module()
    real_run = module._run
    pushes = []

    def run(repo, *args, **kwargs):
        if args[0] == 'pull':
            return subprocess.CompletedProcess(args, 0, b'', b'')
        if args[0] == 'push':
            pushes.append(args)
            if len(pushes) < 3:
                return subprocess.CompletedProcess(
                    args, 1, b'', b'remote: Internal Server Error\n'
                    b'! [remote rejected] main -> main (Internal Server Error)')
            return subprocess.CompletedProcess(args, 0, b'', b'')
        return real_run(repo, *args, **kwargs)

    monkeypatch.setattr(module, '_run', run)
    result = module.persist_localdata(repo, push_backoff=(0, 0, 0))
    assert result['status'] == 'pushed' and result['attempt'] == 3
    assert len(pushes) == 3


def test_exhausted_transient_failure_is_named_and_not_a_race(tmp_path, monkeypatch):
    repo = tmp_path / 'runner'
    repo.mkdir()
    _seed_repo(repo)
    _append_fixture(repo, 'Unpublished')
    module = _persistence_module()
    real_run = module._run

    def run(repo, *args, **kwargs):
        if args[0] == 'pull':
            return subprocess.CompletedProcess(args, 0, b'', b'')
        if args[0] == 'push':
            return subprocess.CompletedProcess(
                args, 1, b'', b'remote: Internal Server Error')
        return real_run(repo, *args, **kwargs)

    monkeypatch.setattr(module, '_run', run)
    result = module.persist_localdata(repo, max_push_attempts=2, push_backoff=(0, 0))
    assert result['status'] == 'not_persisted'
    assert 'transient push failure' in result['reason']
    assert 'push race' not in result['reason']
    assert 'Internal Server Error' in result['reason']


@pytest.mark.parametrize('source', ['scoutingstats', 'vitibet'])
def test_committed_schedule_recovery_overrides_stale_runner_cache(tmp_path, source):
    repo = tmp_path / 'runner'
    repo.mkdir()
    _seed_repo(repo)
    relative = f'localdata/schedule_{source}_2026-10.csv.gz'
    destination = repo / relative
    shutil.copy2(ROOT / relative, destination)
    expected = destination.read_bytes()
    _git(repo, 'add', relative)
    _git(repo, 'commit', '-qm', 'preserve original source schedule evidence')
    destination.write_bytes(b'stale runner cache')
    _persistence_module().restore_committed_localdata(repo)
    assert destination.read_bytes() == expected
    destination.unlink()
    _persistence_module().restore_committed_localdata(repo)
    assert destination.read_bytes() == expected


def test_queued_workflow_resolves_requested_branch_before_cache_restore():
    import yaml

    workflow = yaml.safe_load(WORKFLOW.read_text())
    assert workflow['concurrency'] == {'group': 'edge-factory-main', 'cancel-in-progress': False}
    for job_name in ('run-autonomous-agent', 'regression-tests'):
        steps = workflow['jobs'][job_name]['steps']
        checkout = next(i for i, s in enumerate(steps) if s.get('uses') == 'actions/checkout@v4')
        assert steps[checkout]['with']['ref'] == '${{ github.ref }}'
        assert 'github.sha' not in str(steps[checkout])
        for i, step in enumerate(steps):
            if step.get('uses') == 'actions/cache/restore@v4' or 'phase5_persistence.py restore' in step.get('run', ''):
                assert checkout < i


@pytest.mark.parametrize('relative', ['localdata/auto_tickets_state.json'])
def test_queued_old_sha_new_frozen_cache_race_fixed_by_branch_checkout(tmp_path, relative):
    """Real Git reproduction: never make the financial guard accept unknown stakes."""
    publisher = tmp_path / 'publisher'
    publisher.mkdir()
    _seed_repo(publisher)
    state = dict(base_pct=100., bank=39.0372, cycle_base=100., history=[], events=[],
                 open_slips=[], frozen_by_date={})
    (publisher / relative).write_text(json.dumps(state))
    _git(publisher, 'add', relative)
    _git(publisher, 'commit', '-qm', 'state when next workflow event was queued')
    event_sha = _git(publisher, 'rev-parse', 'HEAD').stdout.strip()
    bare = tmp_path / 'origin.git'
    _git(tmp_path, 'init', '-q', '--bare', '--initial-branch=main', str(bare))
    _git(publisher, 'remote', 'add', 'origin', str(bare))
    _git(publisher, 'push', '-qu', 'origin', 'main')
    stale, fresh = tmp_path / 'event-checkout', tmp_path / 'branch-checkout'
    for runner in (stale, fresh):
        _git(tmp_path, 'clone', '-q', str(bare), str(runner))
        _git(runner, 'checkout', '-q', '--detach', event_sha)

    frozen = dict(state, open_slips=[dict(date='2026-10-26', staked_pct=4.8796,
        accas=[dict(stake_pct=4.8796, odds=2.41, legs=[
            dict(match='Alpha vs Beta', market='match_over_15', odds=1.30),
            dict(match='Gamma vs Delta', market='match_over_25', odds=1.85)])])],
        frozen_by_date={'2026-10-26': dict(frozen_at='2026-10-26T11:54:14+02:00', final=True)})
    payload = json.dumps(frozen).encode()
    (publisher / relative).write_bytes(payload)
    _git(publisher, 'add', relative)
    _git(publisher, 'commit', '-qm', 'preceding run persists its frozen slip')
    _git(publisher, 'push', '-q', 'origin', 'main')
    committed_sha = _git(publisher, 'rev-parse', 'HEAD').stdout.strip()

    # Former default checkout: the event SHA plus a cache from the preceding run.
    (stale / relative).write_bytes(payload)
    with pytest.raises(_persistence_module().EvidenceMergeError, match='divergent financial histories'):
        _persistence_module().restore_committed_localdata(stale)
    assert (stale / relative).read_bytes() == payload

    # Explicit branch ref: resolve current origin/main BEFORE cache extraction.
    _git(fresh, 'fetch', '-q', 'origin', '+refs/heads/main:refs/remotes/origin/main')
    _git(fresh, 'checkout', '-q', '-B', 'main', 'refs/remotes/origin/main')
    assert _git(fresh, 'rev-parse', 'HEAD').stdout.strip() == committed_sha != event_sha
    (fresh / relative).write_bytes(payload)
    _append_fixture(fresh, 'Cached evidence')
    _persistence_module().restore_committed_localdata(fresh)
    retained = json.loads((fresh / relative).read_bytes())
    assert retained == frozen
    assert retained['bank'] == state['bank'] and retained['history'] == state['history']
    assert retained['frozen_by_date']['2026-10-26']['final'] is True
    assert 'Cached evidence Home FC' in (fresh / LEDGER).read_text()

    # A genuinely different cached stake remains fatal even at the latest tip.
    divergent = json.loads(payload)
    divergent['open_slips'][0]['accas'][0]['stake_pct'] += 1
    (fresh / relative).write_text(json.dumps(divergent))
    with pytest.raises(_persistence_module().EvidenceMergeError):
        _persistence_module().restore_committed_localdata(fresh)
    assert json.loads((fresh / relative).read_text()) == divergent


def _decision_receipt_blob(status='frozen', stamp='2026-10-27T09:00:00+02:00', **extra):
    import hashlib
    payload = dict(schema=1, status=status, context=dict(lane='main', date='2026-10-27', build_at=stamp), **extra)
    digest = hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()).hexdigest()
    return json.dumps(dict(payload, sha256=digest)).encode()


def test_cached_untracked_ticket_decision_survives_existing_restore(tmp_path):
    repo = tmp_path / 'repo'
    repo.mkdir()
    _seed_repo(repo)
    path = repo / 'localdata/auto_tickets_2026-10-27_decision.json'
    blob = _decision_receipt_blob()
    path.write_bytes(blob)
    _persistence_module().restore_committed_localdata(repo)
    compact = ticket_receipt_path(repo / 'localdata', path.name)
    assert not path.exists() and ticket_receipt_bytes(compact) == blob
    assert _git(repo, 'check-ignore', '--no-index', '-q', str(compact.relative_to(repo)), check=False).returncode == 1
    assert _git(repo, 'check-ignore', '--no-index', '-q', str(path.relative_to(repo)), check=False).returncode == 0


def test_cached_frozen_receipt_replaces_draft_only_for_independently_retained_freeze(tmp_path):
    repo = tmp_path / 'repo'
    repo.mkdir()
    _seed_repo(repo)
    module = _persistence_module()
    relative = 'localdata/auto_tickets_2026-10-27_decision.json'
    path = repo / relative
    path.write_bytes(_decision_receipt_blob('draft'))
    _git(repo, 'add', '-f', relative)
    _git(repo, 'commit', '-qm', 'draft audit')
    frozen = _decision_receipt_blob()
    path.write_bytes(frozen)
    state = dict(frozen_by_date={'2026-10-27': {'frozen_at': '2026-10-27T09:00:00+02:00'}})
    canonical = ticket_receipt_path(repo / 'localdata', path.name)
    destination = str(canonical.relative_to(repo))
    assert module._retain_ticket_decisions(repo, {module.MAIN_STATE: json.dumps(state).encode()}) == {
        destination: encode_ticket_receipt(canonical, frozen)}
    # The audit receipt itself can NEVER authorize finance or a freeze.
    assert module._retain_ticket_decisions(repo, {module.MAIN_STATE: b'{}'}) == {
        destination: encode_ticket_receipt(canonical, _decision_receipt_blob('draft'))}
    assert [ticket_receipt_bytes(p) for p in ticket_receipt_files(repo / 'localdata','auto_tickets',conflicts=True)] == [frozen]


def test_divergent_frozen_decisions_are_quarantined_not_auto_merged(tmp_path):
    repo = tmp_path / 'repo'
    repo.mkdir()
    _seed_repo(repo)
    relative = 'localdata/auto_tickets_2026-10-27_decision.json'
    path = repo / relative
    committed = _decision_receipt_blob()
    path.write_bytes(committed)
    _git(repo, 'add', '-f', relative)
    _git(repo, 'commit', '-qm', 'frozen audit')
    cached = _decision_receipt_blob(unrecognized_extra='different retained evidence')
    path.write_bytes(cached)
    _persistence_module().restore_committed_localdata(repo)
    assert not path.exists()
    assert ticket_receipt_bytes(ticket_receipt_path(repo / 'localdata', path.name)) == committed
    assert [ticket_receipt_bytes(p) for p in ticket_receipt_files(repo / 'localdata','auto_tickets',conflicts=True)] == [cached]


def test_retired_decision_parity_step_cannot_return_as_a_gate():
    """The decision-parity step replayed ENH receipts (retired 2026-11-30).

    Nothing in the workflow may reintroduce the audit or turn replay into a gate.
    """
    text = WORKFLOW.read_text()
    assert 'Ticket decision replay parity' not in text
    assert '--decision-parity' not in text
    import yaml
    steps = yaml.safe_load(text)['jobs']['run-autonomous-agent']['steps']
    assert not [s for s in steps if 'replay_harness' in s.get('run', '')]


@pytest.mark.parametrize('committed_gzip', [False, True])
@pytest.mark.parametrize('candidate_status', ['identical', 'divergent_frozen', 'draft', 'invalid'])
def test_cross_format_cached_receipts_cannot_bypass_committed_freeze(tmp_path, committed_gzip, candidate_status):
    from edgefactory.util import write_ticket_receipt
    repo = tmp_path / 'repo'
    repo.mkdir()
    _seed_repo(repo)
    base = repo / 'localdata'
    name = 'auto_tickets_2026-10-27_decision.json'
    canonical = ticket_receipt_path(base, name)
    legacy = base / name
    committed_path, cached_path = (canonical, legacy) if committed_gzip else (legacy, canonical)
    committed = _decision_receipt_blob()
    write_ticket_receipt(committed_path, committed)
    # Legacy files were tracked before the storage migration.
    _git(repo, 'add', '-f', str(committed_path.relative_to(repo)))
    financial = base / 'auto_tickets_state.json'
    financial_raw = json.dumps(dict(bank=123, history=[], open_slips=[], frozen_by_date={}), indent=2).encode()
    financial.write_bytes(financial_raw)
    _git(repo, 'add', str(financial.relative_to(repo)))
    _git(repo, 'commit', '-qm', 'committed frozen evidence and bank')
    cached = {
        'identical': committed,
        'divergent_frozen': _decision_receipt_blob(other='cached, not authoritative'),
        'draft': _decision_receipt_blob(status='draft'),
        'invalid': b'{broken',
    }[candidate_status]
    write_ticket_receipt(cached_path, cached)
    _persistence_module().restore_committed_localdata(repo)
    assert not legacy.exists()
    assert ticket_receipt_bytes(canonical) == committed
    assert financial.read_bytes() == financial_raw
    conflicts = ticket_receipt_files(base, 'auto_tickets', conflicts=True)
    if candidate_status in ('invalid', 'divergent_frozen'):
        assert cached in [ticket_receipt_bytes(p) for p in conflicts]
    else:
        assert not conflicts
    snapshot = {p: p.read_bytes() for p in base.rglob('*') if p.is_file()}
    _persistence_module().restore_committed_localdata(repo)
    assert snapshot == {p: p.read_bytes() for p in base.rglob('*') if p.is_file()}


@pytest.mark.parametrize('committed_gzip', [False, True])
@pytest.mark.parametrize('authorized', [False, True])
def test_cross_format_draft_upgrade_still_requires_independent_financial_freeze(tmp_path, committed_gzip, authorized):
    from edgefactory.util import write_ticket_receipt
    repo = tmp_path / 'repo'
    repo.mkdir()
    _seed_repo(repo)
    base = repo / 'localdata'
    name = 'auto_tickets_2026-10-27_decision.json'
    canonical, legacy = ticket_receipt_path(base, name), base / name
    head_path, cache_path = (canonical, legacy) if committed_gzip else (legacy, canonical)
    draft, frozen = _decision_receipt_blob(status='draft'), _decision_receipt_blob()
    write_ticket_receipt(head_path, draft)
    _git(repo, 'add', '-f', str(head_path.relative_to(repo)))
    _git(repo, 'commit', '-qm', 'committed draft')
    write_ticket_receipt(cache_path, frozen)
    finance = {'localdata/auto_tickets_state.json': json.dumps(dict(
        frozen_by_date={'2026-10-27': {'frozen_at': '2026-10-27T09:00:00+02:00'}})).encode()} if authorized else {}
    retained = _persistence_module()._retain_ticket_decisions(repo, finance)
    assert ticket_receipt_bytes(canonical, raw=retained[str(canonical.relative_to(repo))]) == (frozen if authorized else draft)
    assert bool(ticket_receipt_files(base, 'auto_tickets', conflicts=True)) is not authorized


def test_compressed_evidence_is_covered_by_existing_cache_clean_and_artifact_paths(tmp_path):
    from fnmatch import fnmatch
    from edgefactory.util import write_ticket_receipt
    repo = tmp_path / 'repo'
    repo.mkdir()
    _seed_repo(repo)
    path = ticket_receipt_path(repo / 'localdata', 'auto_tickets_2026-10-27_decision.json')
    # Complete real hash-checked receipt in the one lane's own name.
    payload = json.loads(_decision_receipt_blob())
    payload['context']['lane'] = 'main'
    payload.pop('sha256')
    import hashlib
    payload['sha256'] = hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
    original = json.dumps(payload).encode()
    write_ticket_receipt(path, original)
    _persistence_module().restore_committed_localdata(repo)
    assert ticket_receipt_bytes(path) == original
    relative = path.relative_to(repo).as_posix()
    assert _git(repo, 'check-ignore', '--no-index', '-q', relative, check=False).returncode == 1
    import yaml
    workflow = yaml.safe_load(WORKFLOW.read_text())
    steps = workflow['jobs']['pipeline']['steps'] if 'pipeline' in workflow['jobs'] else next(iter(workflow['jobs'].values()))['steps']
    report_steps = [s for s in steps if s.get('with', {}).get('name') == 'EdgeFactory-Reports']
    assert any(fnmatch(relative, pattern)
               for step in report_steps for pattern in step['with']['path'].splitlines())
    cache_steps = [s for s in steps if 'actions/cache' in s.get('uses', '')]
    assert any(any(fnmatch(relative, pattern.rstrip('/') + '/**') for pattern in s.get('with', {}).get('path', '').splitlines()) for s in cache_steps)


@pytest.mark.parametrize('committed_gzip', [False, True])
def test_corrupt_gzip_cache_is_quarantined_byte_exactly(tmp_path, committed_gzip):
    from edgefactory.util import write_ticket_receipt
    repo = tmp_path / 'repo'
    repo.mkdir()
    _seed_repo(repo)
    base = repo / 'localdata'
    name = 'auto_tickets_2026-10-27_decision.json'
    canonical = ticket_receipt_path(base, name)
    head = canonical if committed_gzip else base / name
    original = _decision_receipt_blob()
    write_ticket_receipt(head, original)
    _git(repo, 'add', '-f', str(head.relative_to(repo)))
    _git(repo, 'commit', '-qm', 'committed receipt')
    canonical.parent.mkdir(parents=True, exist_ok=True)
    damaged = b'not a valid gzip stream'
    canonical.write_bytes(damaged)
    _persistence_module().restore_committed_localdata(repo)
    assert ticket_receipt_bytes(canonical) == original
    assert [ticket_receipt_bytes(p) for p in ticket_receipt_files(base, 'auto_tickets', conflicts=True)] == [damaged]


def test_divergent_untracked_format_aliases_remain_visible_as_a_conflict(tmp_path):
    from edgefactory.util import write_ticket_receipt
    repo = tmp_path / 'repo'
    repo.mkdir()
    _seed_repo(repo)
    base = repo / 'localdata'
    name = 'auto_tickets_2026-10-27_decision.json'
    first, second = _decision_receipt_blob(first=True), _decision_receipt_blob(second=True)
    (base / name).write_bytes(first)
    canonical = ticket_receipt_path(base, name)
    write_ticket_receipt(canonical, second)
    _persistence_module().restore_committed_localdata(repo)
    assert ticket_receipt_bytes(canonical) in (first, second)
    conflicts = ticket_receipt_files(base, 'auto_tickets', conflicts=True)
    assert conflicts
    assert {ticket_receipt_bytes(canonical), *(ticket_receipt_bytes(p) for p in conflicts)} == {first, second}


def _approved_freeze_fixture(repo, *, seed=True):
    import copy
    import auto_tickets as at
    if seed:
        _seed_repo(repo)
    module = _persistence_module()
    relative = module.MAIN_STATE
    prefix = 'auto_tickets'
    day, stamp = '2026-10-28', '2026-10-28T10:13:23+02:00'
    plan = [{'legs':[dict(match='Alpha vs Beta',pick='over',market='match_over_25',odds=1.4),
                     dict(match='Gamma vs Delta',pick='under',market='match_under_35',odds=1.5)],
             'odds':2.1,'stake_pct':25.}]
    head = dict(base_pct=100., bank=100., cycle_base=100., history=[],events=[],
                open_slips=[],frozen_by_date={},integrity_recovery={'pending_cached_freeze':dict(
                 status='approved',date=day,source_run_id='40647275279',source_head='abc',
                 frozen_minute='2026-10-28T10:13',card=[[[l['match'],l['pick'],l['market'],l['odds']]
                                                     for l in a['legs']] for a in plan])})
    (repo/relative).write_text(json.dumps(head))
    card = repo/'localdata'/f'{prefix}_{day}.txt'
    card.write_text('OLD DRAFT')
    _git(repo,'add',relative,str(card.relative_to(repo)))
    _git(repo,'commit','-qm','explicit approved freeze recovery, unchanged money')
    cache=copy.deepcopy(head)
    cache['open_slips']=[dict(date=day,accas=plan,staked_pct=25.)]
    cache['frozen_by_date']={day:dict(frozen_at=stamp,final=True,lock_source='state')}
    (repo/relative).write_text(json.dumps(cache))
    context=dict(lane='main',date=day,build_at='2026-10-28T10:13:23.123456+02:00',bank_total=100.,bank_eff=100.)
    payload=dict(schema=1,status='frozen',context=context,plan=plan,card_identity=at.ticket_card_identity(plan),
                 execution_provenance=dict(run_id='40647275279',checkout_head_at_capture='abc'))
    payload['sha256']=at._decision_digest(payload)
    legacy=repo/'localdata'/f'{prefix}_{day}_decision.json'
    legacy.write_text(json.dumps(payload))
    text='ENHANCEMENT TICKETS\nAlpha vs Beta @ 1.40\nGamma vs Delta @ 1.50\nFROZEN AT 10:13 - FINAL\n'
    card.write_text(text)
    return module,relative,head,cache,legacy,card,text


def test_approved_freeze_recovers_from_existing_cache_without_recut_or_history_change(tmp_path):
    repo=tmp_path/'repo';repo.mkdir()
    module,relative,head,cache,legacy,card,text=_approved_freeze_fixture(repo)
    expected=json.loads(legacy.read_text())
    module.restore_committed_localdata(repo)
    recovered=json.loads((repo/relative).read_text())
    for field in ('bank','base_pct','cycle_base','history','events'):
        assert recovered[field]==head[field]
    assert recovered['open_slips']==cache['open_slips']
    assert recovered['frozen_by_date']==cache['frozen_by_date']
    assert recovered['integrity_recovery']['pending_cached_freeze']['status']=='recovered'
    assert card.read_text()==text
    assert not legacy.exists()
    canonical=ticket_receipt_path(repo/'localdata',legacy.name)
    assert json.loads(ticket_receipt_bytes(canonical))==expected
    assert not ticket_receipt_files(repo/'localdata','auto_tickets',conflicts=True)
    # Commit the recovery, then a normal restore is a read/reprint, not a recut.
    _git(repo,'add','-A','localdata');_git(repo,'commit','-qm','recovered original freeze')
    before=(repo/relative).read_bytes(),card.read_bytes(),canonical.read_bytes()
    module.restore_committed_localdata(repo)
    assert before==((repo/relative).read_bytes(),card.read_bytes(),canonical.read_bytes())


@pytest.mark.parametrize('damage',['no_approval','bank','history','other_lock','other_position','stake','card',
                                    'receipt_hash','source_run','source_head','second','text','missing_receipt',
                                    'missing_lock','missing_state','bad_total','acca_price','legacy_lock',
                                    'committed_frozen_text','lane','date','context_bank','context_free'])
def test_approved_freeze_recovery_refuses_unknown_changes_before_any_checkout(tmp_path,damage):
    import auto_tickets as at
    repo=tmp_path/'repo';repo.mkdir()
    module,relative,head,cache,receipt,card,text=_approved_freeze_fixture(repo)
    if damage=='no_approval':
        head['integrity_recovery'].clear();(repo/relative).write_text(json.dumps(head))
        _git(repo,'add',relative);_git(repo,'commit','-qm','no recovery authorization')
    if damage=='committed_frozen_text':
        card.write_text('FROZEN AT 07:00 - FINAL');_git(repo,'add',str(card.relative_to(repo)))
        _git(repo,'commit','-qm','existing committed frozen text')
        card.write_text(text)
    if damage=='missing_lock': cache['frozen_by_date'].clear()
    if damage=='legacy_lock': (repo/'localdata'/'auto_tickets_2026-10-28.frozen').write_text('existing freeze')
    if damage=='bad_total': cache['open_slips'][0]['staked_pct']=float('nan')
    if damage=='acca_price': cache['open_slips'][0]['accas'][0]['odds']=100.
    if damage=='bank': cache['bank']+=1
    if damage=='history': cache['history']=[dict(date='2026-10-27',staked_pct=1.,returned_pct=0.,accas=[])]
    if damage=='other_lock': cache['frozen_by_date']['2026-10-27']={}
    if damage=='other_position': cache['open_slips'].append(dict(date='2026-10-29',accas=[]))
    if damage=='stake': cache['open_slips'][0]['accas'][0]['stake_pct']+=1
    if damage=='card': cache['open_slips'][0]['accas'][0]['legs'][0]['match']='Other vs Club'
    if damage in ('receipt_hash','source_run','source_head','second','lane','date','context_bank','context_free'):
        payload=json.loads(receipt.read_text());payload.pop('sha256')
        if damage=='source_run': payload['execution_provenance']['run_id']='wrong'
        if damage=='source_head': payload['execution_provenance']['checkout_head_at_capture']='wrong'
        if damage=='second': payload['context']['build_at']='2026-10-28T10:13:24.123456+02:00'
        if damage=='lane': payload['context']['lane']='enh'
        if damage=='date': payload['context']['date']='2026-10-29'
        if damage=='context_bank': payload['context']['bank_total']+=1
        if damage=='context_free': payload['context']['bank_eff']+=1
        payload['sha256']='broken' if damage=='receipt_hash' else at._decision_digest(payload)
        receipt.write_text(json.dumps(payload))
    if damage=='text': card.write_text('different draft')
    if damage=='missing_receipt': receipt.unlink()
    (repo/relative).write_text(json.dumps(cache))
    if damage=='missing_state': (repo/relative).unlink()
    before={p:p.read_bytes() for p in (repo/'localdata').rglob('*') if p.is_file()}
    with pytest.raises(module.EvidenceMergeError): module.restore_committed_localdata(repo)
    assert before=={p:p.read_bytes() for p in (repo/'localdata').rglob('*') if p.is_file()}



def test_current_run_recovery_approvals_do_not_change_any_committed_financial_field():
    module=_persistence_module()
    for relative in (module.MAIN_STATE,):
        committed=json.loads(_git(ROOT,'show',f'HEAD:{relative}').stdout)
        working=json.loads((ROOT/relative).read_text())
        assert module._financial_fingerprint(committed)==module._financial_fingerprint(working)


def _multipart_receipt_limits(monkeypatch):
    from edgefactory import util
    monkeypatch.setattr(util, 'TICKET_RECEIPT_MAX_FILE_BYTES', 4096)
    monkeypatch.setattr(util, '_TICKET_RECEIPT_PART_BYTES', 1024)


def _large_decision_blob(status='frozen', seed=1):
    import random
    return _decision_receipt_blob(status=status, exact_evidence=random.Random(seed).randbytes(9000).hex())


def test_oversized_cached_receipt_persists_bounded_blobs_and_parts_ride_the_artifact_lane(tmp_path, monkeypatch):
    """Post-2026-11-baseline storage contract, asserted with the old test's rigor.

    The retired version demanded that HEAD supply every receipt byte -- that
    architecture is exactly what bloated the repository. The current contract:
    git history carries only bounded receipt files (the manifest IS the git
    record) while content-addressed shards ride the actions/cache + 30-day
    workflow-artifact lanes. This test pins:
      1. persist pushes with every new blob under the emulated GitHub limit;
      2. no shard path ever enters HEAD, while the bounded manifest does;
      3. a cold clone recovers the financial record byte-exact and reassembles
         the full receipt once the artifact lane supplies its parts
         (integrity-verified by util.ticket_receipt_bytes);
      4. restore completes on that clone and never rewrites the money record.
    """
    import gzip
    from edgefactory import util
    _multipart_receipt_limits(monkeypatch)
    repo = tmp_path / 'repo'
    repo.mkdir()
    _seed_repo(repo)
    remote = tmp_path / 'origin.git'
    _git(tmp_path, 'init', '--bare', '-q', '--initial-branch=main', str(remote))
    _git(repo, 'remote', 'add', 'origin', str(remote))
    _git(repo, 'push', '-qu', 'origin', 'main')
    # Emulate GitHub's per-new-blob limit at a cheap test size. The OLD seed
    # tree can contain larger files; only newly pushed objects are checked.
    hook = remote / 'hooks/pre-receive'
    hook.write_text('''#!/usr/bin/env python3
import subprocess,sys
for line in sys.stdin:
 old,new,ref=line.split()
 args=['git','rev-list','--objects',new]
 if old != '0'*40: args.append('^'+old)
 for row in subprocess.check_output(args,text=True).splitlines():
  oid=row.split()[0]
  if subprocess.check_output(['git','cat-file','-t',oid],text=True).strip()=='blob':
   if int(subprocess.check_output(['git','cat-file','-s',oid]))>4096:
    print('oversized new blob',file=sys.stderr);sys.exit(1)
''')
    hook.chmod(0o755)
    path = util.ticket_receipt_path(repo / 'localdata', 'auto_tickets_2026-10-27_decision.json')
    path.parent.mkdir(parents=True)
    original = _large_decision_blob()
    stored = gzip.compress(original, mtime=123)
    assert len(stored) > 4096
    path.write_bytes(stored)  # an older runner's cached single gzip file
    financial = repo / 'localdata/auto_tickets_state.json'
    financial_raw = json.dumps(dict(bank=123, history=[], open_slips=[], frozen_by_date={}), indent=2).encode()
    financial.write_bytes(financial_raw)
    result = _persistence_module().persist_localdata(repo, run_id='multipart-test')
    assert result['status'] == 'pushed'
    assert util._ticket_receipt_stored_bytes(path, path.read_bytes()) == stored
    assert financial.read_bytes() == financial_raw
    # (2) The pre-receive hook already rejected nothing; reinforce *why*: the
    # bounded manifest is the git record and no shard enters history.
    head_files = _git(repo, 'ls-tree', '-r', '--name-only', 'HEAD').stdout.splitlines()
    assert not [f for f in head_files if '.part-' in f]
    assert path.relative_to(repo).as_posix() in head_files
    fresh = tmp_path / 'cold-clone'
    _git(tmp_path, 'clone', '-q', str(remote), str(fresh))
    clone_path = fresh / path.relative_to(repo)
    assert (fresh / financial.relative_to(repo)).read_bytes() == financial_raw
    assert all(p.stat().st_size <= 4096 for p in clone_path.parent.iterdir() if p.is_file())
    # (3) The artifact/cache lane supplies the content-addressed shards.
    parts = {p.name: p.read_bytes() for p in path.parent.glob(path.name + '.part-*')}
    assert parts, 'oversized cached receipt must have been sharded in the worktree'
    for name, blob in parts.items():
        (clone_path.parent / name).write_bytes(blob)
    assert util.ticket_receipt_bytes(clone_path) == original
    # (4) restore: money byte-exact, receipt still readable from retained shards.
    _persistence_module().restore_committed_localdata(fresh)
    assert util.ticket_receipt_bytes(clone_path) == original
    assert util._ticket_receipt_stored_bytes(clone_path, clone_path.read_bytes()) == stored
    assert (fresh / financial.relative_to(repo)).read_bytes() == financial_raw


@pytest.mark.parametrize('authorized', [False, True])
def test_multipart_draft_upgrade_requires_independent_financial_freeze(tmp_path, monkeypatch, authorized):
    from edgefactory import util
    _multipart_receipt_limits(monkeypatch)
    repo = tmp_path / 'repo'
    repo.mkdir()
    _seed_repo(repo)
    path = util.ticket_receipt_path(repo / 'localdata', 'auto_tickets_2026-10-27_decision.json')
    draft, frozen = _large_decision_blob(status='draft'), _large_decision_blob(seed=2)
    util.write_ticket_receipt(path, draft)
    _git(repo, 'add', '-f', 'localdata')  # *.part-* ignored since 2026-11 baseline; simulated pre-baseline HEAD needs -f
    _git(repo, 'commit', '-qm', 'committed multipart draft')
    util.write_ticket_receipt(path, frozen)
    finance = {'localdata/auto_tickets_state.json': json.dumps(dict(
        frozen_by_date={'2026-10-27': {'frozen_at': '2026-10-27T09:00:00+02:00'}})).encode()} if authorized else {}
    blobs = _persistence_module()._retain_ticket_decisions(repo, finance)
    assert util.ticket_receipt_bytes(path, raw=blobs[str(path.relative_to(repo))],
        read_part=lambda name: blobs[str(path.with_name(name).relative_to(repo))]) == (frozen if authorized else draft)
    conflicts = util.ticket_receipt_files(repo / 'localdata', 'auto_tickets', conflicts=True)
    assert bool(conflicts) is not authorized
    if conflicts:
        assert util.ticket_receipt_bytes(conflicts[0]) == frozen


@pytest.mark.parametrize('cached', ['divergent', 'missing_part', 'corrupt_part'])
def test_committed_multipart_freeze_restores_from_head_and_retains_conflicts(
        tmp_path, monkeypatch, cached):
    from edgefactory import util
    _multipart_receipt_limits(monkeypatch)
    repo = tmp_path / 'repo'
    repo.mkdir()
    _seed_repo(repo)
    path = util.ticket_receipt_path(repo / 'localdata', 'auto_tickets_2026-10-27_decision.json')
    original = _large_decision_blob()
    util.write_ticket_receipt(path, original)
    financial = repo / 'localdata/auto_tickets_state.json'
    financial_raw = json.dumps(dict(bank=123, history=[], open_slips=[], frozen_by_date={}), indent=2).encode()
    financial.write_bytes(financial_raw)
    _git(repo, 'add', '-f', 'localdata')  # *.part-* ignored since 2026-11 baseline; simulated pre-baseline HEAD needs -f
    _git(repo, 'commit', '-qm', 'committed frozen multipart evidence')
    if cached == 'divergent':
        util.write_ticket_receipt(path, _large_decision_blob(seed=2))
    else:
        part = next(path.parent.glob(path.name + '.part-*'))
        if cached == 'missing_part':
            part.unlink()
        else:
            part.write_bytes(b'damaged bytes retained as evidence')
    _persistence_module().restore_committed_localdata(repo)
    assert util.ticket_receipt_bytes(path) == original
    assert financial.read_bytes() == financial_raw
    conflicts = util.ticket_receipt_files(repo / 'localdata', 'auto_tickets', conflicts=True)
    assert len(conflicts) == 1
    if cached == 'divergent':
        assert util.ticket_receipt_bytes(conflicts[0]) == _large_decision_blob(seed=2)
    if cached == 'corrupt_part':
        backups = list(path.parent.glob('receipt_part_conflict_*.bin.gz'))
        assert backups and util.ticket_receipt_bytes(backups[0]) == b'damaged bytes retained as evidence'


def test_persistence_refuses_missing_part_before_staging_financial_changes(tmp_path, monkeypatch):
    """A receipt dated TODAY may be this run's own write: refuse to entrench it.

    Historical manifests (shards lost in an earlier cache generation) are a
    different case now: they are recorded beside the manifest and the run
    continues, so an old receipt can never block publication of the money again.
    """
    from datetime import date
    from edgefactory import util
    _multipart_receipt_limits(monkeypatch)
    repo = tmp_path / 'repo'
    repo.mkdir()
    _seed_repo(repo)
    path = util.ticket_receipt_path(
        repo / 'localdata', f'auto_tickets_{date.today().isoformat()}_decision.json')
    util.write_ticket_receipt(path, _large_decision_blob())
    next(path.parent.glob(path.name + '.part-*')).unlink()
    financial = repo / 'localdata/auto_tickets_state.json'
    financial.write_text('{"bank":123}')
    head = _git(repo, 'rev-parse', 'HEAD').stdout
    result = _persistence_module().persist_localdata(repo)
    assert result['status'] == 'not_persisted'
    assert 'storage validation failed' in result['reason']
    assert _git(repo, 'rev-parse', 'HEAD').stdout == head
    assert not _git(repo, 'diff', '--cached', '--name-only').stdout
    assert financial.read_text() == '{"bank":123}'


def _pin_approved_freeze(repo, module, relative, head, cache, *, keep_card=False):
    """Synthetic snapshots exercise the same exact-pair approval as the log."""
    approval = head['integrity_recovery']['pending_cached_freeze']
    if not keep_card:
        approval.pop('card')
    approval['committed_financial_sha256'] = module._financial_fingerprint(head)
    approval['cached_financial_sha256'] = module._financial_fingerprint(cache)
    (repo / relative).write_text(json.dumps(head))
    _git(repo, 'add', relative)
    _git(repo, 'commit', '-qm', 'explicit exact-snapshot freeze approval')
    (repo / relative).write_text(json.dumps(cache))
    return approval


@pytest.mark.parametrize('multipart', [False, True])
def test_exact_snapshot_approval_recovers_only_original_freeze_without_money_changes(
        tmp_path, monkeypatch, multipart):
    import random
    import auto_tickets as at
    from edgefactory import util
    repo = tmp_path / 'repo'
    repo.mkdir()
    module, relative, head, cache, receipt, card, text = _approved_freeze_fixture(repo)
    approval = _pin_approved_freeze(repo, module, relative, head, cache)
    original = receipt.read_bytes()
    if multipart:
        payload = json.loads(original)
        payload.pop('sha256')
        payload['extra_evidence'] = random.Random(1).randbytes(9000).hex()
        payload['sha256'] = at._decision_digest(payload)
        original = json.dumps(payload).encode()
        _multipart_receipt_limits(monkeypatch)
        canonical = util.ticket_receipt_path(repo / 'localdata', receipt.name)
        util.write_ticket_receipt(canonical, original)
        receipt.unlink()
        assert list(canonical.parent.glob(canonical.name + '.part-*'))
    module.restore_committed_localdata(repo)
    recovered = json.loads((repo / relative).read_bytes())
    for key in ('base_pct', 'bank', 'cycle_base', 'history', 'events'):
        assert recovered[key] == head[key]
    assert recovered['open_slips'] == cache['open_slips']
    assert recovered['frozen_by_date'] == cache['frozen_by_date']
    assert module._financial_fingerprint(recovered) == approval['cached_financial_sha256']
    assert recovered['integrity_recovery']['pending_cached_freeze']['status'] == 'recovered'
    assert card.read_text() == text
    prefix = 'auto_tickets'
    canonical = util.ticket_receipt_path(repo / 'localdata', f'{prefix}_2026-10-28_decision.json')
    assert util.ticket_receipt_bytes(canonical) == original
    _git(repo, 'add', '-A', 'localdata')
    _git(repo, 'commit', '-qm', 'persist exact original freeze')
    before = {p: p.read_bytes() for p in (repo / 'localdata').rglob('*') if p.is_file()}
    module.restore_committed_localdata(repo)
    after = {p: p.read_bytes() for p in (repo / 'localdata').rglob('*') if p.is_file()}
    assert before == after
    assert util.ticket_receipt_bytes(canonical) == original
    assert json.loads((repo / relative).read_bytes())['frozen_by_date'] == cache['frozen_by_date']


@pytest.mark.parametrize('damage', ['unbound', 'before', 'after', 'bad_hash', 'missing_before',
    'bank', 'history', 'events', 'cycle', 'other_lock', 'other_position', 'stake',
    'bad_total', 'price', 'receipt_hash', 'source_run', 'source_head', 'receipt_plan',
    'text', 'missing_receipt', 'committed_frozen_text'])
def test_exact_snapshot_authority_never_bypasses_independent_recovery_checks(tmp_path, damage):
    import auto_tickets as at
    repo = tmp_path / 'repo'
    repo.mkdir()
    module, relative, head, cache, receipt, card, text = _approved_freeze_fixture(repo)
    if damage == 'bank': cache['bank'] += 1
    if damage == 'history': cache['history'] = [dict(date='2026-10-27', staked_pct=1., returned_pct=0., accas=[])]
    if damage == 'events': cache['events'] = [{'action': 'unknown'}]
    if damage == 'cycle': cache['cycle_base'] += 1
    if damage == 'other_lock': cache['frozen_by_date']['2026-10-27'] = {'final': True}
    if damage == 'other_position': cache['open_slips'].append(dict(date='2026-10-29', accas=[]))
    if damage == 'stake': cache['open_slips'][0]['accas'][0]['stake_pct'] += 1
    if damage == 'bad_total': cache['open_slips'][0]['staked_pct'] += 1
    if damage == 'price': cache['open_slips'][0]['accas'][0]['odds'] += 1
    # Deliberately authorize the damaged snapshot's hash: the money, card and
    # evidence checks must STILL refuse it, not trust a fingerprint alone.
    approval = _pin_approved_freeze(repo, module, relative, head, cache)
    if damage == 'unbound':
        approval.pop('cached_financial_sha256')
        approval.pop('committed_financial_sha256')
    if damage == 'before': approval['committed_financial_sha256'] = '0' * 64
    if damage == 'after': approval['cached_financial_sha256'] = '0' * 64
    if damage == 'bad_hash': approval['cached_financial_sha256'] = True
    if damage == 'missing_before': approval.pop('committed_financial_sha256')
    if damage in ('unbound', 'before', 'after', 'bad_hash', 'missing_before'):
        (repo / relative).write_text(json.dumps(head))
        _git(repo, 'add', relative)
        _git(repo, 'commit', '-qm', 'malformed or mismatched approval')
        (repo / relative).write_text(json.dumps(cache))
    if damage in ('receipt_hash', 'source_run', 'source_head', 'receipt_plan'):
        payload = json.loads(receipt.read_text())
        payload.pop('sha256')
        if damage == 'source_run': payload['execution_provenance']['run_id'] = 'wrong'
        if damage == 'source_head': payload['execution_provenance']['checkout_head_at_capture'] = 'wrong'
        if damage == 'receipt_plan': payload['plan'][0]['legs'][0]['match'] = 'Other vs Club'
        payload['sha256'] = 'broken' if damage == 'receipt_hash' else at._decision_digest(payload)
        receipt.write_text(json.dumps(payload))
    if damage == 'text': card.write_text('wrong card')
    if damage == 'missing_receipt': receipt.unlink()
    if damage == 'committed_frozen_text':
        card.write_text('FROZEN AT 07:00 - FINAL')
        _git(repo, 'add', str(card.relative_to(repo)))
        _git(repo, 'commit', '-qm', 'already frozen HEAD text')
        card.write_text(text)
    before = {p: p.read_bytes() for p in (repo / 'localdata').rglob('*') if p.is_file()}
    with pytest.raises(module.EvidenceMergeError):
        module.restore_committed_localdata(repo)
    assert before == {p: p.read_bytes() for p in (repo / 'localdata').rglob('*') if p.is_file()}


@pytest.mark.parametrize('different_card', [False, True])
def test_main_card_approval_with_head_pin_accepts_only_the_committed_card(tmp_path, different_card):
    repo = tmp_path / 'repo'
    repo.mkdir()
    module, relative, head, cache, receipt, card, text = _approved_freeze_fixture(repo)
    approval = _pin_approved_freeze(repo, module, relative, head, cache, keep_card=True)
    approval.pop('cached_financial_sha256')
    (repo / relative).write_text(json.dumps(head))
    _git(repo, 'add', relative)
    _git(repo, 'commit', '-qm', 'HEAD-bound literal card approval')
    if different_card:
        cache['open_slips'][0]['accas'][0]['legs'][0]['match'] = 'Different vs Opponent'
    (repo / relative).write_text(json.dumps(cache))
    before = {p: p.read_bytes() for p in (repo / 'localdata').rglob('*') if p.is_file()}
    if different_card:
        with pytest.raises(module.EvidenceMergeError, match='card differs'):
            module.restore_committed_localdata(repo)
        assert before == {p: p.read_bytes() for p in (repo / 'localdata').rglob('*') if p.is_file()}
    else:
        module.restore_committed_localdata(repo)
        recovered = json.loads((repo / relative).read_bytes())
        assert recovered['bank'] == head['bank'] and recovered['history'] == head['history']
        assert recovered['open_slips'] == cache['open_slips']
        assert recovered['frozen_by_date'] == cache['frozen_by_date']


@pytest.mark.parametrize('damage', ['none', 'hash', 'context'])
def test_identical_multipart_bundle_decodes_once_but_still_checks_signed_payload(
        tmp_path, monkeypatch, capsys, damage):
    from edgefactory import util
    _multipart_receipt_limits(monkeypatch)
    repo = tmp_path / 'repo'
    repo.mkdir()
    _seed_repo(repo)
    original = _decision_receipt_blob(
        exact_evidence={'unicode': 'Śląsk — São Paulo 🏟', 'floats': [-0.0, 1e-20, 1e25],
                        'nested': [None, True, {'z': 3, 'a': 'quoted " slash \\'}]},
        large=json.loads(_large_decision_blob())['exact_evidence'])
    payload = json.loads(original)
    if damage == 'hash':
        payload['sha256'] = '0' * 64
        original = json.dumps(payload).encode()
    elif damage == 'context':
        payload['context']['lane'] = 'enh'
        unsigned = {k: v for k, v in payload.items() if k != 'sha256'}
        import hashlib
        payload['sha256'] = hashlib.sha256(json.dumps(unsigned, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
        original = json.dumps(payload).encode()
    path = util.ticket_receipt_path(repo / 'localdata', 'auto_tickets_2026-10-27_decision.json')
    util.write_ticket_receipt(path, original)
    stored = {p: p.read_bytes() for p in path.parent.iterdir()}
    assert len(stored) > 2
    _git(repo, 'add', '-f', 'localdata')  # *.part-* ignored since 2026-11 baseline; simulated pre-baseline HEAD needs -f
    _git(repo, 'commit', '-qm', 'identical signed multipart evidence')
    decode = util.ticket_receipt_bytes
    calls = []
    def counting(*args, **kwargs):
        calls.append((args, kwargs))
        return decode(*args, **kwargs)
    monkeypatch.setattr(_persistence_module(), 'ticket_receipt_bytes', counting)
    retained = _persistence_module()._retain_ticket_decisions(repo, {})
    assert all(retained[p.relative_to(repo).as_posix()] == b for p, b in stored.items())
    if damage == 'none':
        assert len(calls) == 1  # verified HEAD decompression reused, not parsed twice
        assert 'conflict' not in capsys.readouterr().out.lower()
    else:
        assert 'conflict' in capsys.readouterr().out.lower()
        conflicts = util.ticket_receipt_files(repo / 'localdata', 'auto_tickets', conflicts=True)
        assert len(conflicts) == 1 and decode(conflicts[0]) == original


def test_batched_restore_uses_exact_paths_and_preserves_cached_append_only_rows(tmp_path, monkeypatch):
    repo = tmp_path / 'repo'
    repo.mkdir()
    _seed_repo(repo)
    paths = [repo / 'localdata' / f'ordinary file Ś {i:03d}.json' for i in range(260)]
    for i, path in enumerate(paths):
        path.write_text(json.dumps({'i': i}))
    expected = {p: p.read_bytes() for p in paths}
    _git(repo, 'add', '-f', 'localdata')
    _git(repo, 'commit', '-qm', 'ordinary tracked data')
    for path in paths:
        path.write_text('stale cache')
    _append_fixture(repo, 'New cached evidence')
    protected = (repo / LEDGER).read_bytes()
    module = _persistence_module()
    original_run, batches = module._run, []
    def recording(repo, *args, **kwargs):
        if args[:3] == ('checkout', 'HEAD', '--'):
            batches.append(args[3:])
        return original_run(repo, *args, **kwargs)
    monkeypatch.setattr(module, '_run', recording)
    result = module.restore_committed_localdata(repo)
    assert len(batches) == 3 and all(0 < len(b) <= 128 for b in batches)
    flattened = [p for batch in batches for p in batch]
    assert len(flattened) == len(set(flattened)) == result['restored_tracked_files']
    assert LEDGER not in flattened
    assert all(p.relative_to(repo).as_posix() in flattened for p in paths)
    assert all(p.read_bytes() == blob for p, blob in expected.items())
    assert (repo / LEDGER).read_bytes() == protected


def test_batched_checkout_failure_is_not_reported_as_success(tmp_path, monkeypatch):
    repo = tmp_path / 'repo'
    repo.mkdir()
    _seed_repo(repo)
    module = _persistence_module()
    original_run = module._run
    def failing(repo, *args, **kwargs):
        if args[:3] == ('checkout', 'HEAD', '--'):
            return subprocess.CompletedProcess(args, 1, stdout=b'', stderr=b'checkout failed')
        return original_run(repo, *args, **kwargs)
    monkeypatch.setattr(module, '_run', failing)
    with pytest.raises(RuntimeError, match='could not restore committed localdata batch'):
        module.restore_committed_localdata(repo)


def test_validate_staged_blob_sizes_unstages_oversized_file(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _seed_repo(repo)
    module = _persistence_module()
    oversized = repo / "localdata" / "oversized_telemetry.json"
    oversized.write_bytes(b"x" * 1024)
    _git(repo, "add", "-f", "localdata/oversized_telemetry.json")
    assert "localdata/oversized_telemetry.json" in _git(repo, "diff", "--cached", "--name-only").stdout

    # With a small max_bytes limit, it must be unstaged
    module._validate_staged_blob_sizes(repo, max_bytes=512)
    assert "localdata/oversized_telemetry.json" not in _git(repo, "diff", "--cached", "--name-only").stdout
    assert oversized.exists()  # unlinked from index, but preserved on disk for cache/artifact


def test_validate_staged_blob_sizes_unstages_excess_parts(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _seed_repo(repo)
    module = _persistence_module()
    part_dir = repo / "localdata" / "phase5_reconciliation" / "ticket_decisions"
    part_dir.mkdir(parents=True, exist_ok=True)
    parts = []
    for i in range(5):
        p = part_dir / f"test_decision.json.gz.part-{'a' * 63}{i}"
        p.write_bytes(b"chunk")
        # *.part-* is ignored since the 2026-11 lean baseline, so shards can
        # only reach the index by force -- -f mirrors that reality here.
        _git(repo, "add", "-f", str(p))
        parts.append(p)
    assert len([p for p in _git(repo, "diff", "--cached", "--name-only").stdout.splitlines() if ".part-" in p]) == 5

    # With max_parts=2, excess parts must be unstaged
    module._validate_staged_blob_sizes(repo, max_parts=2)
    cached_parts = [p for p in _git(repo, "diff", "--cached", "--name-only").stdout.splitlines() if ".part-" in p]
    assert len(cached_parts) == 2


def test_validate_staged_blob_sizes_unstages_force_added_ignored_paths(tmp_path):
    """2026-11 lean-baseline tripwire: ``git add -f`` cannot smuggle the dump
    and dated-cache families (which .gitignore blocks) into a bot commit, while
    a path tracked before its family was ignored keeps updating normally."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _seed_repo(repo)
    module = _persistence_module()

    # Legacy file committed before its family was ignored (stands in for the
    # real repo's picks_audit_rolling.json): staged modifications survive.
    rolling = repo / "localdata" / "picks_audit_rolling.json"
    rolling.write_text("{}")
    _git(repo, "add", "-f", "localdata/picks_audit_rolling.json")
    _git(repo, "commit", "-qm", "track legacy rolling ledger")
    rolling.write_text('{"updated": 1}')

    dump = repo / "localdata" / "picks_2026-11-14.json"  # raw pick dump family
    dump.write_text("[]")
    shard = repo / "localdata" / "bundle.json.part-00"
    shard.write_bytes(b"chunk")
    _git(repo, "add", "-f", "localdata/picks_2026-11-14.json",
         "localdata/picks_audit_rolling.json", "localdata/bundle.json.part-00")
    staged_before = _git(repo, "diff", "--cached", "--name-only").stdout.splitlines()
    assert set(staged_before) == {
        "localdata/picks_2026-11-14.json",
        "localdata/picks_audit_rolling.json",
        "localdata/bundle.json.part-00",
    }

    module._validate_staged_blob_sizes(repo)

    staged_after = _git(repo, "diff", "--cached", "--name-only").stdout.splitlines()
    # Dump and shard are unstaged (the shard trips both the max_parts lane and
    # the ignore lane; either protects history). The legacy path survives.
    assert staged_after == ["localdata/picks_audit_rolling.json"]
    assert dump.exists() and shard.exists()  # preserved on disk for cache/artifacts


def test_ticket_receipt_storage_rejects_excess_parts(tmp_path, monkeypatch):
    from edgefactory import util
    monkeypatch.setattr(util, "TICKET_RECEIPT_MAX_PARTS", 2)
    monkeypatch.setattr(util, "TICKET_RECEIPT_MAX_FILE_BYTES", 100)
    monkeypatch.setattr(util, "_TICKET_RECEIPT_PART_BYTES", 50)
    path = tmp_path / "test_decision.json.gz"
    # 150 bytes requires 3 parts (> max of 2)
    with pytest.raises(ValueError, match="exceeds maximum storage limit of 2 parts"):
        util._ticket_receipt_storage(path, b"x" * 150)


def test_persist_retains_committed_manifest_whose_shards_predate_the_baseline(tmp_path, monkeypatch):
    """A manifest already in git with unavailable shards is retained conflict
    evidence; it must not block the state commit, and it never becomes whole."""
    from edgefactory import util
    _multipart_receipt_limits(monkeypatch)
    repo = tmp_path / 'repo'
    repo.mkdir()
    _seed_repo(repo)
    remote = tmp_path / 'origin.git'
    _git(tmp_path, 'init', '--bare', '-q', '--initial-branch=main', str(remote))
    _git(repo, 'remote', 'add', 'origin', str(remote))
    _git(repo, 'push', '-qu', 'origin', 'main')
    path = ticket_receipt_path(repo / 'localdata', 'auto_tickets_2026-10-27_decision.json')
    util.write_ticket_receipt(path, _large_decision_blob())
    manifest = path.read_bytes()
    shards = sorted(path.parent.glob(path.name + '.part-*'))
    assert shards
    _git(repo, 'add', path.relative_to(repo).as_posix())  # manifest tracked; shards stay out
    _git(repo, 'commit', '-qm', 'tracked manifest without shards')
    _git(repo, 'push', '-q', 'origin', 'main')
    for shard in shards:
        shard.unlink()
    (repo / 'localdata/auto_tickets_state.json').write_text(
        json.dumps({'bank': 123, 'history': [], 'open_slips': [], 'frozen_by_date': {}}))
    result = _persistence_module().persist_localdata(repo, run_id='historical-conflict')
    assert result['status'] == 'pushed', result
    assert path.read_bytes() == manifest
    assert not [f for f in _git(repo, 'ls-tree', '-r', '--name-only', 'HEAD').stdout.splitlines()
                if '.part-' in f]
    with pytest.raises(ValueError, match='invalid multipart ticket receipt'):
        ticket_receipt_bytes(path)  # conflicted evidence, never silently whole


@pytest.mark.parametrize('lane', ['main'])
@pytest.mark.parametrize('case', [
    'stale_none', 'cached_extension', 'known_conflict', 'bank', 'stake',
    'different_pick', 'different_lock', 'unapproved_cached_result', 'unsettled',
])
def test_committed_leg_backfills_do_not_relax_financial_restore(tmp_path, lane, case):
    from copy import deepcopy

    repo = tmp_path / 'repo'
    repo.mkdir()
    _seed_repo(repo)
    persistence = _persistence_module()
    relative = persistence.MAIN_STATE
    path = repo / relative
    state = {
        'base_pct': 100., 'bank': 90., 'cycle_base': 100., 'events': [],
        'open_slips': [], 'frozen_by_date': {},
        'history': [{
            'date': '2026-11-08', 'staked_pct': 10., 'returned_pct': 0.,
            'accas': [{
                'won': False, 'stake_pct': 10., 'returned_pct': 0., 'odds': 2.,
                'legs': [
                    {'match': 'Alpha vs Bravo', 'pick': 'HOME', 'odds': 1.5, 'result': 'win'},
                    {'match': 'Charlie vs Delta', 'pick': 'AWAY', 'odds': 1.333, 'result': 'loss'},
                ],
            }],
        }],
    }
    cache = deepcopy(state)
    leg = cache['history'][0]['accas'][0]['legs'][0]
    leg['result'] = None
    if case == 'cached_extension':
        day = deepcopy(state['history'][0])
        day.update(date='2026-11-09')
        cache['history'].append(day)
        cache['bank'] -= 10
    if case == 'known_conflict':
        leg['result'] = 'loss'
    if case == 'bank':
        cache['bank'] += 1
    if case == 'stake':
        cache['history'][0]['accas'][0]['stake_pct'] += 1
    if case == 'different_pick':
        leg['pick'] = 'AWAY'
    if case == 'different_lock':
        cache['frozen_by_date']['2026-11-08'] = {'final': True}
    if case == 'unapproved_cached_result':
        state['history'][0]['accas'][0]['legs'][0]['result'] = None
        leg['result'] = 'win'
    if case == 'unsettled':
        state['history'][0]['accas'][0]['won'] = None
        cache['history'][0]['accas'][0]['won'] = None
    path.write_text(json.dumps(state))
    _git(repo, 'add', '-f', relative)
    _git(repo, 'commit', '-qm', 'committed audit fill, unchanged booked accounting')
    path.write_text(json.dumps(cache))
    if case in ('stale_none', 'cached_extension'):
        retained = json.loads(persistence._retain_financial_state(repo, relative))
        expected = deepcopy(cache)
        expected['history'][0]['accas'][0]['legs'][0]['result'] = 'win'
        assert retained == expected
        assert retained['bank'] == cache['bank']
        assert state['history'][0]['accas'][0]['legs'][0]['result'] == 'win'
    else:
        with pytest.raises(persistence.EvidenceMergeError):
            persistence._retain_financial_state(repo, relative)
    # Projection is read-only; even rejected evidence survives for investigation.
    assert json.loads(path.read_text()) == cache


def test_cache_only_parts_are_verified_against_committed_manifest_without_conflict_copies(tmp_path, monkeypatch, capsys):
    from edgefactory import util
    _multipart_receipt_limits(monkeypatch)
    _seed_repo(tmp_path)
    module = _persistence_module()
    path = util.ticket_receipt_path(tmp_path / 'localdata', 'auto_tickets_2026-10-27_decision.json')
    original = _large_decision_blob()
    util.write_ticket_receipt(path, original)
    _git(tmp_path, 'add', str(path.relative_to(tmp_path)))
    _git(tmp_path, 'commit', '-qm', 'manifest in Git, shards deliberately only in cache')
    before = {p: p.read_bytes() for p in path.parent.iterdir()}
    decode, calls = module.ticket_receipt_bytes, []
    def counting(*args, **kwargs):
        calls.append(args[0])
        return decode(*args, **kwargs)
    monkeypatch.setattr(module, 'ticket_receipt_bytes', counting)
    for _ in range(2):
        retained = module._retain_ticket_decisions(tmp_path, {})
        assert retained[path.relative_to(tmp_path).as_posix()] == path.read_bytes()
        assert not any('.part-' in key for key in retained)  # not duplicated in RAM
    assert len(calls) == 2  # one decompression, not two, on each restore
    assert 'conflict' not in capsys.readouterr().out.lower()
    assert {p: p.read_bytes() for p in path.parent.iterdir()} == before
    assert util.ticket_receipt_bytes(path) == original


@pytest.mark.parametrize('damage', ['missing', 'corrupt', 'payload_hash', 'context'])
def test_cache_only_parts_never_relax_missing_corrupt_or_signed_payload_checks(tmp_path, monkeypatch, capsys, damage):
    from edgefactory import util
    _multipart_receipt_limits(monkeypatch)
    _seed_repo(tmp_path)
    path = util.ticket_receipt_path(tmp_path / 'localdata', 'auto_tickets_2026-10-27_decision.json')
    original = _large_decision_blob()
    if damage in {'payload_hash', 'context'}:
        payload = json.loads(original)
        if damage == 'payload_hash':
            payload['sha256'] = '0' * 64
        else:
            payload.pop('sha256')
            payload['context']['lane'] = 'enh'
            import hashlib
            payload['sha256'] = hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
        original = json.dumps(payload).encode()
    util.write_ticket_receipt(path, original)
    _git(tmp_path, 'add', str(path.relative_to(tmp_path)))
    _git(tmp_path, 'commit', '-qm', 'manifest without Git shards')
    if damage in {'missing', 'corrupt'}:
        part = next(path.parent.glob(path.name + '.part-*'))
        if damage == 'missing':
            part.unlink()
        else:
            part.write_bytes(b'damaged shard evidence')
    _persistence_module()._retain_ticket_decisions(tmp_path, {})
    assert 'conflict' in capsys.readouterr().out.lower()
    assert util.ticket_receipt_files(tmp_path / 'localdata', 'auto_tickets', conflicts=True)
