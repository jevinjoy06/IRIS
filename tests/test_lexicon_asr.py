"""R3-10a: personal lexicon store + conservative ASR post-correction. Temp DB, no model/network."""
import json
import logging
from pathlib import Path
from unittest.mock import MagicMock

import numpy as np
import pytest

from hub import lexicon
from hub.privacy import forget, inventory
from voice.transcribe import Transcriber

FIX = json.loads((Path(__file__).parent / "fixtures" / "lexicon" / "pairs.json").read_text(encoding="utf-8"))


@pytest.fixture
def lex(temp_db):
    for e in FIX["lexicon"]:
        lexicon.add(e["written"], e["variants"])
    return lexicon


def test_precision_on_pair_corpus(lex):
    made = right = 0
    for src, want in FIX["positives"]:  # precision is per replacement: it must be a term the sentence needs
        for sp in lex.correct_with_spans(src)[1]:
            made += 1
            right += sp["replacement"] in want and sp["original"] not in want
    for neg in FIX["negatives"]:  # any replacement in a negative is wrong
        made += len(lex.correct_with_spans(neg)[1])
    assert made >= 30
    assert right / made >= 0.98, f"precision {right}/{made}"


def test_recall_is_reasonable(lex):
    fixed = sum(lex.correct(s) == w for s, w in FIX["positives"])
    assert fixed / len(FIX["positives"]) >= 0.8


def test_negatives_untouched(lex):
    assert [n for n in FIX["negatives"] if lex.correct(n) != n] == []


def test_common_word_never_rewritten(temp_db):
    lexicon.add("Hammond")
    assert lexicon.correct("pick up the hammer") == "pick up the hammer"


def test_correction_span_is_logged(lex, caplog):
    with caplog.at_level(logging.INFO, logger="iris.lexicon"):
        out, spans = lex.correct_with_spans("email Okonkwa today")
    assert out == "email Okonkwo today"
    assert spans == [{"start": 6, "end": 13, "original": "Okonkwa", "replacement": "Okonkwo"}]
    msgs = " ".join(r.getMessage() for r in caplog.records)
    assert "Okonkwa" in msgs and "[6:13]" in msgs
    assert "email" not in msgs  # fragments only, never the whole transcript


def test_mail_and_calendar_sources_refused(temp_db):
    for src in ("mail", "calendar", "attendee", ""):
        with pytest.raises(ValueError):
            lexicon.add("Someone", source=src)
    assert lexicon.entries() == []


def test_seed_local_from_courses(temp_db):
    from hub import memory
    with memory._connect() as c:
        c.execute("CREATE TABLE IF NOT EXISTS courses (id INTEGER PRIMARY KEY, key TEXT, code TEXT, name TEXT)")
        c.execute("INSERT INTO courses (key, code, name) VALUES ('k', 'ECE 2414', 'Thermodynamics')")
    assert lexicon.seed_local() >= 2
    assert {e["source"] for e in lexicon.entries()} == {"course"}


def test_wipe_function_and_privacy_wipe_hook(lex):
    assert "lexicon" in inventory.OWNER_TABLES
    res = forget.wipe(forget.WIPE_PHRASE, backup=False)
    assert res["cleared"]["lexicon"] == len(FIX["lexicon"])
    assert lexicon.entries() == []
    lexicon.add("Temp")
    assert lexicon.wipe() == 1


def test_empty_lexicon_and_failure_leave_text_unchanged(temp_db, monkeypatch):
    assert lexicon.correct("hello Okonkwa") == "hello Okonkwa"
    monkeypatch.setattr(lexicon, "entries", MagicMock(side_effect=RuntimeError("db gone")))
    assert lexicon.correct("hello Okonkwa") == "hello Okonkwa"


def test_transcriber_post_hook_applied_and_failure_falls_back():
    audio = np.zeros(16000, dtype=np.float32)
    t = Transcriber(post_hook=lambda s: s.replace("a", "b"))
    t._transcribe_raw = MagicMock(return_value="banana")
    assert t.transcribe(audio) == "bbnbnb"
    t.post_hook = MagicMock(side_effect=RuntimeError("boom"))
    assert t.transcribe(audio) == "banana"
    t.post_hook = None
    assert t.transcribe(audio) == "banana"
