"""C07: hash-chained audit log. Temp DB only (the autouse conftest guard points memory at a throwaway file)."""
import sqlite3
import threading

import pytest

from hub import memory
from hub.autonomy import audit


@pytest.fixture(autouse=True)
def _db(temp_db):
    yield


def _tamper(sql: str, *args) -> None:
    conn = memory._connect()
    try:
        conn.execute(sql, args)
        conn.commit()
    finally:
        conn.close()


def test_empty_chain_verifies():
    res = audit.verify()
    assert res.ok and res.count == 0


def test_chain_of_rows_verifies_and_links():
    a = audit.record("iris", "tool_call", "tool", "file_read", initiator="iris", decision="ALLOW", level="L3",
                     detail={"path": "a.txt"})
    b = audit.record("user", "grant_create", "grant", "g1", decision="ALLOW")
    assert b == a + 1
    rows = audit.recent(10)
    assert [r["seq"] for r in rows] == [b, a]  # newest first
    assert audit.verify().ok and audit.verify().count == 2
    conn = memory._connect()
    try:
        r = conn.execute("SELECT prev_hash, hash FROM audit_log ORDER BY seq").fetchall()
    finally:
        conn.close()
    assert r[0]["prev_hash"] == audit.GENESIS and r[1]["prev_hash"] == r[0]["hash"]


def test_edited_row_is_detected():
    audit.record("iris", "one")
    victim = audit.record("iris", "two", decision="ALLOW")
    audit.record("iris", "three")
    _tamper("UPDATE audit_log SET decision = 'DENY' WHERE seq = ?", victim)
    res = audit.verify()
    assert not res.ok and res.bad_seq == victim and "edited" in res.reason


def test_edited_detail_is_detected():
    seq = audit.record("iris", "x", detail={"n": 1})
    _tamper("UPDATE audit_log SET detail_json = '{\"n\": 2}' WHERE seq = ?", seq)
    assert not audit.verify().ok


def test_deleted_middle_row_is_detected():
    audit.record("iris", "one")
    mid = audit.record("iris", "two")
    audit.record("iris", "three")
    _tamper("DELETE FROM audit_log WHERE seq = ?", mid)
    res = audit.verify()
    assert not res.ok and "missing" in res.reason


def test_deleted_last_row_is_detected():
    audit.record("iris", "one")
    last = audit.record("iris", "two")
    _tamper("DELETE FROM audit_log WHERE seq = ?", last)
    res = audit.verify()
    assert not res.ok and "trailing" in res.reason


def test_malformed_input_is_rejected():
    with pytest.raises(ValueError):
        audit.record("robot", "x")
    with pytest.raises(ValueError):
        audit.record("iris", "")
    with pytest.raises(ValueError):
        audit.record("iris", "x", decision="MAYBE")
    assert audit.verify().count == 0


def test_long_values_are_bounded():
    audit.record("iris", "x", detail={"blob": "A" * 10_000, "deep": {"a": {"b": {"c": {"d": 1}}}}})
    row = audit.recent(1)[0]
    assert len(row["detail"]["blob"]) < 600
    assert audit.verify().ok


def test_intent_result_pair_and_pending():
    i = audit.intent("exec", "tool", "execute_command", initiator="iris", taint="none", grant_id="g9")
    assert [p["seq"] for p in audit.pending_intents()] == [i]
    r = audit.result(i, True, detail={"exit": 0})
    done = audit.recent(1)[0]
    assert done["seq"] == r and done["action"] == "result:exec" and done["detail"]["intent_seq"] == i
    assert done["detail"]["ok"] is True and done["grant_id"] == "g9"
    assert audit.pending_intents() == []
    assert audit.verify().ok


def test_result_needs_an_intent_row():
    plain = audit.record("iris", "tool_call")
    with pytest.raises(ValueError):
        audit.result(plain, True)
    with pytest.raises(ValueError):
        audit.result(9999, True)


def test_concurrent_writers_keep_one_chain():
    errors: list[Exception] = []

    def work(n: int) -> None:
        try:
            for k in range(10):
                audit.record("system", f"w{n}", detail={"k": k})
        except Exception as e:  # noqa: BLE001 - collected and asserted below
            errors.append(e)

    threads = [threading.Thread(target=work, args=(n,)) for n in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors
    res = audit.verify()
    assert res.ok and res.count == 40


def test_since_filter_and_listeners():
    seen = []
    audit.add_listener(lambda seq, row: seen.append((seq, row["action"])))
    s = audit.record("iris", "hello")
    assert seen == [(s, "hello")]
    assert audit.recent(5, since="2999-01-01T00:00:00") == []
    audit.add_listener(lambda *_: (_ for _ in ()).throw(RuntimeError("boom")))  # a bad listener never breaks writes
    audit.record("iris", "again")
    assert audit.verify().ok
    audit._listeners.clear()


def test_uses_the_clock_seam():
    from datetime import datetime, timezone
    from hub import clock

    class Fixed:
        def now(self):
            return datetime(2030, 1, 2, 3, 4, 5, tzinfo=timezone.utc)

    real = clock.get()
    clock.set_for_tests(Fixed())
    try:
        audit.record("iris", "timed")
    finally:
        clock.set_for_tests(real)
    assert audit.recent(1)[0]["ts"].startswith("2030-01-02T03:04:05")
