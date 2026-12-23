"""Census checkpoint and resume-time compaction (the header itself is
pinned in test_census_v2_csv.py)."""

from __future__ import annotations

import csv
import json

import pytest

from census import (
    CensusCheckpoint,
    CensusCheckpointError,
    census_key,
    compact_csv,
    csv_header_v2,
)


HEADER = csv_header_v2("ipfs.feralfile.com")


def _row(chain, contract, token_id, exhibition, resource="image"):
    row = {col: "" for col in HEADER}
    row.update(
        chain=chain,
        contract=contract,
        token_id=token_id,
        exhibition=exhibition,
        resource=resource,
        url="ipfs://QmX",
        hosting="ipfs",
        cid="QmX",
    )
    return [row[col] for col in HEADER]


def _write_csv(path, rows):
    with path.open("w", encoding="utf-8", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(HEADER)
        for r in rows:
            w.writerow(r)


# -- checkpoint --


def test_checkpoint_roundtrip(tmp_path):
    cp_path = tmp_path / "census_checkpoint.json"
    cp = CensusCheckpoint(csv_path=str(tmp_path / "c.csv"), started_at="2026-07-16T00:00:00Z")
    cp.completed.add(census_key("eth", "0xAbC", "1", "ex1"))
    cp.save_atomic(cp_path)
    loaded = CensusCheckpoint.load(cp_path)
    assert loaded.csv_path == cp.csv_path
    assert loaded.completed == {("eth", "0xabc", "1", "ex1")}
    assert loaded.started_at == "2026-07-16T00:00:00Z"


def test_missing_checkpoint_is_hard_error(tmp_path):
    with pytest.raises(CensusCheckpointError):
        CensusCheckpoint.load(tmp_path / "nope.json")


def test_corrupt_checkpoint_is_hard_error(tmp_path):
    p = tmp_path / "census_checkpoint.json"
    p.write_text("{not json", encoding="utf-8")
    with pytest.raises(CensusCheckpointError):
        CensusCheckpoint.load(p)
    p.write_text(json.dumps({"csv_path": "x", "completed": [["a", "b"]]}), encoding="utf-8")
    with pytest.raises(CensusCheckpointError):
        CensusCheckpoint.load(p)


# -- compaction --


def test_compaction_mixed_case_contract_rows_preserved(tmp_path):
    """Critic C1 regression: CSV cells hold the checksummed mixed-case ETH
    address; the checkpoint holds lowercased keys. Compaction must compare
    through census_key on BOTH sides or every completed row is dropped.
    A lowercase-only fixture would pass while the bug ships."""
    p = tmp_path / "c.csv"
    completed_rows = [
        _row("eth", "0xAbCdEf012345", "7", "ex1", "metadata"),
        _row("eth", "0xAbCdEf012345", "7", "ex1", "image"),
    ]
    incomplete_rows = [_row("eth", "0xAbCdEf012345", "8", "ex1", "metadata")]
    _write_csv(p, completed_rows + incomplete_rows)

    completed = {census_key("eth", "0xAbCdEf012345", "7", "ex1")}
    kept = compact_csv(p, completed, HEADER)
    assert kept == 2

    rows = list(csv.reader(p.open()))
    assert rows[0] == HEADER  # header survives compaction unconditionally
    assert len(rows) == 3
    # Mixed-case contract preserved verbatim in the kept rows.
    assert all(r[1] == "0xAbCdEf012345" for r in rows[1:])
    assert {r[2] for r in rows[1:]} == {"7"}  # token 8's rows dropped


def test_kill_between_checkpoints_resume_has_no_duplicates(tmp_path):
    """Simulate a kill AFTER token B's rows flushed but BEFORE the checkpoint
    recorded it: compaction drops B, the resumed scan re-appends B, and the
    final CSV has zero duplicate (chain,contract,token_id,exhibition,resource)
    identities with token A's rows intact."""
    p = tmp_path / "c.csv"
    a_rows = [
        _row("eth", "0xAbC", "1", "ex1", "metadata"),
        _row("eth", "0xAbC", "1", "ex1", "image"),
    ]
    b_rows = [
        _row("eth", "0xAbC", "2", "ex1", "metadata"),
        _row("eth", "0xAbC", "2", "ex1", "image"),
    ]
    _write_csv(p, a_rows + b_rows)  # B flushed...
    completed = {census_key("eth", "0xAbC", "1", "ex1")}  # ...but not checkpointed

    compact_csv(p, completed, HEADER)
    # Resumed scan re-appends B's rows.
    with p.open("a", encoding="utf-8", newline="") as fh:
        w = csv.writer(fh)
        for r in b_rows:
            w.writerow(r)

    rows = list(csv.reader(p.open()))[1:]
    identities = [(r[0], r[1], r[2], r[3], r[4]) for r in rows]
    assert len(identities) == len(set(identities)) == 4
    assert [(r[2]) for r in rows].count("1") == 2  # A preserved


def test_same_token_under_two_exhibitions_is_not_a_duplicate(tmp_path):
    """The census key is 4-part: (chain, contract, token_id, exhibition_id).
    The same on-chain token under two exhibitions completes independently."""
    p = tmp_path / "c.csv"
    ex1 = _row("eth", "0xAbC", "1", "ex1", "metadata")
    ex2 = _row("eth", "0xAbC", "1", "ex2", "metadata")
    _write_csv(p, [ex1, ex2])

    completed = {census_key("eth", "0xAbC", "1", "ex1")}  # only ex1 checkpointed
    kept = compact_csv(p, completed, HEADER)
    assert kept == 1
    rows = list(csv.reader(p.open()))[1:]
    assert len(rows) == 1 and rows[0][3] == "ex1"


def test_truncated_trailing_row_is_dropped(tmp_path):
    p = tmp_path / "c.csv"
    _write_csv(p, [_row("eth", "0xAbC", "1", "ex1", "metadata")])
    with p.open("a", encoding="utf-8") as fh:
        fh.write("eth,0xAbC,2,ex1,image")  # SIGKILL mid-flush: short row

    completed = {
        census_key("eth", "0xAbC", "1", "ex1"),
        census_key("eth", "0xAbC", "2", "ex1"),
    }
    kept = compact_csv(p, completed, HEADER)
    assert kept == 1  # the garbled row is gone even though token 2 is "completed"


def test_header_mismatch_refuses_resume(tmp_path):
    p = tmp_path / "c.csv"
    other_header = csv_header_v2("ipfs.io")  # a different "ours" gateway
    with p.open("w", encoding="utf-8", newline="") as fh:
        csv.writer(fh).writerow(other_header)
    with pytest.raises(CensusCheckpointError):
        compact_csv(p, set(), HEADER)


def test_missing_csv_refuses_resume(tmp_path):
    with pytest.raises(CensusCheckpointError):
        compact_csv(tmp_path / "gone.csv", set(), HEADER)
