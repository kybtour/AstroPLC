"""미쓰비시 MX Component(ActUtlType COM 객체)를 통한 PLC 통신 계층.

- PLCController: 디바이스(M 비트, D 워드) 읽기/쓰기, DINT(2워드) 변환, 블록 읽기.
  비상정지·IBIT·종료준비 중에는 EMERGENCY_ON_COMMAND_ADDRESSES의 ON(=1) 쓰기를 거부한다.
- QueuedPLCController: UI용. COM 생성과 모든 호출을 전용 스레드 1개에서 순서대로 처리한다.
- PM101 파워미터 전원 명령 상태 추적(실제 전원 피드백이 아닌 '마지막 성공 명령' 기준).
"""

from __future__ import annotations

from concurrent.futures import Future
from queue import Queue
from threading import Event, RLock, Thread
from typing import Any

import pythoncom
import win32com.client


class PLCError(RuntimeError):
    """MX Component 연결 또는 디바이스 처리 실패."""


# ON/OFF 펄스 쓰기가 성공한 것이 현재 알 수 있는 최선의 전원 *명령* 상태다.
# 이 명령 비트는 실제 전원 피드백이 아니다. PBIT 점검, 메인 PLC 큐,
# SICD, IBIT가 함께 쓰는 작고 스레드 안전한 추적기로 유지한다.
# M 명령 펄스를 지속 출력 상태로 읽지 말 것.
_PM101_POWER_PULSES = {
    "M1645": ("powermeter589", True),
    "M1655": ("powermeter589", False),
    "M1665": ("powermeter1064", True),
    "M1675": ("powermeter1064", False),
}
_pm101_command_lock = RLock()
_pm101_command_revision = 0
_pm101_command_states: dict[str, bool] = {}


def snapshot_pm101_command_states() -> tuple[int, dict[str, bool]]:
    """완료된 PLC 쓰기 기준의 (리비전, 파워미터 전원 명령 상태)를 돌려준다. Tk 메인 스레드에서 주기적으로 불러도 안전하다."""
    with _pm101_command_lock:
        return _pm101_command_revision, dict(_pm101_command_states)


def reset_pm101_command_states() -> None:
    """새 EquipmentUI 세션을 시작할 때 이전 전원 표시가 남지 않게 초기화한다."""
    global _pm101_command_revision
    with _pm101_command_lock:
        _pm101_command_states.clear()
        _pm101_command_revision += 1


def confirm_pm101_power_off() -> None:
    """M201 비상정지 확인 응답은 두 파워미터 출력이 모두 꺼졌음을 뜻한다.

    다음 주기 UI 갱신 때 예전 ON 펄스가 다시 나타나지 않게 OFF로 기록한다.
    다음 ON 명령이 성공하면 버튼 표시가 다시 갱신된다.
    """
    global _pm101_command_revision
    with _pm101_command_lock:
        for name in ("powermeter589", "powermeter1064"):
            _pm101_command_states[name] = False
        _pm101_command_revision += 1


def _record_pm101_command(device: str, value: int) -> None:
    """PM101 전원 ON/OFF 펄스(M1645/M1655/M1665/M1675)에 1을 쓴 경우만 명령 상태로 기록한다. 0 쓰기(펄스 해제)와 실패한 쓰기는 무시한다."""
    global _pm101_command_revision
    if int(value) != 1:
        return
    command = _PM101_POWER_PULSES.get(str(device).upper())
    if command is None:
        return
    name, enabled = command
    with _pm101_command_lock:
        if _pm101_command_states.get(name) is enabled:
            return
        _pm101_command_states[name] = enabled
        _pm101_command_revision += 1


EMERGENCY_ON_COMMAND_ADDRESSES = frozenset(
    f"M{n}" for n in (*range(1005, 1500, 20), *range(1505, 1760, 20))
    if n != 1725  # 더 이상 사용하지 않는 칠러 POWER ON 주소 제외
) | frozenset(("M132", "M142", "M1805", "M1825"))


class PLCController:
    """MX Component 단일 연결. 모든 COM 호출은 이 객체를 만든 스레드에서 해야 한다.

    test_mode=True면 실제 PLC 없이 메모리 사전(_test_devices)으로 동작한다.
    """
    def __init__(
        self,
        logical_station_number: int = 0,
        test_mode: bool = False,
    ) -> None:
        self.logical_station_number = logical_station_number
        self.test_mode = test_mode
        self._plc: Any | None = None
        self._test_devices: dict[str, int] = {}
        self._lock = RLock()
        self._diagnostic_lock = RLock()
        # IBIT 설정값 왕복/복원 중 상태 스냅샷이 임시값을 읽지 않도록
        # 해당 짧은 트랜잭션에서만 공유하는 잠금. 일반 PLC 읽기는 막지 않는다.
        self._diagnostic_snapshot_lock = RLock()
        self._diagnostic_cancel = Event()
        self._emergency_command_inhibit = Event()
        self._ibit_command_inhibit = Event()
        self._powerdown_command_inhibit = Event()
        self._powerdown_generation = 0
        # CBIT 자체점검 중지 조건: 명령 유지가 아닌 실제 PBIT/IBIT 실행 구간.
        self._pbit_test_running = Event()
        self._ibit_test_running = Event()
        # 진단 전체 구간과, IBIT 뒤 새로운 완전한 상태 스냅샷이 나올 때까지 CBIT를 멈춘다.
        # PM101 전원 재투입 중의 일시값이나 만료된 센서 스냅샷을
        # 실제 고장으로 보고하지 않기 위함.
        self._cbit_resume_pending = Event()
        self._cbit_resume_generation = 0
        self._external_stop_pending = Event()
        self.log_block_changes = True
        self._last_block_reads: dict[
            tuple[str, int],
            tuple[int, ...],
        ] = {}
        # MX Component + pywin32 조합에 따라 ReadDeviceBlock2의 배열 출력이
        # 한 워드만 전달되기도 한다. 실제 장비에서 검증한 뒤에만 블록 읽기를 사용한다.
        # None=미확인, True=검증됨, False=이 연결에서는 개별 읽기 사용.
        self._native_block_read_supported: bool | None = None

    @property
    def is_connected(self) -> bool:
        """연결 상태(테스트 모드는 항상 True)."""
        return self.test_mode or self._plc is not None

    @staticmethod
    def _error_code(result: int) -> str:
        """MX Component 결과 코드를 16진 문자열로 바꾼다."""
        return f"0x{result & 0xFFFFFFFF:08X}"

    def connect(self) -> None:
        """ActUtlType COM 객체를 만들고 논리 국번으로 Open한다. 실패 시 PLCError."""
        with self._lock:
            if self.test_mode:
                print("[PLC TEST] 실제 PLC 연결을 생략합니다.")
                return

            if self.is_connected:
                return

            plc = None
            try:
                plc = win32com.client.Dispatch("ActUtlType.ActUtlType")
                plc.ActLogicalStationNumber = self.logical_station_number
                result = plc.Open()
            except Exception as error:
                if plc is not None:
                    try:
                        plc.Close()
                    except Exception:
                        pass
                raise PLCError(
                    f"PLC 연결 중 오류가 발생했습니다.\n{error}"
                ) from error

            if result != 0:
                try:
                    plc.Close()
                except Exception:
                    pass
                raise PLCError(
                    f"PLC 연결 실패: {self._error_code(result)}"
                )

            self._plc = plc
            self._last_block_reads.clear()
            self._native_block_read_supported = None

    def disconnect(self) -> None:
        """PLC 연결을 닫는다."""
        with self._lock:
            if self.test_mode:
                self._test_devices.clear()
                return

            if self._plc is None:
                return

            try:
                self._plc.Close()
            finally:
                self._plc = None
                self._last_block_reads.clear()
                self._native_block_read_supported = None

    def _require_connection(self) -> Any:
        """연결된 COM 객체를 돌려주고, 연결이 없으면 PLCError."""
        if self._plc is None:
            raise PLCError("PLC가 연결되어 있지 않습니다.")
        return self._plc

    @staticmethod
    def _signed_word(value: int) -> int:
        """정수를 Block2용 signed 16비트 값으로 바꾼다."""
        word = int(value) & 0xFFFF
        return word - 0x10000 if word >= 0x8000 else word

    @staticmethod
    def _consecutive_devices(
        start_device: str,
        count: int,
    ) -> list[str]:
        """D3000처럼 숫자로 끝나는 디바이스의 연속 주소를 만든다."""
        split_at = len(start_device)
        while split_at > 0 and start_device[split_at - 1].isdigit():
            split_at -= 1

        prefix = start_device[:split_at]
        number_text = start_device[split_at:]
        if not prefix or not number_text:
            raise ValueError(
                f"연속 주소로 변환할 수 없는 디바이스입니다: "
                f"{start_device}"
            )

        start_number = int(number_text)
        return [
            f"{prefix}{start_number + offset}"
            for offset in range(count)
        ]

    @staticmethod
    def _check_result(result: int, operation: str) -> None:
        """결과 코드가 0이 아니면 PLCError를 낸다."""
        if result != 0:
            raise PLCError(
                f"{operation} 실패: {PLCController._error_code(result)}"
            )

    def get_device(self, device: str) -> int:
        """디바이스 한 워드를 읽는다."""
        with self._lock:
            if self.test_mode:
                return self._test_devices.get(device, 0)

            plc = self._require_connection()
            try:
                result, value = plc.GetDevice(device)
            except Exception as error:
                raise PLCError(
                    f"{device} 읽기 중 오류가 발생했습니다.\n{error}"
                ) from error

            self._check_result(result, f"{device} GetDevice")
            return int(value)

    def set_device(self, device: str, value: int = 1) -> None:
        """디바이스 한 워드(또는 비트)를 쓴다.

        종료준비·IBIT·비상정지 중에는 EMERGENCY_ON_COMMAND_ADDRESSES 주소에 1을 쓰는 것을 막는다.
        쓰기가 성공하면 파워미터 전원 명령 상태를 갱신한다.
        """
        with self._lock:
            if (self._powerdown_command_inhibit.is_set() and int(value) == 1
                    and device.upper() in EMERGENCY_ON_COMMAND_ADDRESSES):
                raise PLCError(f"종료준비 중에는 ON/START 명령을 실행할 수 없습니다: {device}")
            ibit_inhibit = getattr(self, "_ibit_command_inhibit", None)
            if (ibit_inhibit is not None and ibit_inhibit.is_set() and int(value) == 1
                    and device.upper() in EMERGENCY_ON_COMMAND_ADDRESSES):
                raise PLCError(f"IBIT 중에는 일반 ON/START 명령을 실행할 수 없습니다: {device}")
            if (self._emergency_command_inhibit.is_set() and int(value) == 1
                    and device.upper() in EMERGENCY_ON_COMMAND_ADDRESSES):
                raise PLCError(f"비상정지 중에는 ON/START 명령을 실행할 수 없습니다: {device}")
            if self.test_mode:
                self._test_devices[device] = int(value)
                _record_pm101_command(device, value)
                print(f"[PLC TEST] {device} <- {int(value)}")
                return

            plc = self._require_connection()
            try:
                result = plc.SetDevice(device, int(value))
            except Exception as error:
                raise PLCError(
                    f"{device} 쓰기 중 오류가 발생했습니다.\n{error}"
                ) from error

            self._check_result(result, f"{device} SetDevice")
            _record_pm101_command(device, value)

    def execute_write_sequence(self, commands) -> None:
        """순서가 정해진 디바이스 쓰기 목록을 MX Component 소유 스레드에서 차례로 실행한다."""
        with self._lock:
            for device, value in commands:
                self.set_device(str(device), int(value))

    def read_device_sequence(self, devices) -> tuple[int, ...]:
        """튜닝 진행 플래그 한 쌍처럼 함께 봐야 하는 디바이스들을 COM 소유 스레드에서 연속으로 읽는다."""
        with self._lock:
            return tuple(self.get_device(str(device)) for device in devices)

    def _read_words_individually(self, start_device: str, count: int) -> list[int]:
        """연속 워드를 GetDevice로 하나씩 읽는다(가장 안전한 방식)."""
        return [
            self._signed_word(self.get_device(device))
            for device in self._consecutive_devices(start_device, count)
        ]

    def _try_native_block_read(self, start_device: str, count: int) -> list[int] | None:
        """지원되는 MX Component에서만 단일 COM 호출로 연속 WORD를 읽는다.

        잘못된 SAFEARRAY/첫 워드만 반환하는 COM 조합에서는 해당 연결의
        최적화를 끄며, 안전한 기존 GetDevice 읽기로 되돌아간다.
        """
        if self.test_mode or count < 2 or count > 64 or self._native_block_read_supported is False:
            return None

        plc = self._require_connection()
        try:
            output = win32com.client.VARIANT(
                pythoncom.VT_BYREF | pythoncom.VT_ARRAY | pythoncom.VT_I2,
                [0] * count,
            )
            response = plc.ReadDeviceBlock2(start_device, count, output)
        except Exception:
            # 실제 PLC에서 이 COM 시그니처를 받지 않는 경우가 있다.
            self._native_block_read_supported = False
            return None

        # COM 래퍼에 따라 HRESULT 외의 반환값으로 out 배열을 돌려준다.
        returned_words = None
        if isinstance(response, (tuple, list)) and len(response) == 2:
            code, returned_words = response
        else:
            code = response
        if not isinstance(code, int):
            self._native_block_read_supported = False
            return None
        self._check_result(code, f"{start_device} ReadDeviceBlock2")

        if returned_words is None:
            try:
                returned_words = output.value
            except Exception:
                self._native_block_read_supported = False
                return None
        if not isinstance(returned_words, (list, tuple)) or len(returned_words) != count:
            self._native_block_read_supported = False
            return None
        try:
            words = [self._signed_word(value) for value in returned_words]
        except (ValueError, TypeError):
            self._native_block_read_supported = False
            return None

        if self._native_block_read_supported is None:
            # 첫 성공 결과를 전체 워드 개별 읽기와 비교해 pywin32의
            # 1워드/비어 있는 배열 오류를 걸러 낸다. 검증은 연결당 한 번.
            actual = self._read_words_individually(start_device, count)
            if words != actual:
                self._native_block_read_supported = False
                return actual
            if not any(actual):
                # 전부 0일 때는 출력 배열이 실제로 채워졌는지 증명할 수 없다.
                return actual
            self._native_block_read_supported = True
        return words

    def read_device_block2(
        self,
        start_device: str,
        count: int,
    ) -> list[int]:
        """검증된 MX 블록 읽기를 사용하고, 불가능하면 개별 워드로 읽는다."""
        if count <= 0:
            raise ValueError("읽을 워드 수는 1 이상이어야 합니다.")

        with self._lock:
            values = self._try_native_block_read(start_device, count)
            if values is None:
                values = self._read_words_individually(start_device, count)
            cache_key = (start_device, count)
            current_values = tuple(values)
            if (
                self.log_block_changes
                and cache_key in self._last_block_reads
                and self._last_block_reads[cache_key] != current_values
            ):
                print(
                    f"PLC 값 변경: {start_device} ({count}워드) "
                    f"{list(self._last_block_reads[cache_key])} "
                    f"-> {values}"
                )
            self._last_block_reads[cache_key] = current_values
            return values

    def read_int32_block(self, start_device: str, count: int) -> list[int]:
        """연속된 DINT count개(2*count 워드)를 묶어서 읽는다."""
        if count <= 0:
            raise ValueError("읽을 DINT 수는 1 이상이어야 합니다.")
        words = self.read_device_block2(start_device, count * 2)
        result = []
        for index in range(0, len(words), 2):
            raw = ((words[index + 1] & 0xFFFF) << 16) | (words[index] & 0xFFFF)
            result.append(raw - 0x100000000 if raw & 0x80000000 else raw)
        return result

    def write_device_block2(
        self,
        start_device: str,
        values: list[int] | tuple[int, ...],
    ) -> None:
        """연속 워드를 SetDevice로 하나씩 쓴다.

        pywin32에서 MX Component의 WriteDeviceBlock2 배열 인수에
        VARIANT를 전달할 때 발생하는 형 변환 오류를 피한다.
        """
        words = [self._signed_word(value) for value in values]
        if not words:
            raise ValueError("쓸 워드값이 하나 이상 필요합니다.")

        with self._lock:
            devices = self._consecutive_devices(
                start_device,
                len(words),
            )
            for device, word in zip(devices, words):
                self.set_device(device, word)

    def read_int32(self, start_device: str) -> int:
        """연속된 2워드를 signed 32비트 정수 하나로 읽는다."""
        return self.read_int32_block(start_device, 1)[0]

    def write_int32(self, start_device: str, value: int) -> None:
        """signed 32비트 정수를 하위·상위 2워드로 나눠 쓴다.

        주의: 두 워드를 따로 쓰므로 PLC가 그 사이에 읽으면 반쪽만 바뀐 값을 볼 수 있다.
        """
        if not -0x80000000 <= int(value) <= 0x7FFFFFFF:
            raise ValueError("32비트 정수 범위를 벗어났습니다.")

        raw_value = int(value) & 0xFFFFFFFF
        self.write_device_block2(
            start_device,
            (
                raw_value & 0xFFFF,
                (raw_value >> 16) & 0xFFFF,
            ),
        )


class QueuedPLCController(PLCController):
    """UI용 연결. COM 생성/모든 호출/해제를 한 전용 스레드에 한정한다."""

    def __init__(self, logical_station_number=0, test_mode=False):
        super().__init__(logical_station_number, test_mode)
        self._requests = Queue()
        self._request_lock = RLock()
        self._owner_thread = None
        self._connected = Event()
        self._closing = False
        self._shutdown_future = None
        self.shutdown_outputs_stopped = Event()
        self.shutdown_phase = ""

    @property
    def is_connected(self):
        """전용 스레드의 연결 성공 여부."""
        return self.test_mode or self._connected.is_set()

    def _start_owner(self):
        """전용 PLC 스레드가 없거나 죽었으면 새로 시작한다."""
        if self._owner_thread is None or not self._owner_thread.is_alive():
            self._owner_thread = Thread(target=self._run_owner,
                                        name="PLC-Commands", daemon=True)
            self._owner_thread.start()

    def _invoke(self, method, *args):
        """요청을 큐에 넣고 결과가 나올 때까지 기다린다(UI 스레드에서는 쓰지 말 것)."""
        return self.submit(method, *args).result()

    def submit(self, method, *args, guard=None):
        """작업을 큐에 넣고 바로 Future를 돌려준다. GUI/OCE 스레드는 여기서 기다리면 안 된다.

        비상 관련 ON 명령은 큐에 들어간 뒤 실행 직전에 가드(종료준비 세대 확인 등)를 다시 검사한다.
        """
        with self._request_lock:
            if self._closing:
                raise PLCError("프로그램 종료 중에는 새 PLC 명령을 실행할 수 없습니다.")
            result = Future()
            if (method == "set_device" and len(args) >= 2 and int(args[1]) == 1
                    and str(args[0]).upper() in EMERGENCY_ON_COMMAND_ADDRESSES):
                if self._powerdown_command_inhibit.is_set():
                    result.set_exception(PLCError("종료준비 중에는 ON/START 명령을 실행할 수 없습니다."))
                    return result
                generation = self._powerdown_generation
                original_guard = guard
                guard = lambda: (generation == self._powerdown_generation
                                 and not self._powerdown_command_inhibit.is_set()
                                 and (original_guard is None or original_guard()))
            result.plc_guard = guard
            self._requests.put((method, args, result))
            self._start_owner()
        return result

    def _run_owner(self):
        """전용 PLC 스레드 본체: COM 초기화, 내부 PLCController 생성, 큐 요청을 순서대로 실행한다."""
        plc = None
        initialized = False
        try:
            pythoncom.CoInitialize()
            initialized = True
            plc = PLCController(self.logical_station_number, self.test_mode)
            plc._test_devices = self._test_devices
            plc._diagnostic_cancel = self._diagnostic_cancel
            plc._emergency_command_inhibit = self._emergency_command_inhibit
            plc._ibit_command_inhibit = self._ibit_command_inhibit
            plc._powerdown_command_inhibit = self._powerdown_command_inhibit
            while True:
                method, args, result = self._requests.get()
                try:
                    if method == "shutdown":
                        self._perform_shutdown(plc, *args)
                        self._connected.clear()
                        result.set_result(None)
                        return
                    guard = getattr(result, "plc_guard", None)
                    if guard is not None and not guard():
                        raise PLCError("정지 요청으로 대기 중 ON/START 명령을 취소했습니다.")
                    value = getattr(plc, method)(*args)
                except Exception as error:
                    if method == "shutdown" or not plc.is_connected:
                        self._connected.clear()
                    else:
                        self._connected.set()
                    result.set_exception(error)
                    if method == "shutdown":
                        return
                else:
                    if plc.is_connected:
                        self._connected.set()
                    else:
                        self._connected.clear()
                    result.set_result(value)
        except Exception as error:
            # COM 초기화 자체의 실패도 요청자에게 전달한다.
            with self._request_lock:
                self._closing = True
                while not self._requests.empty():
                    _, _, result = self._requests.get_nowait()
                    result.set_exception(error)
        finally:
            self._connected.clear()
            if initialized:
                pythoncom.CoUninitialize()

    def shutdown_async(self, off_devices=(), *, allow_connect=True):
        """종료 요청만 등록한다. 호출 스레드에서는 I/O나 join을 하지 않는다."""
        with self._request_lock:
            if self._shutdown_future is not None and not self._shutdown_future.done():
                return self._shutdown_future
            self._closing = True
            self.shutdown_outputs_stopped.clear()
            self.shutdown_phase = "queued"
            self._shutdown_future = Future()
            self._requests.put(("shutdown", (tuple(dict.fromkeys(off_devices)), allow_connect),
                                self._shutdown_future))
            self._start_owner()
            return self._shutdown_future

    def _perform_shutdown(self, plc, off_devices, allow_connect=True):
        """종료 작업: 출력 전체 OFF(acm_side.turn_off_outputs) 후 연결 해제. OFF 실패 주소가 있으면 PLCError."""
        def phase(name):
            self.shutdown_phase = name
            # 종료 로그 파일은 쓰지 않고 CMD 진단 출력만 남긴다.
            print(f"[종료] {name}", flush=True)

        errors = []
        try:
            phase("stop_outputs")
            if off_devices and not plc.is_connected:
                if not allow_connect:
                    raise PLCError("PLC 통신이 끊겨 전체 OFF를 수행할 수 없습니다.")
                plc.connect()
            # OCE PowerDown과 동일한 공통 정지 루틴 사용.
            # 파워미터 ON 명령 해제 후 OFF를 쓰며, 한 주소가 실패해도
            # 나머지 모든 주소는 계속 시도한다.
            # 순환 import 방지: COM 소유 스레드의 종료 작업에서만 가져온다.
            from acm_side import turn_off_outputs
            failed_addresses = turn_off_outputs(plc, off_devices)
            errors.extend(f"{device}: 전체 OFF 명령 실패" for device in failed_addresses)
            if not errors:
                self.shutdown_outputs_stopped.set()
            else:
                phase("stop_failed: " + "; ".join(errors))
        finally:
            # Open/SetDevice가 실패해도 생성된 연결은 같은 소유 스레드에서 해제.
            phase("disconnect")
            try:
                plc.disconnect()
            except Exception as error:
                phase(f"disconnect_error: {error}")
            phase("finished")
        if errors:
            raise PLCError("\n".join(errors))

    def connect(self):
        """전용 스레드에서 연결하고 완료까지 기다린다."""
        return self._invoke("connect")

    def disconnect(self):
        """전용 스레드에서 연결을 끊고 완료까지 기다린다."""
        return self._invoke("disconnect")

    def get_device(self, device):
        """전용 스레드에서 한 워드를 읽는다."""
        return self._invoke("get_device", device)

    def set_device(self, device, value=1):
        """전용 스레드에서 한 워드를 쓴다."""
        return self._invoke("set_device", device, value)

    def read_device_block2(self, start_device, count):
        """전용 스레드에서 연속 워드를 읽는다."""
        return self._invoke("read_device_block2", start_device, count)

    def write_device_block2(self, start_device, values):
        """전용 스레드에서 연속 워드를 쓴다."""
        return self._invoke("write_device_block2", start_device, values)

    def read_int32(self, start_device):
        """전용 스레드에서 DINT 하나를 읽는다."""
        return self._invoke("read_int32", start_device)

    def read_int32_block(self, start_device, count):
        """전용 스레드에서 DINT 여러 개를 읽는다."""
        return self._invoke("read_int32_block", start_device, count)

    def write_int32(self, start_device, value):
        """전용 스레드에서 DINT 하나를 쓴다."""
        return self._invoke("write_int32", start_device, value)
