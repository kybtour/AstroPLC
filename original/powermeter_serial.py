# -*- coding: utf-8 -*-
"""Thorlabs PM101 광파워미터 2대(589nm, 1064nm) 시리얼(SCPI) 통신.

채널마다 작업 스레드 1개가 COM 포트를 독점한다. 프로그램 시작 시 포트를 열고,
PLC가 미터 전원을 켜면(set_enabled) 0.5초 안정화 후 MEAS:POW?로 주기 측정한다.
무응답은 3회 재송신 후에야 FAIL로 처리하며, 파장 설정은 자동으로 바꾸지 않는다.
"""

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
SERIAL_IO_TIMEOUT_SEC = 0.05   # 짧게 나눠 읽기. 줄바꿈을 기다리지 않는다.
RESPONSE_TIMEOUT_SEC = 1.0       # SCPI 요청 1회당 최대 1초 대기
NO_RESPONSE_MAX_ATTEMPTS = 3      # 세 번 모두 무응답일 때만 FAIL
NO_RESPONSE_RETRY_PAUSE_SEC = 0.05
FIRST_MEASUREMENT_TIMEOUT_SEC = RESPONSE_TIMEOUT_SEC  # 첫 측정과 반복 측정 모두 1초
POWER_ON_SETTLE_SEC = 0.5
MIN_PARTIAL_SETTLE_SEC = 0.12  # 종료문자 없는 숫자도 잠깐 조용하면 응답으로 인정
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
CBIT_MEASUREMENT_MAX_AGE = 12.0  # 기존 CBIT 측정값 만료 기준 유지
_NUMBER_RE = re.compile(r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?\Z")


class PM101Channel:
    """PM101 한 대(채널)의 시리얼 통신과 측정 상태. 작업 스레드가 포트를 독점한다."""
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
        self._diagnostic_latched = None  # 가장 최근 PBIT/IBIT 결과. 전원 OFF 중에도 유지
        # 1·2번째 MEAS:POW? 무응답 중에는 CBIT가 새 FAIL을 보고하면 안 된다.
        # 작업 스레드는 세 번째 타임아웃 뒤에만 실패를 게시한다.
        self._measurement_retry_pending = False
        self._measurement_failed = False
        self._last_cbit_measurement_good = False
        self._test_request_id = 0
        self._test_completed_id = 0
        self._error = "미설정 COM 포트" if not self.port else "측정 OFF"
        # PLC 전원이 꺼져 있어도 COM 포트는 프로그램 시작 시 한 번 연다.
        # 프로그램은 PM101 파장을 자동으로 바꾸지 않는다.
        self._connected_event = threading.Event()
        self._event = threading.Event()
        self._stop = threading.Event()
        self._thread = None

    def start(self):
        """작업 스레드를 시작한다(포트 미설정이거나 이미 실행 중이면 무시)."""
        if not self.port or (self._thread and self._thread.is_alive()):
            return
        self._thread = threading.Thread(target=self._run, name="PM101-" + self.name,
                                        daemon=True)
        self._thread.start()

    def wait_for_connection(self, timeout=2.0):
        """시작 대기: COM 포트가 열릴 때까지 기다린다(SCPI 통신은 필요 없음)."""
        return self._connected_event.wait(timeout)

    def set_enabled(self, value):
        """PLC 전원 ON/OFF에 맞춰 측정을 켜거나 끈다. 포트가 없으면 False."""
        if value and not self.port:
            return False
        with self._lock:
            if self._enabled != bool(value):
                self._test_ok = None
                self._test_response = None
                self._test_updated = None
                self._enabled_since = time.monotonic() if value else None
                if value:
                    # 이번 전원 투입의 첫 측정 결과가 나올 때까지 마지막으로 확인된
                    # CBIT(또는 성공한 BIT 결과)를 유지한다.
                    self._first_measurement_pending = True
                    self._measurement_retry_pending = True
                    self._measurement_failed = False
                else:
                    self._measurement_retry_pending = False
            self._enabled = bool(value)
            if not value:
                self._test_completed_id = self._test_request_id  # 대기 중인 BIT 요청 폐기
                self._value_mw = None
                self._updated = None
                self._error = "PLC 전원 OFF"
        self._event.set()
        return True

    @staticmethod
    def wavelength_command(wavelength_nm):
        """PM101 파장 설정 SCPI 명령 문자열을 만든다(향후 수동 설정용).

        실제로 전송하지 않는다. PBIT·IBIT·시작·측정 중에는 운전자의 명시적 요청 없이
        파장을 바꾸면 안 된다.
        """
        value = int(wavelength_nm)
        if not 1 <= value <= 10000:
            raise ValueError("PM101 파장은 1~10000 nm 범위의 정수여야 합니다")
        return f"SENS:CORR:WAVELENGTH {value}"

    def request_self_test(self):
        """PBIT/IBIT용 *TST? 자가진단을 1회 요청한다(파장 변경 없음)."""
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
        """CBIT 건전성. 3회 재시도 질의 중에는 마지막으로 확인된 상태를 유지한다.

        처음 전원 투입이나 MEAS:POW? 재시도 중의 일시적 빈 값은 고장으로 보지 않는다.
        세 번째 무응답(또는 잘못된 응답/시리얼 오류)은 즉시 FAIL.
        명시적인 PBIT/IBIT 자가진단 FAIL은 절대 가리지 않는다.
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
        """현재 측정값(mW)과 자가진단 결과 사전. max_age초보다 오래된 측정값은 None."""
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
        """작업 스레드 정지를 요청한다."""
        self._stop.set()
        self._event.set()
        # 시리얼 호출은 작업 스레드 전용. Tk에서 포트를 닫지 않는다.

    def _create_serial(self):
        """pyserial 포트를 연다(8N1, 흐름제어 없음)."""
        factory = self.serial_factory
        if factory is None:
            try:
                import serial  # pyserial: 실제 PM101 장비에 필요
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
        """SCPI 명령에 줄바꿈을 붙여 보낸다."""
        conn.write((command + "\n").encode("ascii"))
        if hasattr(conn, "flush"):
            conn.flush()

    @staticmethod
    def _response_lines(raw_text, command):
        """명령 에코를 정확히 걸러 낸다. 에코를 응답으로 취급하지 않는다."""
        for part in re.split(r"[\r\n]+", raw_text):
            value = part.strip().replace("\x00", "").strip()
            value = value.lstrip("> ").strip()
            if value.upper().startswith(command.upper()):
                value = value[len(command):].strip().lstrip("=: ").strip()
            if value:
                yield value

    @staticmethod
    def _read_chunk(conn):
        """바이트가 오는 대로 읽는다. LF 종료문자를 기다리며 막히지 않는다.

        실제 pyserial은 read()와 in_waiting을 제공하고, 예전 테스트용 객체는 readline()만 있을 수 있다.
        포트는 시리얼 작업 스레드만 사용한다.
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
        """*TST? 또는 MEAS:POW?에 실제 응답이 오면 바로 돌려준다.

        줄바꿈으로 끝난 숫자 줄은 즉시 완료하고, LF 없는 숫자 응답은 바이트 사이가
        잠깐 조용해지면 완료한다. 마감 시간은 무응답 감시용 최후 수단일 뿐 정상 응답을
        늦추지 않는다. 명령 에코나 덜 받은 숫자 조각은 완료 응답으로 치지 않는다.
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
            # 줄바꿈으로 끝난 명령 에코를 응답으로 착각하지 않는다.
            for candidate in cls._response_lines("\n".join(parts[:-1]), command):
                if _NUMBER_RE.fullmatch(candidate):
                    return candidate
                if command == "*TST?":
                    # 완전한 비숫자 자가진단 응답은 실제 FAIL로 본다.
                    return candidate

            # 일부 PM101 시리얼 어댑터는 줄바꿈 없이 숫자를 보낸다. 마감 시간까지
            # 기다리지 않고, 숫자 끝부분이 더 이상 바뀌지 않으면
            # 곧바로 UI/BIT에 전달한다.
            if (last_received_at is not None and
                    time.monotonic() - last_received_at >= MIN_PARTIAL_SETTLE_SEC):
                for candidate in cls._response_lines(parts[-1], command):
                    if _NUMBER_RE.fullmatch(candidate):
                        return candidate
            if not raw:
                # 비차단 모의 장치는 즉시 b''를 돌려줄 수 있다.
                time.sleep(0.01)
        raise TimeoutError(f"PM101 {command} 응답 없음: 통신 보호 시간 초과 ({timeout:.1f}초)")

    @classmethod
    def _ask_with_retries(cls, conn, command, *, timeout=RESPONSE_TIMEOUT_SEC,
                          channel_name=None):
        """SCPI 응답이 없을 때만 최대 3번 송신한다(명시적 FAIL 응답은 재시도 안 함).

        _ask가 송신 전마다 수신 버퍼를 비운다. 정상 응답은 바로 돌아오므로
        재시도 대기는 정상 장비에 영향이 없다.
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
        """seconds초 동안 또는 이벤트가 올 때까지 기다린다."""
        self._event.wait(seconds)
        self._event.clear()

    @staticmethod
    def _test_passed(response):
        """PM101 *TST? 응답이 0이면 합격, 0이 아니거나 잘못된 값이면 불합격."""
        try:
            value = float(response)
            return math.isfinite(value) and value == 0.0
        except (TypeError, ValueError):
            return False

    def _run(self):
        """채널 작업 스레드 본체: 포트 열기, 전원 대기, 자가진단, 주기 측정, 오류 시 재연결."""
        conn = None
        try:
            while not self._stop.is_set():
                # PLC가 제어하는 미터 전원이 꺼져 있어도 프로그램 시작 즉시
                # COM 포트를 연다.
                try:
                    if conn is None:
                        conn = self._create_serial()
                        self._connected_event.set()
                    with self._lock:
                        enabled = self._enabled
                        enabled_since = self._enabled_since
                    if not enabled:
                        # COM 연결은 유지하되 전원 OFF 중에는 SCPI 명령을 보내지 않는다.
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
                            # 세 번 모두 송신한 뒤에만 최종 FAIL을 게시한다.
                            # 그렇지 않으면 PBIT/IBIT가 결과 없이 시간 초과될 수 있다.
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
                        # 무응답 재시도 횟수는 이미 모두 썼다.
                        # 재시도 중에는 이전 유효값을 유지하지만,
                        # 세 번째 무응답 뒤에는 무효화한다.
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
    """589/1064 채널 2개를 관리한다. 포트가 비어 있으면 그 채널은 mW 측정을 하지 않는다."""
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
        """수증기 설정 CSV에서 포트·통신속도·측정주기를 읽어 관리자를 만든다. 두 채널 포트가 같으면 ValueError."""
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
        """모든 채널 작업 스레드를 시작한다."""
        for channel in self.channels.values():
            channel.start()

    def wait_for_connections(self, timeout_per_port=2.0):
        """시작 PBIT 전에 설정된 COM 포트가 모두 열렸는지 기다린다(SCPI 질의 없음)."""
        all_connected = True
        for channel in self.channels.values():
            if not channel.port:
                continue
            if not channel.wait_for_connection(timeout_per_port):
                print(f"[PM101 {channel.name}] PBIT 전 {channel.port} 연결 확인 실패", flush=True)
                all_connected = False
        return all_connected

    def is_configured(self, name):
        """해당 채널 포트가 설정됐는지."""
        return bool(self.channels[name].port)

    def set_enabled(self, name, enabled):
        """해당 채널의 측정을 켜거나 끈다."""
        return self.channels[name].set_enabled(enabled)

    def snapshot(self, name):
        """해당 채널의 측정 스냅샷."""
        return self.channels[name].snapshot()

    def request_self_test(self, name):
        """IBIT 또는 명시적 진단용 자가진단 요청. 파장은 바꾸지 않는다."""
        return self.channels[name].request_self_test()

    def cbit_healthy(self, name):
        """해당 채널의 CBIT 건전성."""
        return self.channels[name].cbit_healthy()

    def stop(self):
        """모든 채널 정지를 요청한다."""
        for channel in self.channels.values():
            channel.stop()
