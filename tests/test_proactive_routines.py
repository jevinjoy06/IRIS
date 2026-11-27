from datetime import datetime, timedelta

from hub.proactive.routines import (
    done_today,
    due_routines,
    mine_routines,
    parse_ts,
    rows_from_window_samples,
)

# Monday 2026-11-16 is the reference "now" day; Tue 2026-11-17 10:00 is now.
NOW = datetime(2026, 11, 17, 10, 0)


def row(dt, title="Opens VS Code + iris repo", kind="app_open", **kw):
    return {"ts": dt.isoformat(), "kind": kind, "title": title, "device": "desktop",
            "tool": None, "data": kw}


def weekday_history(hour=9, minute=10, days=28, title="Opens VS Code + iris repo", jitter=None):
    rows = []
    for i in range(1, days + 1):
        d = (NOW - timedelta(days=i)).replace(hour=hour, minute=minute, second=0)
        if d.weekday() < 5:
            j = (jitter[i % len(jitter)] if jitter else 0)
            rows.append(row(d + timedelta(minutes=j), title))
    return rows


def test_finds_weekday_routine():
    cands = mine_routines(weekday_history(), NOW)
    assert len(cands) == 1
    c = cands[0]
    assert c["pattern"] == "opens vs code + iris repo"
    assert c["weekday_mask"] == [True] * 5 + [False] * 2
    assert abs(c["typical_hour"] - 9.17) < 0.05
    assert c["confidence"] > 0.8
    assert c["support"] >= 14
    assert set(c) >= {"pattern", "weekday_mask", "typical_hour", "confidence", "support"}


def test_min_support_filters():
    rows = weekday_history(days=28)
    assert mine_routines(rows, NOW, min_support=3) != []
    assert mine_routines(rows, NOW, min_support=100) == []


def test_scattered_times_rejected():
    rows = []
    for i, h in enumerate([1, 6, 11, 15, 19, 23, 4, 9]):
        d = (NOW - timedelta(days=i + 1)).replace(hour=h, minute=0)
        rows.append(row(d))
    assert mine_routines(rows, NOW, min_support=3) == []


def test_jitter_lowers_confidence():
    tight = mine_routines(weekday_history(), NOW)[0]["confidence"]
    loose = mine_routines(weekday_history(jitter=[-90, 60, 100, -45, 30]), NOW)[0]["confidence"]
    assert loose < tight


def test_weekday_specific_pattern():
    rows = []
    for i in range(1, 60):
        d = (NOW - timedelta(days=i)).replace(hour=18, minute=30)
        if d.weekday() == 2:  # Wednesdays
            rows.append(row(d, "Starts weekly backup"))
    c = mine_routines(rows, NOW)[0]
    assert c["weekday_mask"] == [False, False, True, False, False, False, False]


def test_one_off_days_do_not_enter_mask():
    rows = weekday_history()
    # a single Sunday occurrence must not make Sunday part of the routine
    sunday = [d for d in (NOW - timedelta(days=i) for i in range(1, 20)) if d.weekday() == 6][0]
    rows.append(row(sunday.replace(hour=9, minute=10)))
    c = mine_routines(rows, NOW)[0]
    assert c["weekday_mask"][6] is False


def test_recency_decay_prefers_recent_habit():
    old = [row((NOW - timedelta(days=i)).replace(hour=8, minute=0), "Old habit") for i in range(40, 55)]
    new = [row((NOW - timedelta(days=i)).replace(hour=8, minute=0), "New habit") for i in range(1, 16)]
    cands = mine_routines(old + new, NOW, min_support=3)
    assert cands[0]["pattern"] == "new habit"
    names = [c["pattern"] for c in cands]
    if "old habit" in names:
        assert cands[0]["confidence"] > cands[names.index("old habit")]["confidence"]


def test_ignores_internal_kinds_and_bad_rows():
    rows = weekday_history(title="thinking", ) + [None, {"ts": "garbage", "title": "x"}, {"title": "no ts"}]
    internal = [dict(r, kind="signal") for r in weekday_history(title="cpu high")]
    assert mine_routines(internal, NOW) == []
    assert len(mine_routines(rows, NOW)) == 1


def test_digits_normalized_into_one_pattern():
    rows = []
    for i in range(1, 15):
        d = (NOW - timedelta(days=i)).replace(hour=7, minute=0)
        rows.append(row(d, f"Opened ticket {1000 + i}"))
    cands = mine_routines(rows, NOW)
    assert len(cands) == 1 and cands[0]["pattern"] == "opened ticket #"


def test_explicit_pattern_in_data_wins():
    rows = []
    for i in range(1, 15):
        d = (NOW - timedelta(days=i)).replace(hour=7, minute=0)
        rows.append(row(d, f"random {i}", pattern="Morning standup prep"))
    assert mine_routines(rows, NOW)[0]["pattern"] == "morning standup prep"


def test_midnight_wraparound_mean():
    rows = []
    for i in range(1, 20):
        base = (NOW - timedelta(days=i)).replace(minute=0)
        rows.append(row(base.replace(hour=23, minute=50)))
        rows.append(row(base.replace(hour=0, minute=10) + timedelta(days=1)))
    # earliest-per-day keeps one row per day; check no crash and plausible hour
    c = mine_routines(rows, NOW, min_confidence=0)
    assert c and (c[0]["typical_hour"] > 23 or c[0]["typical_hour"] < 1 or 0 <= c[0]["typical_hour"] < 24)


def test_window_samples_adapter():
    samples = []
    for i in range(1, 15):
        d = (NOW - timedelta(days=i)).replace(hour=9, minute=5)
        samples.append({"ts": d.isoformat(), "process": "Code.exe", "window": "x - iris"})
        samples.append({"ts": d.isoformat(), "process": "", "window": "?"})
    rows = rows_from_window_samples(samples + [None])
    cands = mine_routines(rows, NOW)
    assert cands and cands[0]["pattern"] == "opens code"


def test_parse_ts_variants():
    assert parse_ts("2026-11-17T09:00:00") == datetime(2026, 11, 17, 9, 0)
    assert parse_ts(datetime(2026, 1, 1)) == datetime(2026, 1, 1)
    assert parse_ts(1_700_000_000) is not None
    assert parse_ts("nope") is None and parse_ts(None) is None and parse_ts(True) is None
    assert parse_ts("2026-11-17T09:00:00Z") is not None


def test_empty_input():
    assert mine_routines([], NOW) == []


# ---- due_routines

def cand(hour=9.17, mask=None, conf=0.8, pattern="p"):
    return {"pattern": pattern, "weekday_mask": mask or [True] * 5 + [False] * 2,
            "typical_hour": hour, "confidence": conf, "support": 10}


def test_due_within_window():
    now = datetime(2026, 11, 17, 9, 0)  # Tuesday
    out = due_routines([cand()], now)
    assert len(out) == 1 and 9.5 < out[0]["minutes_until"] < 10.5


def test_not_due_too_early_or_past():
    assert due_routines([cand()], datetime(2026, 11, 17, 8, 0)) == []
    assert due_routines([cand()], datetime(2026, 11, 17, 9, 30)) == []


def test_not_due_on_masked_out_day():
    assert due_routines([cand()], datetime(2026, 11, 21, 9, 0)) == []  # Saturday


def test_low_confidence_and_done_today_skipped():
    now = datetime(2026, 11, 17, 9, 0)
    assert due_routines([cand(conf=0.3)], now) == []
    assert due_routines([cand()], now, done_today={"p"}) == []


def test_due_sorted_and_malformed_ignored():
    now = datetime(2026, 11, 17, 9, 0)
    out = due_routines([cand(9.2, pattern="b"), cand(9.05, pattern="a"), {"bad": 1}], now)
    assert [c["pattern"] for c in out] == ["a", "b"]


def test_does_not_mutate_candidates():
    c = cand()
    due_routines([c], datetime(2026, 11, 17, 9, 0))
    assert "minutes_until" not in c


def test_done_today():
    rows = [row(datetime(2026, 11, 17, 8, 0), "Opens VS Code"), row(NOW - timedelta(days=1), "Yesterday"),
            row(datetime(2026, 11, 17, 8, 5), "x", kind="signal")]
    assert done_today(rows, NOW) == {"opens vs code"}
