"""R4-D M3: "forget that" really erases, says archived vs forgotten truthfully, a repeat cannot hit another
fact, and bare delete/remove/drop phrases are not intercepted."""
from datetime import datetime, timedelta, timezone

from hub import memory
from hub.agent import receipts, repair


def F(i, content):
    return {"id": i, "content": content, "source": "user_said", "turn_at": "2026-11-03T10:00:00+00:00",
            "created_at": "2026-11-03T10:00:00+00:00", "device": "kitchen"}


A, B, C = F(1, "Lives in Austin"), F(2, "Has a dog named Rex"), F(3, "Studies physics")


def test_forget_uses_hard_delete_and_says_forgotten():
    deleted, archived = [], []
    out = receipts.answer("forget_that", 2, [A, B, C], archived.append, delete=lambda i: deleted.append(i) or True)
    assert deleted == [2] and archived == [] and out == "Okay, I've forgotten that: Has a dog named Rex."


def test_outdated_says_archived_not_forgotten():
    out = receipts.answer("thats_outdated", None, [A], lambda i: True, delete=lambda i: True)
    assert "archived" in out and "forgotten" not in out


def test_forget_without_delete_path_does_not_claim_forgotten():
    out = receipts.answer("forget_that", None, [A], lambda i: True)
    assert "forgotten" not in out and "archived" in out


def test_bare_delete_remove_drop_are_not_intercepted():
    for t in ("delete that", "delete it", "remove it", "drop this", "drop it", "remove that", "forget it",
              "delete number 2", "remove the second one"):
        assert receipts.match(t) is None, t
    assert receipts.match("forget that") == ("forget_that", None)
    assert receipts.match("forget number two") == ("forget_that", 2)


def test_repeat_forget_number_does_not_hit_another_fact():
    deleted = []
    state = {"facts": [A, B, C]}

    def lookup(_sid):
        return state["facts"]

    def consume(_sid, _ids):
        state["facts"] = []

    kw = dict(facts_lookup=lookup, archive=lambda i: True, consume=consume,
              delete=lambda i: deleted.append(i) or True)
    r1 = repair.fast_path("forget number 2", "s", **kw)
    assert r1 and deleted == [2]
    assert repair.fast_path("forget number 2", "s", **kw) is None  # batch consumed: falls through
    assert deleted == [2]


def test_forget_really_erases_from_db(temp_db):
    fid = memory.write_fact("Lives in Austin", tier="core", source="user_said")
    sid = memory.start_session()
    memory.record_turn_facts(sid, [fid])
    r = repair.fast_path("forget that", sid)
    assert r and "forgotten" in r["text"]
    with memory._connect() as c:
        assert c.execute("SELECT 1 FROM facts WHERE id=?", (fid,)).fetchone() is None
    assert repair.fast_path("forget that", sid) is None


def test_old_expired_rows_are_aged_out(temp_db):
    old = (datetime.now(timezone.utc) - timedelta(days=45)).isoformat()
    recent = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
    a = memory.write_fact("Is in Austin this week", source="user_said", expires_at=old)
    b = memory.write_fact("Is in Boston this week", source="user_said", expires_at=recent)
    memory.purge_expired()
    with memory._connect() as c:
        assert c.execute("SELECT 1 FROM facts WHERE id=?", (a,)).fetchone() is None
        assert c.execute("SELECT tier FROM facts WHERE id=?", (b,)).fetchone()["tier"] == "archive"
    memory.purge_expired()  # second pass: the recent one is still within the window
