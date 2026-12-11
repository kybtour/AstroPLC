# -*- coding: utf-8 -*-
# [2026-11-20 2차 수정본] 변경 이력
# 내용: PM101 설정파일 전환
# 행 번호는 이 파일의 최종본 기준 (함수 전체 구간).
# 1차 수정본을 기반으로 하며 기존 PLC 주소/안전 인터록은 변경하지 않음.
# - read_pm101_dat_settings: 35~39행
# - pm101_dat_header_lines: 42~45행
# 주의: 실제 PLC/광학장치 동작은 현장 검증이 필요함.
# --------------------------------------------------
from __future__ import annotations

import math
import re
import threading
import time
from pathlib import Path

DEFAULT_PERIOD = 0.5
SERIAL_IO_TIMEOUT_SEC = 0.05   # short read slices, never wait for a newline
RESPONSE_TIMEOUT_SEC = 1.0       # each SCPI request waits at most 1 second
NO_RESPONSE_MAX_ATTEMPTS = 3      # FAIL only when all three transmissions get no reply
NO_RESPONSE_RETRY_PAUSE_SEC = 0.05
FIRST_MEASUREMENT_TIMEOUT_SEC = RESPONSE_TIMEOUT_SEC  # first and repeated measurements: 1 second
POWER_ON_SETTLE_SEC = 0.5
MIN_PARTIAL_SETTLE_SEC = 0.12  # accept a non-terminated number after brief quiet
# PM101 포트/주기는 수증기 전용 setparameter_vapor.csv에 저장한다.
PM101_DAT_DEFAULTS = {
    "PM101_589": "",
    "PM101_1064": "",
    "PM101_BAUDRATE": "115200",
    "PM101_POLL_SECONDS": "0.5",
}


def read_pm101_dat_settings(path):
    """수증기 전용 CSV의 PM101 직렬 설정을 반환한다."""
    from settings_store import load_vapor
    settings, _table = load_vapor(path)
    return {key: settings.get(key, value) for key, value in PM101_DAT_DEFAULTS.items()}


def pm101_dat_header_lines(path):
    """구버전 호출자 호환 함수(설정은 이제 vapor CSV에만 보관)."""
    settings = read_pm101_dat_settings(path)
    return [f"{key},{settings[key]}" for key in PM101_DAT_DEFAULTS]

SELF_TEST_MAX_AGE = 9.0
CBIT_MEASUREMENT_MAX_AGE = 12.0  # preserve existing CBIT stale-reading policy
_NUMBER_RE = re.compile(r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?\Z")


class PM101Channel:
    def __init__(self, name, port, wavelength, *, baudrate=115200,
                 interval=DEFAULT_PERIOD, serial_factory=None):
        self.name = name
        self.port = str(port).strip()
        self.wavelength = int(wavelength)
        self.baudrate = int(baudrate)
        self.interval = max(0.1, float(interval))
        self.serial_factory = serial_factory
        self._lock = threading.Lock()
        self._enabled = False
        self._enabled_since = None
        self._first_measurement_pending = True
        self._value_mw = None
        self._updated = None
        self._test_ok = None
        self._test_response = None
        self._test_updated = None
        self._diagnostic_latched = None  # most recent PBIT/IBIT result, retained while OFF
        # CBIT must not report a new FAIL during 1st/2nd unanswered MEAS:POW?
        # command. The worker publishes failure only after the third timeout.
        self._measurement_retry_pending = False
        self._measurement_failed = False
        self._last_cbit_measurement_good = False
        self._test_request_id = 0
        self._test_completed_id = 0
        self._error = "미설정 COM 포트" if not self.port else "측정 OFF"
        # COM is opened once at application startup, even while PLC power is OFF.
        # The application never changes the PM101 wavelength automatically.
        self._connected_event = threading.Event()
        self._event = threading.Event()
        self._stop = threading.Event()
        self._thread = None

    def start(self):
        if not self.port or (self._thread and self._thread.is_alive()):
            return
        self._thread = threading.Thread(target=self._run, name="PM101-" + self.name,
                                        daemon=True)
        self._thread.start()

    def wait_for_connection(self, timeout=2.0):
        """Startup barrier: no SCPI traffic required to open the COM port."""
        return self._connected_event.wait(timeout)

    def set_enabled(self, value):
        if value and not self.port:
            return False
        with self._lock:
            if self._enabled != bool(value):
                self._test_ok = None
                self._test_response = None
                self._test_updated = None
                self._enabled_since = time.monotonic() if value else None
                if value:
                    # Hold the last confirmed CBIT (or successful BIT latch)
                    # until this power-on's first measurement is decided.
                    self._first_measurement_pending = True
                    self._measurement_retry_pending = True
                    self._measurement_failed = False
                else:
                    self._measurement_retry_pending = False
            self._enabled = bool(value)
            if not value:
                self._test_completed_id = self._test_request_id  # discard pending BIT
                self._value_mw = None
                self._updated = None
                self._error = "PLC 전원 OFF"
        self._event.set()
        return True

    @staticmethod
    def wavelength_command(wavelength_nm):
        """Format the PM101 SCPI command for future explicit/manual setup.

        This does not send anything: PBIT, IBIT, startup and measurement must
        never change the wavelength without an explicit operator request.
        """
        value = int(wavelength_nm)
        if not 1 <= value <= 10000:
            raise ValueError("PM101 파장은 1~10000 nm 범위의 정수여야 합니다")
        return f"SENS:CORR:WAVELENGTH {value}"

    def request_self_test(self):
        """Queue one *TST? for PBIT/IBIT without wavelength changes."""
        with self._lock:
            if not self.port or not self._enabled:
                return False
            self._test_request_id += 1
            self._diagnostic_latched = None
            self._test_ok = None
            self._test_response = None
            self._test_updated = None
        self._event.set()
        return True

    def cbit_healthy(self):
        """CBIT keeps last confirmed health while a 3-attempt query runs.

        During initial power-on or MEAS:POW? retries, a temporary empty sample
        must not look like a failed meter. The third no-response timeout (or
        invalid response / serial error) immediately becomes FAIL. Never mask
        an explicit PBIT/IBIT self-test FAIL.
        """
        with self._lock:
            if not self.port or self._diagnostic_latched is False:
                return False
            if not self._enabled:
                return self._diagnostic_latched is True
            if self._measurement_failed:
                return False
            now = time.monotonic()
            good = (self._updated is not None and self._value_mw is not None
                    and math.isfinite(self._value_mw) and self._value_mw >= 0.0
                    and 0 <= now - self._updated <= CBIT_MEASUREMENT_MAX_AGE)
            if good:
                self._last_cbit_measurement_good = True
                return True
            if self._measurement_retry_pending:
                # Only the verified last CBIT / PBIT / IBIT result may be held,
                # never invent a PASS for an untested/unconfigured meter.
                return bool(self._last_cbit_measurement_good
                            or self._diagnostic_latched is True)
            return False

    def snapshot(self, *, max_age=2.0):
        with self._lock:
            enabled, measured, updated, error = (self._enabled, self._value_mw,
                                                  self._updated, self._error)
            test_ok = self._test_ok
            test_response = self._test_response
            test_updated = self._test_updated
            diagnostic_latched = self._diagnostic_latched
        now = time.monotonic()
        if not enabled or updated is None or now - updated > max_age:
            measured = None
        if not enabled or test_updated is None or now - test_updated > SELF_TEST_MAX_AGE:
            test_ok = None
            test_response = None
        return {"configured": bool(self.port), "enabled": enabled,
                "mw": measured, "error": error, "updated": updated,
                "test_ok": test_ok, "test_response": test_response,
                "test_updated": test_updated,
                "diagnostic_latched": diagnostic_latched}

    def stop(self):
        self._stop.set()
        self._event.set()
        # Serial calls belong solely to the worker; never close its port from Tk.

    def _create_serial(self):
        factory = self.serial_factory
        if factory is None:
            try:
                import serial  # pyserial; required for real PM101 hardware
            except ModuleNotFoundError as exc:
                raise RuntimeError(
                    "pyserial 미설치: py -3.12-32 -m pip install pyserial"
                ) from exc
            factory = serial.Serial
        return factory(port=self.port, baudrate=self.baudrate, bytesize=8,
                       parity="N", stopbits=1, timeout=SERIAL_IO_TIMEOUT_SEC,
                       write_timeout=1.0, xonxoff=False, rtscts=False,
                       dsrdtr=False)

    @staticmethod
    def _write(conn, command):
        conn.write((command + "\n").encode("ascii"))
        if hasattr(conn, "flush"):
            conn.flush()

    @staticmethod
    def _response_lines(raw_text, command):
        """Strip exact command echoes; never treat an echo as the reply."""
        for part in re.split(r"[\r\n]+", raw_text):
            value = part.strip().replace("\x00", "").strip()
            value = value.lstrip("> ").strip()
            if value.upper().startswith(command.upper()):
                value = value[len(command):].strip().lstrip("=: ").strip()
            if value:
                yield value

    @staticmethod
    def _read_chunk(conn):
        """Read bytes as they arrive; don't block waiting for an LF terminator.

        Real pyserial supplies read() + in_waiting; older test doubles may
        provide only readline(). The serial worker exclusively owns the port.
        """
        read = getattr(conn, "read", None)
        if callable(read):
            available = getattr(conn, "in_waiting", 0)
            try:
                count = max(1, min(int(available), 512))
            except (TypeError, ValueError, OSError):
                count = 1
            return read(count)
        return conn.readline()

    @classmethod
    def _ask(cls, conn, command, *, timeout=RESPONSE_TIMEOUT_SEC):
        """Return immediately on an actual *TST? or MEAS:POW? response.

        A terminated numeric line completes immediately, and a numeric reply
        without LF completes after a short inter-byte quiet period. The
        deadline is only a LAST-RESORT no-reply watchdog: it never delays a
        valid response. Command echoes and incomplete numeric fragments do
        not count as completed responses.
        """
        reset = getattr(conn, "reset_input_buffer", None)
        if reset is not None:
            reset()
        cls._write(conn, command)
        deadline = time.monotonic() + timeout
        buffer = ""
        last_received_at = None
        while time.monotonic() < deadline:
            raw = cls._read_chunk(conn)
            if raw:
                if isinstance(raw, str):
                    raw = raw.encode("ascii", errors="replace")
                buffer = (buffer + raw.decode("ascii", errors="replace"))[-2048:]
                last_received_at = time.monotonic()

            parts = re.split(r"[\r\n]+", buffer)
            # Never mistake a newline-terminated command echo for the reply.
            for candidate in cls._response_lines("\n".join(parts[:-1]), command):
                if _NUMBER_RE.fullmatch(candidate):
                    return candidate
                if command == "*TST?":
                    # A complete nonnumeric self-test reply is a real FAIL.
                    return candidate

            # Certain PM101 serial adapters return a valid number without a
            # newline. Don't wait for the request's deadline: once
            # the numeric tail stops changing, deliver it to UI/BIT promptly.
            if (last_received_at is not None and
                    time.monotonic() - last_received_at >= MIN_PARTIAL_SETTLE_SEC):
                for candidate in cls._response_lines(parts[-1], command):
                    if _NUMBER_RE.fullmatch(candidate):
                        return candidate
            if not raw:
                # Nonblocking mock devices can return b'' immediately.
                time.sleep(0.01)
        raise TimeoutError(f"PM101 {command} 응답 없음: 통신 보호 시간 초과 ({timeout:.1f}초)")

    @classmethod
    def _ask_with_retries(cls, conn, command, *, timeout=RESPONSE_TIMEOUT_SEC,
                          channel_name=None):
        """Transmit up to 3 times on missing SCPI replies, not on explicit FAILs.

        _ask clears pending RX bytes before each send. Valid replies return
        immediately, so the retry delay has no effect on healthy hardware.
        """
        for attempt in range(1, NO_RESPONSE_MAX_ATTEMPTS + 1):
            try:
                return cls._ask(conn, command, timeout=timeout)
            except TimeoutError as error:
                if attempt == NO_RESPONSE_MAX_ATTEMPTS:
                    raise TimeoutError(
                        f"PM101 {command} {NO_RESPONSE_MAX_ATTEMPTS}회 명령 후 "
                        f"응답 없음 ({timeout:.1f}초/회)"
                    ) from error
                prefix = f"[PM101 {channel_name}]" if channel_name else "[PM101]"
                print(f"{prefix} {command} 무응답 "
                      f"({attempt}/{NO_RESPONSE_MAX_ATTEMPTS}), 재송신", flush=True)
                time.sleep(NO_RESPONSE_RETRY_PAUSE_SEC)
        raise AssertionError("unreachable")

    def _wait(self, seconds):
        self._event.wait(seconds)
        self._event.clear()

    @staticmethod
    def _test_passed(response):
        """PM101x *TST? replies 0 for pass; nonzero/invalid data fail."""
        try:
            value = float(response)
            return math.isfinite(value) and value == 0.0
        except (TypeError, ValueError):
            return False

    def _run(self):
        conn = None
        try:
            while not self._stop.is_set():
                # Open COM immediately at application startup, even if the
                # PLC-controlled physical meter power is currently OFF.
                try:
                    if conn is None:
                        conn = self._create_serial()
                        self._connected_event.set()
                    with self._lock:
                        enabled = self._enabled
                        enabled_since = self._enabled_since
                    if not enabled:
                        # Keep COM connected. No SCPI commands while power OFF.
                        self._wait(0.2)
                        continue
                    remaining = POWER_ON_SETTLE_SEC - (time.monotonic() - enabled_since)
                    if remaining > 0:
                        self._wait(min(remaining, 0.1))
                        continue
                    with self._lock:
                        pending_test = (self._test_request_id > self._test_completed_id)
                        request_id = self._test_request_id
                    if pending_test:
                        try:
                            response = self._ask_with_retries(conn, "*TST?", channel_name=self.name)
                            passed = self._test_passed(response)
                        except TimeoutError as error:
                            # Publish a FINAL FAIL only after all three sends;
                            # otherwise PBIT/IBIT may time out without a result.
                            response, passed = "NO RESPONSE (3 attempts)", False
                            print(f"[PM101 {self.name}] *TST? FAIL: {error}", flush=True)
                        with self._lock:
                            if self._enabled and request_id == self._test_request_id:
                                self._test_ok = passed
                                self._test_response = response
                                self._test_updated = time.monotonic()
                                self._diagnostic_latched = passed
                                self._test_completed_id = request_id
                        if not passed and response != "NO RESPONSE (3 attempts)":
                            print(f"[PM101 {self.name}] *TST? FAIL: {response!r}", flush=True)
                    try:
                        with self._lock:
                            first_measurement = self._first_measurement_pending
                            self._measurement_retry_pending = True
                        response_timeout = (FIRST_MEASUREMENT_TIMEOUT_SEC
                                            if first_measurement else RESPONSE_TIMEOUT_SEC)
                        watts = float(self._ask_with_retries(
                            conn, "MEAS:POW?", timeout=response_timeout,
                            channel_name=self.name))
                        if not math.isfinite(watts):
                            raise ValueError(f"유효하지 않은 광출력: {watts}")
                        if watts < 0.0:
                            watts = 0.000
                        with self._lock:
                            if self._enabled:
                                self._value_mw = watts * 1000.0
                                self._updated = time.monotonic()
                                self._first_measurement_pending = False
                                self._measurement_retry_pending = False
                                self._measurement_failed = False
                                self._last_cbit_measurement_good = True
                                self._error = ""
                    except (TimeoutError, ValueError) as exc:
                        # The no-reply retry budget was already exhausted.
                        # Keep a preceding valid sample during retries, but
                        # invalidate it after the third unanswered command.
                        with self._lock:
                            self._value_mw = None
                            self._updated = None
                            self._measurement_retry_pending = False
                            self._measurement_failed = True
                        raise
                    self._wait(self.interval)
                except Exception as exc:
                    error = str(exc)
                    with self._lock:
                        self._value_mw = None
                        self._updated = None
                        self._measurement_retry_pending = False
                        self._measurement_failed = True
                        self._test_ok = None
                        self._test_response = None
                        self._test_updated = None
                        if self._error != error:
                            print(f"[PM101 {self.name}] {error}", flush=True)
                        self._error = error
                    if conn is not None:
                        try:
                            conn.close()
                        except Exception:
                            pass
                        conn = None
                    self._connected_event.clear()
                    self._wait(1.0)
        finally:
            self._connected_event.clear()
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass


class PM101Manager:
    """Two channel manager. A blank port means no serial mW measurement."""
    def __init__(self, ports=None, *, baudrate=115200, interval=DEFAULT_PERIOD,
                 serial_factory=None):
        ports = ports or {}
        self.channels = {
            name: PM101Channel(name, ports.get(name, ""), wavelength,
                               baudrate=baudrate, interval=interval,
                               serial_factory=serial_factory)
            for name, wavelength in (("laser589", 589), ("laser1064", 1064))
        }

    @classmethod
    def from_dat(cls, path):
        config = read_pm101_dat_settings(path)
        ports = {"laser589": config["PM101_589"],
                 "laser1064": config["PM101_1064"]}
        active = [port.upper() for port in ports.values() if str(port).strip()]
        if len(active) != len(set(active)):
            raise ValueError("589/1064 PM101에 동일한 COM 포트를 지정할 수 없습니다")
        baudrate = int(config["PM101_BAUDRATE"])
        interval = float(config["PM101_POLL_SECONDS"])
        if baudrate <= 0 or not 0.1 <= interval <= 10.0 or not math.isfinite(interval):
            raise ValueError("PM101 baudrate 또는 poll_seconds 설정 범위 오류")
        return cls(ports, baudrate=baudrate, interval=interval)

    def start(self):
        for channel in self.channels.values():
            channel.start()

    def wait_for_connections(self, timeout_per_port=2.0):
        """Wait for configured COM ports before startup PBIT; no SCPI queries."""
        all_connected = True
        for channel in self.channels.values():
            if not channel.port:
                continue
            if not channel.wait_for_connection(timeout_per_port):
                print(f"[PM101 {channel.name}] PBIT 전 {channel.port} 연결 확인 실패", flush=True)
                all_connected = False
        return all_connected

    def is_configured(self, name):
        return bool(self.channels[name].port)

    def set_enabled(self, name, enabled):
        return self.channels[name].set_enabled(enabled)

    def snapshot(self, name):
        return self.channels[name].snapshot()

    def request_self_test(self, name):
        """IBIT or explicit diagnostics: never change wavelength."""
        return self.channels[name].request_self_test()

    def cbit_healthy(self, name):
        return self.channels[name].cbit_healthy()

    def stop(self):
        for channel in self.channels.values():
            channel.stop()
