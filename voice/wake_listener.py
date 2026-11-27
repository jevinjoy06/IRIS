"""UART wake listener: receives the FPGA wake trigger and hands it to the pipeline.

Protocol (hardware/rtl/uart_tx.v + iris_top.v): 115200 8N1, no framing. On a wake
decision the FPGA sends exactly one byte, 0x57 ('W'). Any other byte (line noise,
a baud mismatch, boot garbage) is ignored. The board's wake gate already enforces a
~2 s refractory period; a host-side debounce guards against repeats anyway.

Off by default: the pipeline only creates a listener when ``uart_wake_port`` is set.
Missing pyserial or a missing/unplugged port never raises; the listener logs and
keeps retrying (port) or exits quietly (no pyserial).
"""
import threading
import time

try:
    import serial
except ImportError:
    serial = None

WAKE_BYTE = 0x57  # 'W'
PRESENCE_BYTE = 0x42  # 'B': Basys 3 BTNC pressed (R3-02b presence signal; off unless presence_callback is set)


class UARTWakeListener:
    """Listen for the wake trigger byte from the FPGA over UART."""

    def __init__(
        self,
        port: str,
        baud: int = 115200,
        wake_byte: int = WAKE_BYTE,
        debounce_s: float = 0.5,
        retry_s: float = 2.0,
        serial_factory=None,
        clock=time.monotonic,
        presence_callback=None,
        presence_byte: int = PRESENCE_BYTE,
        presence_interval_s: float = 5.0,
    ):
        """
        Args:
            port: Serial port (COM3 on Windows, /dev/ttyUSB1 on Linux)
            baud: Baud rate (default 115200)
            wake_byte: Byte value that triggers wake (default 0x57 = 'W')
            debounce_s: Ignore triggers arriving within this many seconds of the last
            retry_s: Delay between (re)open attempts when the port is missing/unplugged
            serial_factory: ``f(port, baud, timeout=...)`` returning a serial-like object
                (testing hook; defaults to ``serial.Serial``)
            clock: monotonic time source (testing hook)
        """
        self.port = port
        self.baud = baud
        self.wake_byte = wake_byte
        self.debounce_s = debounce_s
        self.retry_s = retry_s
        self._serial_factory = serial_factory
        self._clock = clock
        self._thread = None
        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._ser = None
        self._last_wake = None
        # R3-02b: flag-gated. With no callback the presence byte is ignored like any other noise.
        self._presence_callback = presence_callback
        self._presence_byte = presence_byte
        self._presence_interval_s = presence_interval_s
        self._last_presence = None

    def start(self) -> None:
        """Start background listener thread."""
        self._stop_event.clear()
        self._wake_event.clear()
        self._last_wake = None
        self._thread = threading.Thread(target=self._listen_loop, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        """Stop listener thread and close serial port."""
        self._stop_event.set()
        if self._thread:
            self._thread.join(timeout=2.0)
        self._close()

    def triggered(self) -> bool:
        """Check if wake event was triggered; clear flag if so."""
        if self._wake_event.is_set():
            self._wake_event.clear()
            return True
        return False

    # -- internals ---------------------------------------------------------

    def _close(self) -> None:
        ser, self._ser = self._ser, None
        if ser is None:
            return
        try:
            if ser.is_open:
                ser.close()
        except Exception as e:  # closing a dead port can raise; nothing more to do
            print(f"[uart_wake] close error (ignored): {e}")

    def _open(self):
        factory = self._serial_factory
        if factory is None:
            if serial is None:
                return None
            factory = serial.Serial
        return factory(self.port, self.baud, timeout=1.0)

    def _on_wake(self) -> None:
        print("[uart_wake] trigger received")
        self._wake_event.set()

    def _handle_presence(self) -> None:
        """BTNC: at most one signal per ``presence_interval_s``; a failing callback never kills the listener."""
        now = self._clock()
        if self._last_presence is not None and now - self._last_presence < self._presence_interval_s:
            return
        self._last_presence = now
        try:
            self._presence_callback()
        except Exception as e:  # noqa: BLE001
            print(f"[uart_wake] presence callback failed (ignored): {e}")

    def _handle_byte(self, value: int) -> None:
        if self._presence_callback is not None and value == self._presence_byte and value != self.wake_byte:
            self._handle_presence()
            return
        if value != self.wake_byte:
            return
        now = self._clock()
        if self._last_wake is not None and now - self._last_wake < self.debounce_s:
            return
        self._last_wake = now
        self._on_wake()

    def _listen_loop(self) -> None:
        """Background thread: (re)open the port, read bytes, fire on the wake byte."""
        if self._serial_factory is None and serial is None:
            print("[uart_wake] pyserial not installed (pip install pyserial>=3.5); UART wake disabled")
            return
        warned = False
        while not self._stop_event.is_set():
            try:
                if self._ser is None:
                    self._ser = self._open()
                    warned = False
                    print(f"[uart_wake] opened {self.port} at {self.baud} baud")
                data = self._ser.read(1)
                for value in data or b"":
                    self._handle_byte(value)
            except Exception as e:  # port missing, unplugged, or anything unexpected
                if not warned:
                    print(f"[uart_wake] {self.port}: {e}; retrying every {self.retry_s}s")
                    warned = True
                self._close()
                self._stop_event.wait(self.retry_s)
