"""Append-only audit log: storage-level immutability plus a hash chain."""

from __future__ import annotations

import sqlite3

import pytest

from app.db.audit import AuditLog, GENESIS, canonical, row_hash
from app.db.connection import connect


def test_records_are_written_in_order_with_a_linked_hash_chain(db_path) -> None:
    log = AuditLog(db_path)
    first = log.record(actor="founder", action="test.one", detail="first")
    second = log.record(actor="founder", action="test.two", outcome="refused", detail="second")

    assert (first, second) == (1, 2)

    entries = list(reversed(log.recent(limit=10)))
    assert [e["action"] for e in entries] == ["test.one", "test.two"]
    assert entries[0]["prev_hash"] == GENESIS
    assert entries[1]["prev_hash"] == entries[0]["row_hash"]
    assert log.verify()["valid"] is True
    assert log.verify()["checked"] == 2


def test_update_is_refused_by_a_database_trigger(db_path) -> None:
    log = AuditLog(db_path)
    log.record(actor="founder", action="test.one", detail="original")

    with pytest.raises(sqlite3.IntegrityError) as exc:
        with connect(db_path) as conn:
            conn.execute("UPDATE audit_log SET detail = 'rewritten' WHERE id = 1")

    assert "append-only" in str(exc.value)
    assert log.recent(limit=1)[0]["detail"] == "original"


def test_delete_is_refused_by_a_database_trigger(db_path) -> None:
    log = AuditLog(db_path)
    log.record(actor="founder", action="test.one")

    with pytest.raises(sqlite3.IntegrityError) as exc:
        with connect(db_path) as conn:
            conn.execute("DELETE FROM audit_log")

    assert "append-only" in str(exc.value)
    assert log.count() == 1


def test_chain_verification_detects_a_row_removed_with_triggers_dropped(db_path) -> None:
    """Simulates an operator who drops the guards and deletes a row."""
    log = AuditLog(db_path)
    for index in range(3):
        log.record(actor="founder", action="test.row", detail=str(index))

    with connect(db_path) as conn:
        conn.execute("DROP TRIGGER audit_log_no_delete")
        conn.execute("DELETE FROM audit_log WHERE id = 2")

    result = log.verify()
    assert result["valid"] is False
    assert result["broken_at"] == 3
    assert "prev_hash" in result["reason"]


def test_chain_verification_detects_a_naive_rewrite(db_path) -> None:
    """Editing a row without recomputing its hash is always caught."""
    log = AuditLog(db_path)
    log.record(actor="founder", action="test.row", detail="honest")

    with connect(db_path) as conn:
        conn.execute("DROP TRIGGER audit_log_no_update")
        conn.execute("UPDATE audit_log SET detail = 'rewritten' WHERE id = 1")

    result = log.verify()
    assert result["valid"] is False
    assert result["broken_at"] == 1
    assert "row_hash" in result["reason"]


def test_a_full_rewrite_with_recomputed_hashes_is_not_detected(db_path) -> None:
    """Documents the limit of the guarantee instead of overclaiming it.

    Someone who can drop the triggers, edit the rows *and* recompute every hash
    from a chosen point leaves a self-consistent chain. Detecting that needs an
    external anchor (a published head hash or an off-box copy), which Phase 1
    does not have. `verify()` catches deletion and naive edits, not a
    determined insider with full write access to the file.
    """
    log = AuditLog(db_path)
    log.record(actor="founder", action="test.row", detail="honest")

    with connect(db_path) as conn:
        conn.execute("DROP TRIGGER audit_log_no_update")
        row = conn.execute("SELECT * FROM audit_log WHERE id = 1").fetchone()
        forged_body = canonical(
            at=row["at"],
            actor=row["actor"],
            action=row["action"],
            target="someone-else",
            outcome=row["outcome"],
            detail="rewritten",
            metadata=row["metadata"],
            prev_hash=row["prev_hash"],
        )
        conn.execute(
            "UPDATE audit_log SET detail = 'rewritten', target = 'someone-else',"
            " row_hash = ? WHERE id = 1",
            (row_hash(row["prev_hash"], forged_body),),
        )

    assert log.verify()["valid"] is True  # the documented limitation, not a bug
    assert log.recent(limit=1)[0]["target"] == "someone-else"


def test_metadata_round_trips_as_json(db_path) -> None:
    log = AuditLog(db_path)
    log.record(
        actor="founder",
        action="atlas.chat",
        target="conv-1",
        outcome="ok",
        metadata={"model": "deepseek-flash", "cost_bnd": 0.0003, "nested": {"a": [1, 2]}},
    )
    entry = log.recent(limit=1)[0]
    assert entry["metadata"]["model"] == "deepseek-flash"
    assert entry["metadata"]["nested"] == {"a": [1, 2]}


def test_invalid_outcome_is_rejected(db_path) -> None:
    log = AuditLog(db_path)
    with pytest.raises(ValueError):
        log.record(actor="founder", action="test", outcome="maybe")


def test_empty_log_verifies_clean(db_path) -> None:
    log = AuditLog(db_path)
    assert log.verify() == {"valid": True, "broken_at": None, "checked": 0, "head": GENESIS}
