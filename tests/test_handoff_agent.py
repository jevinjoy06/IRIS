"""R2-01 H3: device-side handoff receiver. Temp folders and fake openers only; nothing is opened or fetched."""
import asyncio
import base64
import hashlib
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "clients" / "laptop"))
import agent  # noqa: E402
import handoff_recv as H  # noqa: E402


def run(coro):
    return asyncio.run(coro)


class Rec:
    def __init__(self):
        self.urls, self.files, self.apps, self.marked = [], [], [], []

    async def url(self, u):
        self.urls.append(u)
        return {"ok": True}

    def file(self, p):
        self.files.append(p)

    def app(self, n):
        self.apps.append(n)

    def mark(self, p):
        self.marked.append(p)


@pytest.fixture
def rx(tmp_path):
    rec = Rec()
    r = H.Receiver(rec.url, dest=tmp_path / "IRIS handoff", open_file=rec.file, open_app=rec.app, mark_web=rec.mark)
    r.rec, r.dest = rec, tmp_path / "IRIS handoff"
    return r


def send(r, name, data, *, oid="o1", idx=0, size=None, sha=None, chunk=H.CHUNK_BYTES, tamper=None):
    chunks = [data[i:i + chunk] for i in range(0, len(data), chunk)] or [b""]
    out = [run(r.handle({"type": "handoff_file_start", "id": oid, "index": idx, "name": name,
                         "size": len(data) if size is None else size,
                         "sha256": sha or hashlib.sha256(data).hexdigest(), "chunks": len(chunks)}))]
    for seq, c in enumerate(chunks):
        out.append(run(r.handle({"type": "handoff_file_chunk", "id": oid, "index": idx, "seq": seq,
                                 "data": base64.b64encode(tamper(c) if tamper else c).decode()})))
    out.append(run(r.handle({"type": "handoff_file_end", "id": oid, "index": idx})))
    return out[-1], out


def test_file_saved_under_downloads_folder_verified_and_opened(rx):
    data = b"hello" * 100000                       # 500000 bytes -> 6 chunks
    res, _ = send(rx, "notes.pdf", data)
    assert res["ok"] and res["opened"] is True
    p = Path(res["saved"])
    assert p.parent == rx.dest and p.read_bytes() == data and rx.rec.files == [p]
    assert not list(rx.dest.glob("*.part"))


@pytest.mark.parametrize("name,expect", [("..\\..\\evil.txt", "evil.txt"), ("../../x/y.txt", "y.txt"),
                                          ("C:\\Windows\\a.txt", "a.txt"), ("a<b>.txt", "ab.txt")])
def test_path_tricks_in_names_never_leave_the_folder(rx, name, expect):
    res, _ = send(rx, name, b"x")
    assert res["ok"] and Path(res["saved"]).parent == rx.dest and Path(res["saved"]).name == expect


@pytest.mark.parametrize("name", ["", "..", "CON", "nul.txt", "com1.pdf", "LPT9", "   ", "....", "a.txt:evil.exe",
                                  "a.txt::$DATA", "C:x.txt"])
def test_unusable_names_refused(rx, name):
    res, parts = send(rx, name, b"x")
    assert parts[0]["ok"] is False and not rx.dest.exists()


def test_existing_file_is_never_overwritten(rx):
    send(rx, "a.txt", b"one")
    res, _ = send(rx, "a.txt", b"two", oid="o2")
    assert Path(res["saved"]).name == "a (1).txt" and (rx.dest / "a.txt").read_bytes() == b"one"


def test_checksum_mismatch_saves_nothing(rx):
    res, _ = send(rx, "a.txt", b"payload", sha="0" * 64)
    assert res["ok"] is False and "checksum" in res["error"] and not list(rx.dest.glob("*"))


def test_tampered_bytes_saves_nothing(rx):
    res, _ = send(rx, "a.txt", b"payload", tamper=lambda c: c[:-1] + b"X")
    assert res["ok"] is False and not (rx.dest.exists() and list(rx.dest.glob("*")))


def test_oversize_and_bad_counts_refused(rx):
    big = run(rx.handle({"type": "handoff_file_start", "id": "o", "index": 0, "name": "a.bin",
                         "size": H.MAX_FILE_BYTES + 1, "sha256": "a" * 64, "chunks": 300}))
    assert big["ok"] is False and "limit" in big["error"]
    odd = run(rx.handle({"type": "handoff_file_start", "id": "o", "index": 0, "name": "a.bin", "size": 10,
                         "sha256": "a" * 64, "chunks": 9999}))
    assert odd["ok"] is False


def test_more_data_than_announced_or_bad_base64_discards_the_transfer(rx):
    run(rx.handle({"type": "handoff_file_start", "id": "o", "index": 0, "name": "a.txt", "size": 3,
                   "sha256": "a" * 64, "chunks": 1}))
    r = run(rx.handle({"type": "handoff_file_chunk", "id": "o", "index": 0, "seq": 0,
                       "data": base64.b64encode(b"toolong").decode()}))
    assert r["ok"] is False and run(rx.handle({"type": "handoff_file_end", "id": "o", "index": 0}))["ok"] is False
    run(rx.handle({"type": "handoff_file_start", "id": "p", "index": 0, "name": "a.txt", "size": 3,
                   "sha256": "a" * 64, "chunks": 1}))
    assert run(rx.handle({"type": "handoff_file_chunk", "id": "p", "index": 0, "seq": 0, "data": "!!!"}))["ok"] is False


def test_incomplete_transfer_saves_nothing(rx):
    run(rx.handle({"type": "handoff_file_start", "id": "o", "index": 0, "name": "a.txt", "size": 200000,
                   "sha256": "a" * 64, "chunks": 3}))
    run(rx.handle({"type": "handoff_file_chunk", "id": "o", "index": 0, "seq": 0,
                   "data": base64.b64encode(b"x" * 10).decode()}))
    assert run(rx.handle({"type": "handoff_file_end", "id": "o", "index": 0}))["ok"] is False


def test_non_allowlisted_types_are_saved_inert_and_never_opened(rx):
    for i, n in enumerate(["setup.exe", "run.ps1", "a.zipx", "doc.html", "x.svg", "noext", "m.docm"]):
        res, _ = send(rx, n, b"x", oid=f"o{i}")
        assert res["ok"] and res["saved"].endswith(n + ".blocked") and "safe list" in res["note"]
    assert rx.rec.files == []


@pytest.mark.parametrize("pad", [" ", ".", ". . ", " " * 200, "." * 300])
def test_padding_cannot_hide_a_dangerous_extension(rx, pad):
    for name in ("x.exe" + pad, "x" + pad + ".exe", "x" * 200 + ".exe" + pad, ("a" * 150) + ".ps1"):
        res, _ = send(rx, name, b"MZ", oid="o" + str(abs(hash((name, pad)))))
        assert res["ok"], name
        saved = Path(res["saved"]).name
        assert saved.endswith(".blocked") and not saved.rstrip(" .").endswith((".exe", ".ps1")) or saved.endswith(".blocked")
        assert not saved.endswith((" ", ".")) and len(saved) <= 130


def test_long_name_keeps_its_extension_and_allowlist_still_applies(rx):
    res, _ = send(rx, "n" * 300 + ".pdf", b"x")
    name = Path(res["saved"]).name
    assert name.endswith(".pdf") and len(name) <= 120 and rx.rec.files


def test_trailing_dot_or_space_extension_is_normalised(rx):
    res, _ = send(rx, "report.pdf. ", b"x")
    assert Path(res["saved"]).name == "report.pdf"
    res, _ = send(rx, "tool.EXE ", b"x", oid="o2")
    assert Path(res["saved"]).name == "tool.exe.blocked"


def test_only_images_pdf_txt_auto_open_never_office(rx):
    for i, n in enumerate(["a.docx", "a.xlsx", "a.pptx", "a.zip", "a.csv", "a.json", "a.md"]):
        res, _ = send(rx, n, b"x", oid=f"o{i}")
        assert res["ok"] and res["opened"] is False and Path(res["saved"]).name == n
    assert rx.rec.files == []
    for i, n in enumerate(["a.pdf", "a.png", "a.JPG", "a.txt"]):
        assert send(rx, n, b"x", oid=f"p{i}")[0]["opened"] is True


def test_mark_of_the_web_written_for_every_saved_file(rx):
    a, _ = send(rx, "a.pdf", b"x")
    b, _ = send(rx, "b.exe", b"x", oid="o2")
    assert [str(p) for p in rx.rec.marked] == [a["saved"], b["saved"]]


def test_mark_of_the_web_stream_content_on_windows(tmp_path, monkeypatch):
    written = {}

    class F:
        def __init__(self, path):
            self.path = path

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def write(self, t):
            written[self.path] = t
    monkeypatch.setattr(H.sys, "platform", "win32")
    monkeypatch.setattr("builtins.open", lambda path, mode="r", **k: F(path))
    H.mark_of_the_web(tmp_path / "a.pdf")
    assert written[str(tmp_path / "a.pdf") + ":Zone.Identifier"] == "[ZoneTransfer]\r\nZoneId=3\r\n"
    monkeypatch.setattr("builtins.open", lambda *a, **k: (_ for _ in ()).throw(OSError("fat32")))
    H.mark_of_the_web(tmp_path / "b.pdf")                  # tolerated off NTFS


def test_non_windows_mark_is_a_noop(tmp_path, monkeypatch):
    monkeypatch.setattr(H.sys, "platform", "linux")
    H.mark_of_the_web(tmp_path / "a.pdf")
    assert list(tmp_path.iterdir()) == []


def test_too_many_simultaneous_transfers_refused(rx):
    for i in range(H.MAX_TRANSFERS):
        assert run(rx.handle({"type": "handoff_file_start", "id": "o", "index": i, "name": "a.txt", "size": 1,
                              "sha256": "a" * 64, "chunks": 1}))["ok"]
    assert run(rx.handle({"type": "handoff_file_start", "id": "o", "index": 9, "name": "a.txt", "size": 1,
                          "sha256": "a" * 64, "chunks": 1}))["ok"] is False


def test_links_open_through_the_url_action_only_for_plain_http(rx):
    res = run(rx.handle({"type": "handoff_items", "id": "o", "items": [
        {"kind": "url", "value": "https://example.org/a"}, {"kind": "url", "value": "javascript:alert(1)"},
        {"kind": "url", "value": "https://user:pw@example.org/"}, {"kind": "url", "value": "file:///c:/x"},
        {"kind": "bogus", "value": "x"}]}))
    assert rx.rec.urls == ["https://example.org/a"] and res["ok"] is False and len(res["refused"]) == 4


def test_app_names_are_plain_names_only(rx):
    res = run(rx.handle({"type": "handoff_items", "id": "o", "items": [
        {"kind": "app", "value": "Notepad"}, {"kind": "app", "value": "cmd /c calc"},
        {"kind": "app", "value": "..\\evil"}, {"kind": "app", "value": "a&b"}]}))
    assert rx.rec.apps == ["Notepad"] and len(res["refused"]) == 3


def test_malformed_frames_never_raise(rx):
    for m in ({"type": "handoff_items", "items": "x"}, {"type": "handoff_file_chunk"}, {"type": "handoff_file_end"},
              {"type": "handoff_file_start"}, {"type": "handoff_file_start", "id": 1, "index": "x"}, {"type": "other"}):
        run(rx.handle(m))


def test_agent_routes_handoff_frames_to_the_receiver(monkeypatch):
    seen = []

    class Fake:
        async def handle(self, msg):
            seen.append(msg["type"])
            return {"ok": True}
    monkeypatch.setattr(agent, "_HANDOFF", Fake())
    run(agent.handle_message(None, json.dumps({"type": "handoff_items", "id": "o", "items": []})))
    assert seen == ["handoff_items"]
