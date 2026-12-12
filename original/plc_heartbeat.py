"""M100/M200 하트비트(통신 감시). 작업 스레드 1개가 자체 COM 연결을 소유하며 Tk나 작업 큐는 쓰지 않는다.

PC는 M100을 1초마다 반전해 쓰고, PLC가 반전하는 M200을 1초마다 읽는다.
3초 동안 읽기/쓰기가 안 되거나 M200이 변하지 않으면 이상으로 판단한다.
"""
from __future__ import annotations

from dataclasses import dataclass
import threading
import time

PC_HEARTBEAT_DEVICE = 'M100'
PLC_HEARTBEAT_DEVICE = 'M200'
HEARTBEAT_TOGGLE_SECONDS = 1.0  # M100을 1초마다 반전(한 주기 2초).
HEARTBEAT_POLL_SECONDS = 1.0  # M200은 1초마다 반전되는 것이 정상.
HEARTBEAT_VERIFY_SECONDS = 0.2  # 정기 읽기 값이 그대로면 0.2초 뒤 한 번 더 확인.
HEARTBEAT_TIMEOUT_SECONDS = 3.0


@dataclass(frozen=True)
class HeartbeatSnapshot:
    """하트비트 상태 스냅샷. state는 starting/ok/stopped/read_timeout/write_timeout/plc_stalled 중 하나."""
    state: str
    last_read_at: float | None
    last_change_at: float | None
    last_write_at: float | None
    rx_value: int | None
    tx_value: int | None
    message: str

    @property
    def healthy(self):
        """정상(ok) 상태인지."""
        return self.state == 'ok'

    @property
    def failed(self):
        """이상 상태인지(시작 중·정상·정지가 아니면 이상)."""
        return self.state not in ('starting', 'ok', 'stopped')


class HeartbeatState:
    """하트비트 상태 기록기. 읽기 성공만으로는 정상이 아니며, 멈춘 M200은 이상으로 판정한다."""
    def __init__(self, started_at, timeout=HEARTBEAT_TIMEOUT_SECONDS):
        self.started_at = started_at
        self.timeout = timeout
        self.last_read_at = self.last_change_at = self.last_write_at = None
        self.rx_value = self.tx_value = None
        self.read_error = self.write_error = ''
        self.stopped = False
        self.lock = threading.Lock()

    def read(self, value, now):
        """M200 읽기 결과를 기록한다. 값이 바뀌었으면 마지막 변화 시각을 갱신한다."""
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
        """M100 쓰기 완료를 기록한다."""
        with self.lock:
            self.tx_value = int(value)
            self.last_write_at = now
            self.write_error = ''

    def error(self, operation, error):
        """읽기/쓰기 오류 메시지를 기록한다."""
        with self.lock:
            if operation == 'read': self.read_error = str(error)
            else: self.write_error = str(error)

    def stop(self):
        """정지 상태로 표시한다."""
        with self.lock: self.stopped = True

    def snapshot(self, now):
        """현재 시각 기준으로 타임아웃을 판정해 HeartbeatSnapshot을 만든다."""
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
    """하트비트 작업 스레드. 별도 MX Component 연결로 M100 쓰기와 M200 읽기를 주기적으로 수행한다."""
    def __init__(self, logical_station_number, *, clock=time.monotonic,
                 plc_factory=None, com=None, retry_on_failure=True):
        self.logical_station_number = logical_station_number
        self.clock, self.plc_factory, self.com = clock, plc_factory, com
        self.retry_on_failure = retry_on_failure
        self.state = HeartbeatState(clock())
        self.stop_event = threading.Event()
        self.thread = None

    def start(self):
        """작업 스레드를 시작한다(이미 시작했거나 정지했으면 무시)."""
        if self.thread is not None or self.stop_event.is_set(): return
        self.thread = threading.Thread(target=self._run, name='PLC-Heartbeat', daemon=True)
        self.thread.start()

    def snapshot(self, now=None):
        """현재 하트비트 상태 스냅샷을 돌려준다."""
        return self.state.snapshot(self.clock() if now is None else now)

    def stop(self):
        """정지를 요청한다."""
        # UI 스레드에서는 join, COM 호출, 추가 디바이스 쓰기를 하지 않는다.
        self.stop_event.set()
        self.state.stop()

    @staticmethod
    def next_deadline(previous, period, now):
        """다음 주기 시각을 계산한다."""
        # 밀린 주기를 몰아서 재실행하지 않고 건너뛴다.
        deadline = previous + max(1, int((now - previous) / period) + 1) * period
        while deadline <= now: deadline += period
        return deadline

    def _run(self):
        """작업 스레드 본체: 연결, M100 토글 쓰기, M200 읽기, 실패 시 재연결을 반복한다."""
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
                    # 재연결 직후에는 현재 쓰기/읽기를 한 번만 하고 밀린 작업은 하지 않는다.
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
                    # 보조(확인용) 읽기가 느려 다음 정기 읽기 시각을 넘길 수도 있다.
                    # 이미 현재 비트를 읽었으므로, 놓친 정기 읽기를 곧바로
                    # 다시 하지 않고 건너뛴다.
                    if regular_due or self.clock() >= next_read:
                        next_read = self.next_deadline(next_read, HEARTBEAT_POLL_SECONDS, self.clock())
                if io_failed:
                    # COM 실패가 반복되면 잠시 쉬었다 재연결한다. 연결 종료도 이 스레드가 맡는다.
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
