"""Git-sized storage preserves exact decision evidence, not a smaller replay."""
import gzip
import hashlib
import json
import os
import random

import pytest

from edgefactory import util


@pytest.fixture
def small_limit(monkeypatch):
    monkeypatch.setattr(util, 'TICKET_RECEIPT_MAX_FILE_BYTES', 4096)
    monkeypatch.setattr(util, '_TICKET_RECEIPT_PART_BYTES', 1024)


def payload(seed=1):
    return json.dumps({'status': 'frozen', 'noise': random.Random(seed).randbytes(9000).hex()},
                      sort_keys=True, separators=(',', ':')).encode()


def manifest(path):
    return json.loads(path.read_bytes()[len(util._TICKET_RECEIPT_PARTS_MAGIC):])


def parts(path):
    return sorted(path.parent.glob(path.name + '.part-*'))


def test_legacy_json_and_small_gzip_remain_byte_compatible(tmp_path):
    raw = b'{ "status": "frozen", "sha256": "untouched whitespace" }\n'
    for name in ('legacy.json', 'canonical.json.gz'):
        path = tmp_path / name
        util.write_ticket_receipt(path, raw)
        assert util.ticket_receipt_bytes(path) == raw
        assert path.read_bytes() == util.encode_ticket_receipt(path, raw)
        assert not parts(path)


def test_multipart_roundtrip_preserves_raw_json_compressed_bytes_and_discovery(tmp_path, small_limit):
    path = util.ticket_receipt_path(tmp_path, 'auto_tickets_2026-11-01_decision.json')
    raw = payload()
    expected = util.encode_ticket_receipt(path, raw)
    util.write_ticket_receipt(path, raw)
    assert util.ticket_receipt_bytes(path) == raw
    assert util.read_ticket_receipt(path) == json.loads(raw)
    assert util._ticket_receipt_stored_bytes(path, path.read_bytes()) == expected
    assert manifest(path)['sha256'] == hashlib.sha256(expected).hexdigest()
    assert parts(path) and max(p.stat().st_size for p in [path, *parts(path)]) <= 4096
    assert util.ticket_receipt_files(tmp_path, 'auto_tickets') == [path]
    assert util.ticket_receipt_files(tmp_path, 'auto_tickets', conflicts=True) == []


@pytest.mark.parametrize('delta', [0, -1])
def test_exact_size_boundary(tmp_path, monkeypatch, delta):
    path = tmp_path / 'receipt.json.gz'
    raw = payload()
    encoded = util.encode_ticket_receipt(path, raw)
    monkeypatch.setattr(util, 'TICKET_RECEIPT_MAX_FILE_BYTES', len(encoded) + delta)
    util.write_ticket_receipt(path, raw)
    assert util.ticket_receipt_bytes(path) == raw
    assert bool(parts(path)) is (delta == -1)
    assert all(p.stat().st_size <= len(encoded) + delta for p in [path, *parts(path)])


@pytest.mark.parametrize('damage', ['missing', 'truncated', 'changed'])
def test_missing_or_corrupt_part_fails_closed(tmp_path, small_limit, damage):
    path = tmp_path / 'receipt.json.gz'
    util.write_ticket_receipt(path, payload())
    chunk = parts(path)[0]
    if damage == 'missing':
        chunk.unlink()
    elif damage == 'truncated':
        chunk.write_bytes(chunk.read_bytes()[:-1])
    else:
        raw = chunk.read_bytes()
        chunk.write_bytes(bytes([raw[0] ^ 1]) + raw[1:])
    with pytest.raises(ValueError, match='multipart ticket receipt'):
        util.read_ticket_receipt(path)


@pytest.mark.parametrize('damage', ['schema', 'schema_bool', 'encoding', 'path', 'size', 'bool_size',
                                    'total', 'digest', 'order', 'empty', 'truncated', 'oversized'])
def test_malformed_manifest_cannot_escape_directory_or_silently_drop_evidence(
        tmp_path, small_limit, damage):
    path = tmp_path / 'receipt.json.gz'
    util.write_ticket_receipt(path, payload())
    data = manifest(path)
    if damage == 'schema':
        data['schema'] = 2
    elif damage == 'schema_bool':
        data['schema'] = True
    elif damage == 'encoding':
        data['encoding'] = 'pickle'
    elif damage == 'path':
        data['parts'][0]['sha256'] = '../../other-file'
    elif damage == 'size':
        data['parts'][0]['size'] = -1
    elif damage == 'bool_size':
        data['parts'][0]['size'] = True
    elif damage == 'total':
        data['size'] += 1
    elif damage == 'digest':
        data['sha256'] = '0' * 64
    elif damage == 'order':
        data['parts'].reverse()
    elif damage == 'empty':
        data['parts'] = []
    encoded = json.dumps(data).encode() if damage != 'truncated' else b'{'
    if damage == 'oversized':
        encoded = b' ' * (1024 * 1024 + 1)
    path.write_bytes(util._TICKET_RECEIPT_PARTS_MAGIC + encoded)
    with pytest.raises(ValueError, match='multipart ticket receipt'):
        util.ticket_receipt_bytes(path)


@pytest.mark.parametrize('old_multipart', [False, True])
def test_interrupted_publication_preserves_old_complete_receipt(
        tmp_path, small_limit, monkeypatch, old_multipart):
    path = tmp_path / 'receipt.json.gz'
    old = payload(1) if old_multipart else b'{"status":"draft"}'
    util.write_ticket_receipt(path, old)
    old_files = {p: p.read_bytes() for p in [path, *parts(path)]}
    replace = os.replace
    def interrupted(source, destination):
        if destination == path:
            raise OSError('simulated interruption before envelope publication')
        return replace(source, destination)
    monkeypatch.setattr(os, 'replace', interrupted)
    with pytest.raises(OSError, match='simulated interruption'):
        util.write_ticket_receipt(path, payload(2))
    assert util.ticket_receipt_bytes(path) == old
    assert all(p.read_bytes() == blob for p, blob in old_files.items())
    assert not list(tmp_path.glob('*.tmp'))
    monkeypatch.setattr(os, 'replace', replace)
    util.write_ticket_receipt(path, payload(2))
    assert util.ticket_receipt_bytes(path) == payload(2)
    util.write_ticket_receipt(path, b'{"status":"draft"}')
    assert all(p.exists() for p in old_files)  # never delete old evidence parts


def test_compaction_converts_oversized_cached_gzip_without_recompressing(tmp_path, small_limit):
    # A live family: the retired ENH lane is removed before this loop runs, so
    # using it here would test retirement instead of gzip conversion.
    path = util.ticket_receipt_path(tmp_path, 'autobets_tickets_2026-11-01_decision.json')
    path.parent.mkdir(parents=True)
    # Noncanonical gzip timestamp/compression: even those original bytes survive.
    raw = payload()
    stored = gzip.compress(raw, compresslevel=1, mtime=1234)
    path.write_bytes(stored)
    assert util.compact_ticket_receipts(tmp_path) == 1
    assert util._ticket_receipt_stored_bytes(path, path.read_bytes()) == stored
    assert util.ticket_receipt_bytes(path) == raw
    snapshot = {p: p.read_bytes() for p in [path, *parts(path)]}
    assert util.compact_ticket_receipts(tmp_path) == 0
    assert all(p.read_bytes() == blob for p, blob in snapshot.items())
    parts(path)[0].unlink()
    # Shards are cache-only by contract, so a lost shard set can never be
    # rebuilt. A manifest dated before today is historical conflict evidence:
    # the loss is recorded beside it and the run continues (2026-11-30 16:54Z
    # died here on a cache-only ENH manifest, before settlement).
    assert util.compact_ticket_receipts(tmp_path) == 0
    sidecar = path.with_name(path.name + '.unsharded.json')
    record = json.loads(sidecar.read_text())
    assert record['receipt'] == path.name
    assert record['missing_parts'] and len(record['missing_parts']) == 1
    assert path.read_bytes() == snapshot[path]  # manifest bytes untouched


def test_fresh_uncommitted_manifest_with_lost_shards_still_fails_closed(tmp_path, small_limit):
    """A write from THIS run must never be entrenched by the commit behind it."""
    from datetime import date
    today = date.today().isoformat()
    path = util.ticket_receipt_path(tmp_path, f'autobets_enh_tickets_{today}_decision.json')
    path.parent.mkdir(parents=True)
    path.write_bytes(payload())
    stored = gzip.compress(payload(), compresslevel=1, mtime=1234)
    path.write_bytes(stored)
    util.compact_ticket_receipts(tmp_path)
    parts(path)[0].unlink()
    with pytest.raises(ValueError, match='multipart ticket receipt'):
        util.compact_ticket_receipts(tmp_path)


def test_tree_reader_resolves_parts_from_the_same_snapshot(tmp_path, small_limit):
    path = tmp_path / 'receipt.json.gz'
    raw = payload()
    bundle = util.encode_ticket_receipt_files(path, raw)
    assert util.ticket_receipt_bytes(path, raw=bundle[path],
                                    read_part=lambda name: bundle[path.with_name(name)]) == raw
    assert not path.exists()  # no worktree dependencies, as during HEAD restore


def test_superseded_receipt_copies_are_bounded_and_ledgered(tmp_path):
    """Derived conflict/draft copies are evidence, but run-count growth is not."""
    localdata = tmp_path / "localdata"
    directory = localdata / "phase5_reconciliation" / "ticket_decisions"
    directory.mkdir(parents=True)
    canonical = directory / "auto_tickets_2026-10-27_decision.json.gz"
    canonical.write_bytes(b"canonical receipt")
    for index in range(12):
        copy = directory / f"auto_tickets_2026-10-27_decision_cache_conflict_{index:064x}.json.gz"
        copy.write_bytes(b"conflict-%02d" % index)
        (directory / f"{copy.name}.part-{index:064x}").write_bytes(b"shard")

    result = util.prune_superseded_receipts(localdata, keep=4)

    assert result["pruned"] == 16  # eight copies and their eight shards
    survivors = sorted(directory.glob("*_cache_conflict_*"))
    heads = [path for path in survivors if ".part-" not in path.name]
    assert len(heads) == 4  # the four newest copies, each with its own shard
    assert len(survivors) == 8
    assert all(any(survivor.name.startswith(head.name + ".part-") for survivor in survivors)
               for head in heads)  # no kept copy lost its shards
    assert canonical.read_bytes() == b"canonical receipt"
    ledger = (localdata / "phase5_reconciliation" / "superseded_receipts_pruned.jsonl")
    rows = [json.loads(line) for line in ledger.read_text().splitlines()]
    assert len(rows) == 16
    assert {row["kept"] for row in rows} == {4}
    assert all(len(row["sha256"]) == 64 for row in rows)


def _manifest_for(path, shards):
    return {"schema": 1, "encoding": "gzip", "size": sum(len(s) for s in shards),
            "sha256": hashlib.sha256(b"".join(shards)).hexdigest(),
            "parts": [{"sha256": hashlib.sha256(s).hexdigest(), "size": len(s)} for s in shards]}


def test_orphan_shards_are_named_not_deleted(tmp_path):
    """Unaddressable bytes are evidence too: index them, never remove them."""
    localdata = tmp_path / "localdata"
    directory = localdata / "phase5_reconciliation" / "ticket_decisions"
    directory.mkdir(parents=True)
    # A well-formed two-part receipt: its shards are addressed, not orphans.
    kept = [b"first-part" * 100, b"second-part" * 100]
    for part in kept:
        (directory / f"auto_tickets_2026-11-02_decision.json.gz.part-{hashlib.sha256(part).hexdigest()}").write_bytes(part)
    (directory / "auto_tickets_2026-11-02_decision.json.gz").write_bytes(
        util._TICKET_RECEIPT_PARTS_MAGIC + json.dumps(_manifest_for(None, kept)).encode())
    # Two shards whose manifest is gone: keep them, list them.
    orphaned = [b"orphan-a" * 50, b"orphan-b" * 50]
    orphans = []
    for part in orphaned:
        shard = directory / f"auto_tickets_2026-11-03_decision.json.gz.part-{hashlib.sha256(part).hexdigest()}"
        shard.write_bytes(part)
        orphans.append(shard)
    before = {path.name: path.read_bytes() for path in directory.iterdir()}

    summary = util.index_orphan_shards(localdata)

    assert summary["shards"] == 4 and summary["referenced"] == 2
    assert summary["orphans"] == 2 and summary["adopted"] == 0
    assert summary["orphan_bytes"] == sum(len(part) for part in orphaned)
    for shard in orphans:  # untouched on disk
        assert shard.read_bytes() == before[shard.name]
    index = json.loads((directory / util.TICKET_RECEIPT_ORPHAN_INDEX).read_text())
    assert {row["sha256"] for row in index["retained"]} == {
        hashlib.sha256(part).hexdigest() for part in orphaned}
    assert all(row["owner"].startswith("auto_tickets_2026-11-03") for row in index["retained"])
    # Deterministic: a second pass over an unchanged population writes nothing new.
    first = (directory / util.TICKET_RECEIPT_ORPHAN_INDEX).read_bytes()
    util.index_orphan_shards(localdata)
    assert (directory / util.TICKET_RECEIPT_ORPHAN_INDEX).read_bytes() == first


def test_single_part_orphan_is_adopted_and_becomes_readable(tmp_path):
    """One provable part is enough to restore the receipt instead of just naming it."""
    localdata = tmp_path / "localdata"
    directory = localdata / "phase5_reconciliation" / "ticket_decisions"
    directory.mkdir(parents=True)
    payload = json.dumps({"tickets": [{"home": "A", "away": "B"}]}).encode()
    stored = gzip.compress(payload, mtime=0)
    shard = directory / f"auto_tickets_2026-11-04_decision.json.gz.part-{hashlib.sha256(stored).hexdigest()}"
    shard.write_bytes(stored)

    summary = util.index_orphan_shards(localdata)

    assert summary["adopted"] == 1 and summary["orphans"] == 1
    manifest = directory / "auto_tickets_2026-11-04_decision.json.gz"
    assert manifest.exists()
    assert util.read_ticket_receipt(manifest) == json.loads(payload)  # readable again
    assert shard.read_bytes() == stored  # the shard itself is still there
    index = json.loads((directory / util.TICKET_RECEIPT_ORPHAN_INDEX).read_text())
    assert index["adopted"] == 1 and index["retained"] == []


def test_corrupt_single_part_orphan_is_kept_and_reported_not_adopted(tmp_path):
    localdata = tmp_path / "localdata"
    directory = localdata / "phase5_reconciliation" / "ticket_decisions"
    directory.mkdir(parents=True)
    garbage = b"not a gzip stream at all"
    shard = directory / f"auto_tickets_2026-11-05_decision.json.gz.part-{hashlib.sha256(garbage).hexdigest()}"
    shard.write_bytes(garbage)

    summary = util.index_orphan_shards(localdata)

    assert summary["adopted"] == 0 and summary["orphans"] == 1
    assert not (directory / "auto_tickets_2026-11-05_decision.json.gz").exists()
    assert shard.read_bytes() == garbage


def test_retired_lane_is_removed_ledgered_and_scoped(tmp_path):
    """Retire one dead family; never touch the live lane, today, or a conflict copy of it."""
    localdata = tmp_path / "localdata"
    directory = localdata / "phase5_reconciliation" / "ticket_decisions"
    directory.mkdir(parents=True)
    shards = [b"part-one" * 64, b"part-two" * 64]
    for part in shards:
        (directory / f"autobets_enh_tickets_2026-11-07_decision.json.gz.part-{hashlib.sha256(part).hexdigest()}").write_bytes(part)
    manifest = directory / "autobets_enh_tickets_2026-11-07_decision.json.gz"
    manifest.write_bytes(util._TICKET_RECEIPT_PARTS_MAGIC
                         + json.dumps(_manifest_for(None, shards)).encode())
    conflict = directory / f"autobets_enh_tickets_2026-11-07_decision_cache_conflict_{'a' * 64}.json.gz"
    conflict.write_bytes(b"conflict manifest")
    sidecar = directory / "autobets_enh_tickets_2026-11-07_decision.json.gz.unsharded.json"
    sidecar.write_bytes(b'{"missing": []}')
    live = directory / "auto_tickets_2026-11-07_decision.json.gz"
    live.write_bytes(b"live lane receipt")
    today = directory / "autobets_enh_tickets_2026-11-30_decision.json.gz"
    today.write_bytes(b"written by the current run")

    summary = util.retire_receipt_families(localdata, today=__import__("datetime").date(2026, 11, 30))

    assert summary["retired"] == 5  # manifest, two shards, conflict copy, sidecar
    assert not manifest.exists() and not conflict.exists() and not sidecar.exists()
    assert all(not p.exists() for p in directory.glob("autobets_enh_tickets_2026-11-07*"))
    assert live.exists() and today.exists()  # out of scope, untouched
    rows = [json.loads(line) for line in
            (localdata / "phase5_reconciliation" / util.RETIRED_RECEIPT_LEDGER).read_text().splitlines()]
    assert len(rows) == 5
    manifest_row = next(row for row in rows if row["role"] == "manifest")
    assert manifest_row["parts"] == 2
    assert manifest_row["part_bytes"] == sum(len(part) for part in shards)
    assert all(row["family"] == "autobets_enh_tickets_" for row in rows)
    assert all(len(row["sha256"]) == 64 for row in rows)

    # Idempotent: nothing left to retire, ledger unchanged. The same clock as
    # the first call, or yesterday's "today" receipt is simply yesterday's.
    before = (localdata / "phase5_reconciliation" / util.RETIRED_RECEIPT_LEDGER).read_bytes()
    again = util.retire_receipt_families(localdata, today=__import__("datetime").date(2026, 11, 30))
    assert again["retired"] == 0
    assert (localdata / "phase5_reconciliation" / util.RETIRED_RECEIPT_LEDGER).read_bytes() == before


def test_retired_paper_receipt_family_is_removed_from_its_own_directory(tmp_path):
    """A family with no reader and its own home still goes through the same ledger."""
    localdata = tmp_path / "localdata"
    directory = localdata / "phase5_reconciliation" / "ml_paper_receipts"
    directory.mkdir(parents=True)
    receipts = [directory / f"autobets_ML_2026-11-2{i}_2026112{i}T110000000000Z.json" for i in range(1, 4)]
    for index, path in enumerate(receipts):
        path.write_bytes(b'{"schema":"ml_paper_receipt_v1","index":%d}' % index)
    audit = directory / "autobets_ML_2026-11-22_audit.txt"
    audit.write_text("audit\n")
    keeper = directory / "unrelated.json"
    keeper.write_bytes(b"{}")

    summary = util.retire_receipt_families(localdata, today=__import__("datetime").date(2026, 11, 30))

    assert summary["retired"] == 4
    assert not any(path.exists() for path in receipts) and not audit.exists()
    assert keeper.exists()
    rows = [json.loads(line) for line in
            (localdata / "phase5_reconciliation" / util.RETIRED_RECEIPT_LEDGER).read_text().splitlines()]
    assert len(rows) == 4
    assert all(row["family"] == "autobets_ML_" and row["role"] == "payload" for row in rows)
    assert all(row["path"].startswith("phase5_reconciliation/ml_paper_receipts/") for row in rows)


def test_dated_archive_backlog_is_retired_and_recent_days_survive(tmp_path):
    """Cold backlog goes, current era stays, unknown layouts are never reinterpreted."""
    localdata = tmp_path / "localdata"
    archive = localdata / "archive"
    old = archive / "picks" / "2026" / "07" / "picks_2026-07-14.json"
    old.parent.mkdir(parents=True)
    old.write_bytes(b'{"rows":1}')
    recent = archive / "picks" / "2026" / "11" / "picks_2026-11-02.json"
    recent.parent.mkdir(parents=True)
    recent.write_bytes(b'{"rows":2}')
    cards = archive / "auto_tickets" / "2026" / "08" / "auto_tickets_2026-08-27.txt"
    cards.parent.mkdir(parents=True)
    cards.write_text("ACCA\n")
    stranger = archive / "picks" / "2026" / "06" / "notes.json"
    stranger.parent.mkdir(parents=True)
    stranger.write_bytes(b"{}")

    (localdata / util.ARCHIVE_RETIRE_MARKER).write_text('{"before": "2026-11-01"}')
    summary = util.retire_dated_archive(localdata)

    assert summary["retired"] == 2
    assert not (localdata / util.ARCHIVE_RETIRE_MARKER).exists()  # one-shot: spent
    assert not old.exists() and not cards.exists()
    assert recent.exists() and stranger.exists()  # too new / not a dated family
    assert not (archive / "picks" / "2026" / "07").exists()  # emptied day pruned
    rows = [json.loads(line) for line in
            (localdata / util.RETIRED_ARCHIVE_LEDGER).read_text().splitlines()]
    assert len(rows) == 2
    assert {row["family"] for row in rows} == {"picks", "auto_tickets"}
    assert all(row["day"] < "2026-11-01" for row in rows)
    assert all(len(row["sha256"]) == 64 for row in rows)
    before = (localdata / util.RETIRED_ARCHIVE_LEDGER).read_bytes()
    assert util.retire_dated_archive(localdata)["retired"] == 0  # no marker, no rule
    assert (localdata / util.RETIRED_ARCHIVE_LEDGER).read_bytes() == before


def test_dated_archive_never_retires_evidence_a_claim_rests_on(tmp_path):
    """A ledger row that names a file protects it; the purge is not entitled to it."""
    localdata = tmp_path / "localdata"
    archive = localdata / "archive" / "picks" / "2026" / "10"
    archive.mkdir(parents=True)
    cited = archive / "picks_2026-10-04.json"
    cited.write_bytes(b'{"rows":1}')
    uncited = archive / "picks_2026-10-03.json"
    uncited.write_bytes(b'{"rows":2}')
    ledger = tmp_path / "docs" / "operator" / "DATED-CLAIMS.md"
    ledger.parent.mkdir(parents=True)
    ledger.write_text(
        "| file | claim | backing |\n"
        "|---|---|---|\n"
        "| `tests/test_example.py` | renderings verbatim from the 2026-10-03 "
        "picks file (cited bytes purged 2026-11-14; was "
        "`localdata/archive/picks/2026/10/picks_2026-10-04.json`) "
        "| `docs/operator/DATED-CLAIMS.md` |\n")

    (localdata / util.ARCHIVE_RETIRE_MARKER).write_text('{"before": "2026-11-02"}')
    summary = util.retire_dated_archive(localdata)

    assert summary["retired"] == 1
    assert cited.exists()          # the ledger names this file, so it is not a candidate
    assert not uncited.exists()
    rows = [json.loads(line) for line in
            (localdata / util.RETIRED_ARCHIVE_LEDGER).read_text().splitlines()]
    assert [row["path"] for row in rows] == ["archive/picks/2026/10/picks_2026-10-03.json"]
