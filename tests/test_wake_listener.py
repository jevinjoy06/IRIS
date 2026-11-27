"""Tests for voice/wake_listener.py — UARTWakeListener class."""
import threading
from unittest.mock import MagicMock, patch

from voice.wake_listener import UARTWakeListener


class TestUARTWakeListenerConstructor:
    """Test UARTWakeListener constructor and initial state."""

    def test_constructor_stores_port(self):
        """Constructor should store the serial port string."""
        listener = UARTWakeListener("COM3")
        assert listener.port == "COM3"

    def test_constructor_stores_baud(self):
        """Constructor should store a custom baud rate."""
        listener = UARTWakeListener("COM3", baud=9600)
        assert listener.baud == 9600

    def test_constructor_default_baud(self):
        """Default baud rate should be 115200."""
        listener = UARTWakeListener("COM3")
        assert listener.baud == 115200

    def test_constructor_default_wake_byte(self):
        """Default wake byte should be 0x57 ('W')."""
        listener = UARTWakeListener("COM3")
        assert listener.wake_byte == 0x57

    def test_constructor_custom_wake_byte(self):
        """Constructor should store a custom wake byte."""
        listener = UARTWakeListener("COM3", wake_byte=0xAA)
        assert listener.wake_byte == 0xAA

    def test_constructor_thread_initially_none(self):
        """_thread should be None before start() is called."""
        listener = UARTWakeListener("COM3")
        assert listener._thread is None

    def test_constructor_ser_initially_none(self):
        """_ser should be None before the listener thread opens a port."""
        listener = UARTWakeListener("COM3")
        assert listener._ser is None

    def test_constructor_stop_event_is_threading_event(self):
        """_stop_event should be a threading.Event."""
        listener = UARTWakeListener("COM3")
        assert isinstance(listener._stop_event, type(threading.Event()))

    def test_constructor_wake_event_is_threading_event(self):
        """_wake_event should be a threading.Event."""
        listener = UARTWakeListener("COM3")
        assert isinstance(listener._wake_event, type(threading.Event()))


class TestUARTWakeListenerTriggered:
    """Test UARTWakeListener.triggered() method."""

    def test_triggered_returns_false_initially(self):
        """triggered() should return False when no wake event has been set."""
        listener = UARTWakeListener("COM3")
        assert listener.triggered() is False

    def test_triggered_returns_true_when_event_set(self):
        """triggered() should return True when _wake_event is set."""
        listener = UARTWakeListener("COM3")
        listener._wake_event.set()
        assert listener.triggered() is True

    def test_triggered_clears_event_after_returning_true(self):
        """triggered() should clear _wake_event so the flag is consumed."""
        listener = UARTWakeListener("COM3")
        listener._wake_event.set()
        listener.triggered()
        assert not listener._wake_event.is_set()

    def test_triggered_returns_false_on_second_call(self):
        """Second consecutive call to triggered() should return False (flag consumed)."""
        listener = UARTWakeListener("COM3")
        listener._wake_event.set()
        first = listener.triggered()
        second = listener.triggered()
        assert first is True
        assert second is False


class TestUARTWakeListenerStartStop:
    """Test UARTWakeListener.start() and stop() methods."""

    def test_start_creates_daemon_thread(self):
        """start() should create a daemon=True background thread."""
        real_thread = threading.Thread
        with patch("threading.Thread") as mock_thread_cls:
            mock_thread = MagicMock(spec=real_thread)
            mock_thread_cls.return_value = mock_thread

            listener = UARTWakeListener("COM3")
            listener.start()

            mock_thread_cls.assert_called_once()
            call_kwargs = mock_thread_cls.call_args[1]
            assert call_kwargs.get("daemon") is True
            mock_thread.start.assert_called_once()

    def test_start_clears_stop_event(self):
        """start() should clear _stop_event so a restarted listener runs."""
        listener = UARTWakeListener("COM3")
        listener._stop_event.set()  # Simulate previously stopped state

        with patch("threading.Thread") as mock_thread_cls:
            mock_thread_cls.return_value = MagicMock()
            listener.start()

        assert not listener._stop_event.is_set()

    def test_start_clears_wake_event(self):
        """start() should clear any stale _wake_event from a previous run."""
        listener = UARTWakeListener("COM3")
        listener._wake_event.set()

        with patch("threading.Thread") as mock_thread_cls:
            mock_thread_cls.return_value = MagicMock()
            listener.start()

        assert not listener._wake_event.is_set()

    def test_stop_sets_stop_event(self):
        """stop() should set _stop_event to signal the thread to exit."""
        listener = UARTWakeListener("COM3")
        listener._thread = MagicMock()

        listener.stop()

        assert listener._stop_event.is_set()

    def test_stop_joins_thread_with_timeout(self):
        """stop() should join the listener thread with a 2-second timeout."""
        listener = UARTWakeListener("COM3")
        mock_thread = MagicMock()
        listener._thread = mock_thread

        listener.stop()

        mock_thread.join.assert_called_once_with(timeout=2.0)

    def test_stop_closes_open_serial_port(self):
        """stop() should close the serial port if it is open."""
        listener = UARTWakeListener("COM3")
        mock_ser = MagicMock()
        mock_ser.is_open = True
        listener._ser = mock_ser
        listener._thread = MagicMock()

        listener.stop()

        mock_ser.close.assert_called_once()

    def test_stop_skips_close_when_port_not_open(self):
        """stop() should not call close() when the serial port is already closed."""
        listener = UARTWakeListener("COM3")
        mock_ser = MagicMock()
        mock_ser.is_open = False
        listener._ser = mock_ser
        listener._thread = MagicMock()

        listener.stop()

        mock_ser.close.assert_not_called()


# ---------------------------------------------------------------------------
# Behaviour against a fake serial port (no hardware, no pyserial needed)
# ---------------------------------------------------------------------------
import time  # noqa: E402

import voice.wake_listener as wl  # noqa: E402


class FakeSerial:
    """Scripted serial port. Script items: bytes (returned one per read), b'' (timeout),
    or an Exception instance (raised, simulating an unplugged board)."""

    def __init__(self, script):
        self.script = list(script)
        self.is_open = True
        self.closed = False

    def read(self, n=1):
        if not self.script:
            time.sleep(0.005)
            return b""
        item = self.script.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    def close(self):
        self.is_open = False
        self.closed = True


def _run(listener, until, timeout=3.0):
    listener.start()
    deadline = time.time() + timeout
    while time.time() < deadline and not until():
        time.sleep(0.005)
    listener.stop()


def _listener(*ports, **kw):
    """Listener whose factory hands out the given fake ports in order."""
    ports = list(ports)
    opened = []

    def factory(port, baud, timeout=1.0):
        if not ports:
            raise OSError("no such port")
        p = ports.pop(0)
        if isinstance(p, Exception):
            raise p
        opened.append(p)
        return p

    kw.setdefault("retry_s", 0.01)
    kw.setdefault("debounce_s", 0.0)
    lst = UARTWakeListener("COM9", serial_factory=factory, **kw)
    lst.opened = opened
    return lst


class TestFakeSerial:
    def test_wake_byte_triggers(self):
        ser = FakeSerial([b"W"])
        lst = _listener(ser)
        _run(lst, lambda: lst._wake_event.is_set())
        assert lst.triggered() is True

    def test_garbage_bytes_ignored(self):
        ser = FakeSerial([b"\x00", b"\xff", b"w", b"x", b"\x1b"])
        lst = _listener(ser)
        _run(lst, lambda: not ser.script)
        time.sleep(0.05)
        assert lst.triggered() is False

    def test_wake_found_amid_garbage_in_a_burst(self):
        ser = FakeSerial([b"\xff\x00\x57\x13"])  # multi-byte read chunk
        lst = _listener(ser)
        _run(lst, lambda: lst._wake_event.is_set())
        assert lst.triggered() is True

    def test_debounce_collapses_repeats(self):
        ser = FakeSerial([b"W", b"W", b"W"])
        lst = _listener(ser, debounce_s=60.0)
        count = []
        orig = lst._on_wake
        lst._on_wake = lambda: (count.append(1), orig())
        _run(lst, lambda: not ser.script)
        time.sleep(0.05)
        assert len(count) == 1

    def test_debounce_allows_after_window(self):
        clock = [0.0]
        lst = _listener(FakeSerial([]), debounce_s=1.0)
        lst._clock = lambda: clock[0]
        lst._handle_byte(0x57)
        assert lst.triggered() is True
        clock[0] = 0.5
        lst._handle_byte(0x57)
        assert lst.triggered() is False
        clock[0] = 1.6
        lst._handle_byte(0x57)
        assert lst.triggered() is True

    def test_disconnect_then_reconnect(self):
        first = FakeSerial([OSError("device unplugged")])
        second = FakeSerial([b"W"])
        lst = _listener(first, second)
        _run(lst, lambda: lst._wake_event.is_set())
        assert first.closed
        assert lst.opened == [first, second]
        assert lst.triggered() is True

    def test_port_missing_at_start_then_appears(self):
        ser = FakeSerial([b"W"])
        lst = _listener(OSError("could not open port"), OSError("still missing"), ser)
        _run(lst, lambda: lst._wake_event.is_set())
        assert lst.triggered() is True

    def test_unexpected_exception_does_not_kill_thread(self):
        first = FakeSerial([ValueError("weird")])
        second = FakeSerial([b"W"])
        lst = _listener(first, second)
        _run(lst, lambda: lst._wake_event.is_set())
        assert lst.triggered() is True

    def test_stop_closes_port_and_ends_thread(self):
        ser = FakeSerial([])
        lst = _listener(ser)
        lst.start()
        time.sleep(0.05)
        lst.stop()
        assert ser.closed
        assert not lst._thread.is_alive()

    def test_stop_is_prompt_while_port_missing(self):
        lst = _listener(retry_s=30.0)  # factory always fails
        lst.start()
        time.sleep(0.05)
        t0 = time.time()
        lst.stop()
        assert time.time() - t0 < 1.5


class TestMissingPyserial:
    def test_no_pyserial_no_factory_exits_gracefully(self, monkeypatch, capsys):
        monkeypatch.setattr(wl, "serial", None)
        lst = UARTWakeListener("COM9", retry_s=0.01)
        lst.start()
        lst._thread.join(timeout=1.0)
        assert not lst._thread.is_alive()
        assert lst.triggered() is False
        assert capsys.readouterr().out.count("pyserial not installed") == 1

    def test_import_is_quiet(self, capsys):
        import importlib

        importlib.reload(wl)
        assert "pyserial" not in capsys.readouterr().out


class TestPipelineOffByDefault:
    def test_no_listener_without_port(self):
        from voice.pipeline import Pipeline

        p = Pipeline({})
        assert p.uart_port is None
        assert p._uart_listener is None


class TestPresenceByte:
    """R3-02b: Basys 3 BTNC as a flag-gated presence signal (never a wake)."""

    def test_ignored_without_a_callback(self):
        listener = UARTWakeListener("COM3")
        listener._handle_byte(0x42)
        assert listener.triggered() is False

    def test_fires_callback_not_wake_and_is_rate_limited(self):
        now = [0.0]
        calls = []
        listener = UARTWakeListener("COM3", clock=lambda: now[0], presence_callback=lambda: calls.append(1))
        listener._handle_byte(0x42)
        now[0] = 2.0
        listener._handle_byte(0x42)
        assert calls == [1] and listener.triggered() is False
        now[0] = 5.1
        listener._handle_byte(0x42)
        assert calls == [1, 1]

    def test_failing_callback_does_not_raise_and_wake_still_works(self):
        def boom():
            raise RuntimeError("x")
        listener = UARTWakeListener("COM3", presence_callback=boom)
        listener._handle_byte(0x42)
        listener._handle_byte(0x57)
        assert listener.triggered() is True
