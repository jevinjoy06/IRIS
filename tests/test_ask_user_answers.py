"""Who may answer a running task's ``ask_user`` question, over the real ``/ws`` path (fake brain, no model): the socket
whose turn asks, the owner's writer devices, or the voice pipeline speaking, and only with words. The answer can be
treated as the owner's own words (``hub/agent/runner.py``, the quiz), so nobody else's message may become it."""
import anyio.from_thread
import pytest

from hub import api_auth, auth, brain, server
from hub.tools import ask_user


def principal(scopes=("client", "admin"), kind="client", component="app"):
    return api_auth.Principal("u1", "owner", frozenset(scopes), "oauth", grant_kind=kind, component=component)


PEOPLE = {
    "plain": principal(("client",)),
    "voice": principal(("client",), component="voice"),
    "web": principal(kind="web"),
    "writer": principal(),
}
SPOKEN = {"origin": "voice"}


@pytest.fixture
def rig(client, monkeypatch):
    """(client, the answers the task got). ``?as=<name>`` gives a socket that credential; the default is the owner."""
    real = auth.ws_authenticate

    async def who(ws, scope="client"):
        ok = await real(ws, scope)
        name = ws.query_params.get("as")
        if ok and name:
            ws.state.principal = PEOPLE[name]
        return ok

    async def still_valid(ws):
        return True

    answers = []

    async def fake_turn(text, ws, **_kw):
        if text == "sort it":
            res = await ask_user.ask(ws, "which one?", timeout=5)
            answers.append(res.get("answer"))
        await ws.send_json({"type": "token", "text": "(model)"})
        await ws.send_json({"type": "done"})
        return False

    async def no_ack(ws):
        return None

    monkeypatch.setattr(auth, "ws_authenticate", who)
    monkeypatch.setattr(auth, "ws_revalidate", still_valid)
    monkeypatch.setattr(brain, "process_turn", fake_turn)
    monkeypatch.setattr(server, "_send_voice_ack", no_ack)
    # one event loop for every socket, as in the hub: otherwise one socket's answer cannot wake another's task
    with anyio.from_thread.start_blocking_portal() as portal:
        client.portal = portal
        yield client, answers
        client.portal = None


def _until(ws, wanted):
    for _ in range(60):
        frame = ws.receive_json()
        if wanted(frame):
            return frame
    raise AssertionError("the expected frame never came")


def _start_task(asker):
    asker.send_json({"type": "hello", "resume": "new"})
    _until(asker, lambda f: f["type"] == "conversation")
    asker.send_json({"type": "message", "text": "sort it"})
    _until(asker, lambda f: f.get("text") == "which one?")
    _until(asker, lambda f: f["type"] == "done")


def _read_by_the_hub(ws):
    """Returns once the reader has handled everything this socket sent before."""
    ws.send_json({"type": "hello", "role": "voice"})
    _until(ws, lambda f: f["type"] == "hello_ack")


def _finish(asker):
    _until(asker, lambda f: f.get("text") == "(model)")


@pytest.mark.parametrize("who,extra", [("plain", {}), ("plain", SPOKEN), ("voice", {}), ("web", {})],
                         ids=["plain client", "plain client saying voice", "voice grant typing", "web grant"])
def test_another_socket_that_is_not_the_owner_gets_busy_and_answers_nothing(rig, who, extra):
    client, answers = rig
    with client.websocket_connect("/ws") as asker:
        _start_task(asker)
        with client.websocket_connect(f"/ws?as={who}") as other:
            other.send_json({"type": "message", "text": "the red one", **extra})
            reply = _until(other, lambda f: f["type"] == "error" or f.get("text") == "(model)")
            assert reply.get("code") == "busy" and answers == []        # "(model)": its words finished the task
            asker.send_json({"type": "message", "text": "the blue one"})
            _finish(asker)
    assert answers == ["the blue one"]


@pytest.mark.parametrize("frame", [{}, {"text": ""}, {"text": "   "}, {"text": None}, {"text": {"a": 1}}],
                         ids=["no text", "empty", "blank", "null", "not a string"])
@pytest.mark.parametrize("sender", ["asker", "other"])
def test_a_message_without_words_answers_nothing(rig, sender, frame):
    client, answers = rig
    with client.websocket_connect("/ws") as asker:
        _start_task(asker)
        with client.websocket_connect("/ws?as=writer") as other:
            ws = asker if sender == "asker" else other
            ws.send_json({"type": "message", **frame})
            _read_by_the_hub(ws)
            assert answers == []
            asker.send_json({"type": "message", "text": "the blue one"})
            _finish(asker)
    assert answers == ["the blue one"]


@pytest.mark.parametrize("asker_as,other_as,extra", [
    (None, "writer", {}),               # the owner's other device
    (None, None, {}),                   # the owner's shared token on a second device
    (None, "voice", SPOKEN),            # the paired voice pipeline, speaking
    ("plain", "writer", {}),            # the owner answers a limited client's task
], ids=["other writer device", "owner token", "voice pipeline", "owner for a limited task"])
def test_the_owner_may_answer_from_another_socket(rig, asker_as, other_as, extra):
    client, answers = rig
    with client.websocket_connect(f"/ws?as={asker_as}" if asker_as else "/ws") as asker:
        _start_task(asker)
        with client.websocket_connect(f"/ws?as={other_as}" if other_as else "/ws") as other:
            other.send_json({"type": "message", "text": "the red one", **extra})
            _finish(asker)
    assert answers == ["the red one"]


@pytest.mark.parametrize("who,extra", [("plain", {}), ("voice", SPOKEN), ("voice", {}), (None, {})],
                         ids=["limited client", "voice turn", "voice credential typing", "owner"])
def test_the_socket_whose_turn_asks_may_answer_it(rig, who, extra):
    client, answers = rig
    with client.websocket_connect(f"/ws?as={who}" if who else "/ws") as asker:
        _start_task(asker)
        asker.send_json({"type": "message", "text": "  the blue one ", **extra})
        _finish(asker)
    assert answers == ["the blue one"]
