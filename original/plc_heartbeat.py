"""M100/M200 watchdog. One worker owns its COM connection; no Tk or job queue."""
from __future__ import annotations

from dataclasses import dataclass
import threading
import time

PC_HEARTBEAT_DEVICE = 'M100'
PLC_HEARTBEAT_DEVICE = 'M200'
HEARTBEAT_TOGGLE_SECONDS = 1.0  # Invert M100 once per second (full cycle: 2 s).
HEARTBEAT_POLL_SECONDS = 1.0  # M200 is expected to invert once per second.
HEARTBEAT_VERIFY_SECONDS = 0.2  # Recheck an unchanged regular sample once.
HEARTBEAT_TIMEOUT_SECONDS = 3.0


@dataclass(frozen=True)
class HeartbeatSnapshot:
    state: str
    last_read_at: float | None
    last_change_at: float | None
    last_write_at: float | None
    rx_value: int | None
    tx_value: int | None
    message: str

    @property
    def healthy(self):
        return self.state == 'ok'

    @property
    def failed(self):
        return self.state not in ('starting', 'ok', 'stopped')


class HeartbeatState:
    """Successful reads alone cannot keep a frozen M200 healthy."""
    def __init__(self, started_at, timeout=HEARTBEAT_TIMEOUT_SECONDS):
        self.started_at = started_at
        self.timeout = timeout
        self.last_read_at = self.last_change_at = self.last_write_at = None
        self.rx_value = self.tx_value = None
        self.read_error = self.write_error = ''
        self.stopped = False
        self.lock = threading.Lock()

    def read(self, value, now):
        value = int(value)
        if value not in (0, 1):
            raise ValueError(f'{PLC_HEARTBEAT_DEVICE} 비트값 오류: {value}')
        with self.lock:
            if self.rx_value is not None and value != self.rx_value:
                self.last_change_at = now
            self.rx_value = value
            self.last_read_at = now
            self.read_error = ''

    def written(self, value, now):
        with self.lock:
            self.tx_value = int(value)
            self.last_write_at = now
            self.write_error = ''

    def error(self, operation, error):
        with self.lock:
            if operation == 'read': self.read_error = str(error)
            else: self.write_error = str(error)

    def stop(self):
        with self.lock: self.stopped = True

    def snapshot(self, now):
        with self.lock:
            def age(when): return now - (self.started_at if when is None else when)
            if self.stopped:
                state, message = 'stopped', ''
            elif age(self.last_read_at) >= self.timeout:
                state = 'read_timeout'
                message = f'{PLC_HEARTBEAT_DEVICE} 읽기 응답이 {self.timeout:g}초 이상 없습니다.'
                if self.read_error: message += '\n최근 오류: ' + self.read_error
            elif age(self.last_write_at) >= self.timeout:
                state = 'write_timeout'
                message = f'{PC_HEARTBEAT_DEVICE} 쓰기가 {self.timeout:g}초 이상 완료되지 않았습니다.'
                if self.write_error: message += '\n최근 오류: ' + self.write_error
            elif age(self.last_change_at) >= self.timeout:
                state = 'plc_stalled'
                message = f'{PLC_HEARTBEAT_DEVICE} 값이 {self.timeout:g}초 이상 변하지 않습니다.'
            elif self.last_change_at is None or self.last_write_at is None:
                state, message = 'starting', ''
            else:
                state, message = 'ok', ''
            return HeartbeatSnapshot(state, self.last_read_at, self.last_change_at,
                self.last_write_at, self.rx_value, self.tx_value, message)


class PLCHeartbeat:
    def __init__(self, logical_station_number, *, clock=time.monotonic,
                 plc_factory=None, com=None, retry_on_failure=True):
        self.logical_station_number = logical_station_number
        self.clock, self.plc_factory, self.com = clock, plc_factory, com
        self.retry_on_failure = retry_on_failure
        self.state = HeartbeatState(clock())
        self.stop_event = threading.Event()
        self.thread = None

    def start(self):
        if self.thread is not None or self.stop_event.is_set(): return
        self.thread = threading.Thread(target=self._run, name='PLC-Heartbeat', daemon=True)
        self.thread.start()

    def snapshot(self, now=None):
        return self.state.snapshot(self.clock() if now is None else now)

    def stop(self):
        # No join, COM call, or extra device write on the UI thread.
        self.stop_event.set()
        self.state.stop()

    @staticmethod
    def next_deadline(previous, period, now):
        # Skip missed periods instead of replaying old edges/reads in a burst.
        deadline = previous + max(1, int((now - previous) / period) + 1) * period
        while deadline <= now: deadline += period
        return deadline

    def _run(self):
        plc = None
        initialized = False
        com = self.com
        try:
            if com is None:
                import pythoncom
                com = pythoncom
            com.CoInitialize()
            initialized = True
            factory = self.plc_factory
            if factory is None:
                from Plc_control import PLCController
                factory = PLCController
            plc = factory(self.logical_station_number, test_mode=False)
            next_read = next_write = self.clock()
            verify_at = None
            next_connect = next_read
            tx_value = 0
            rx_value = None
            while not self.stop_event.is_set():
                now = self.clock()
                if not plc.is_connected:
                    if now < next_connect:
                        self.stop_event.wait(min(0.1, next_connect - now))
                        continue
                    try:
                        plc.connect()
                    except Exception as error:
                        self.state.error('read', error)
                        self.state.error('write', error)
                        if not self.retry_on_failure:
                            break
                        next_connect = self.clock() + 1.0
                        continue
                    # Reconnect performs one current write/read, with no backlog.
                    next_read = next_write = self.clock()
                    verify_at = None
                io_failed = False
                if not self.stop_event.is_set() and self.clock() >= next_write:
                    try:
                        plc.set_device(PC_HEARTBEAT_DEVICE, tx_value)
                        if not self.stop_event.is_set():
                            self.state.written(tx_value, self.clock())
                            tx_value ^= 1
                    except Exception as error:
                        self.state.error('write', error)
                        io_failed = True
                    next_write = self.next_deadline(next_write, HEARTBEAT_TOGGLE_SECONDS, self.clock())
                regular_due = self.clock() >= next_read
                verify_due = verify_at is not None and self.clock() >= verify_at
                if not self.stop_event.is_set() and (regular_due or verify_due):
                    verify_at = None
                    try:
                        value = int(plc.get_device(PLC_HEARTBEAT_DEVICE))
                        if not self.stop_event.is_set():
                            self.state.read(value, self.clock())
                            if regular_due and rx_value is not None and value == rx_value:
                                verify_at = self.clock() + HEARTBEAT_VERIFY_SECONDS
                            rx_value = value
                    except Exception as error:
                        self.state.error('read', error)
                        io_failed = True
                    # A slow supplemental read can also cross the next regular
                    # deadline. It already sampled the current bit; skip that
                    # missed read rather than issuing it immediately again.
                    if regular_due or self.clock() >= next_read:
                        next_read = self.next_deadline(next_read, HEARTBEAT_POLL_SECONDS, self.clock())
                if io_failed:
                    # Back off repeated COM failures. Close remains on this owner.
                    try: plc.disconnect()
                    except Exception: pass
                    if not self.retry_on_failure:
                        break
                    next_connect = self.clock() + 1.0
                    verify_at = None
                remaining = min(next_read, next_write,
                                verify_at if verify_at is not None else float('inf')) - self.clock()
                self.stop_event.wait(max(0.001, remaining))
        except Exception as error:
            self.state.error('read', error)
            self.state.error('write', error)
        finally:
            if plc is not None:
                try: plc.disconnect()
                except Exception: pass
            if initialized: com.CoUninitialize()
