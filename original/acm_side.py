import math
import socket
import struct
import threading
import time
import pythoncom
from collections.abc import Callable
from concurrent.futures import Future
from queue import Queue
from runtime_optimization import PacketConsoleLogger

from Plc_control import PLCController
from plc_checker import PlcChecker
from sicd_packet import (
    HEADER_FMT,
    HEADER_SIZE,
    ENDIAN,
    ACM_TO_OCE_FMT,
    OCE_TO_ACM_SIZE,
    ACM_TO_OCE_SIZE,
    SicdPacketError,
    pack_acm_to_oce,
    unpack_oce_to_acm,
)


# ============================================================
# Network 설정
# ============================================================

# ACM PC가 OCE 명령을 받을 포트
ACM_BIND_IP = "0.0.0.0"
ACM_RX_PORT = 24000

# ACM PC가 상태를 보낼 OCE IP/Port
# 실제 OCE 장비 IP와 OCE 수신 포트로 변경
OCE_IP = "10.11.20.10"
OCE_RX_PORT = 14000

# True:
#   OCE가 보낸 UDP sender 주소로 그대로 회신
# False:
#   위의 OCE_IP, OCE_RX_PORT로 송신
USE_RX_SENDER_AS_TX_TARGET = False

# ACM -> OCE 상태 송신 주기
SEND_HZ = 30
SEND_PERIOD_SEC = 1.0 / SEND_HZ

# PLC 정상/불량 bit 의미
# True:
#   PLC 1 = 정상, PLC 0 = 불량
# False:
#   PLC 0 = 정상, PLC 1 = 불량
PLC_ONE_MEANS_OK = True

# 첫 패킷은 즉시 출력하고, 이후 각 방향 30패킷마다 출력한다.
# 1로 바꾸면 해당 방향의 모든 패킷을 출력한다.
# Keep the existing detailed log sampling: first packet, then every 30th
# packet for each RX/TX direction. Only console formatting is offloaded.
LOG_EVERY_N_RX = 30
LOG_EVERY_N_TX = 30


# 체계운용모드
SYSTEM_MODE_STANDBY = 0x00
SYSTEM_MODE_LASER = 0x01
SYSTEM_MODE_SELF_TEST = 0x02
SYSTEM_MODE_ALIGNMENT = 0x03
SYSTEM_MODE_EMERGENCY_STOP = 0x04
SYSTEM_MODE_SHUTDOWN_READY = 0x05
VALID_SYSTEM_MODES = {
    SYSTEM_MODE_STANDBY,
    SYSTEM_MODE_LASER,
    SYSTEM_MODE_SELF_TEST,
    SYSTEM_MODE_ALIGNMENT,
    SYSTEM_MODE_EMERGENCY_STOP,
    SYSTEM_MODE_SHUTDOWN_READY,
}

# X 버튼 종료 / OCE 0x05 PowerDown 공통 OFF 로직
# 장비 비트에 OFF=1 명령을 쓰고, 실패해도 모든 OFF를 시도한다.
# 사용하지 않는 칠러 전원 OFF를 제외한 전체 출력 OFF 주소를 포함한다.
# 히터/레이저/FOG/열선/밸브/파워미터를 먼저 차단하고,
# FAN 16개를 정지한 뒤 공용 칠러 RUN STOP을 보낸다.
ACM_OFF_M_ADDRESSES = (
    "M1015", "M1035",  # 히터 AMC/BMC STOP
    "M1495", "M1515",  # 레이저 1064/589 OFF
    "M1695", "M1715",  # 열선 1/2 OFF
    *(f"M{address}" for address in range(1375, 1480, 20)),  # FOG/수증기 FAN OFF 6개
    "M1535", "M1555", "M1595", "M1615",  # 밸브 IN/OUT OFF
    "M1655", "M1675",  # 파워미터 OFF
    *(f"M{address}" for address in range(1055, 1360, 20)),  # 히터/쿨러 FAN 16개 OFF
    "M1755",  # 공용 칠러 RUN STOP (전원 ON/OFF 미사용)
)

# 파워미터는 OFF 명령을 보내기 전에 남아 있는 ON 명령 비트를 해제한다.
_POWER_METER_ON_CLEAR = {"M1655": "M1645", "M1675": "M1665"}

# UI-created manager shared with OCE optical command handling.
_pm101_manager = None


def register_pm101_manager(manager):
    global _pm101_manager
    _pm101_manager = manager


def _notify_pm101_from_plc_address(address, enabled):
    manager = _pm101_manager
    if manager is None:
        return
    for name, on, off in (("laser589", "M1645", "M1655"),
                          ("laser1064", "M1665", "M1675")):
        if address == (on if enabled else off) and manager.is_configured(name):
            manager.set_enabled(name, enabled)


def turn_off_outputs(plc, addresses=ACM_OFF_M_ADDRESSES):
    """OFF 명령들을 모두 시도하고, 하나라도 실패한 OFF 주소의 목록을 반환한다.

    PLC 상태 피드백 검사는 별개이다. 이 함수는 SetDevice 호출 성공만 검증한다.
    """
    failures = []
    for address in dict.fromkeys(addresses):
        failed = False
        on_address = _POWER_METER_ON_CLEAR.get(address)
        if on_address:
            try:
                plc.set_device(on_address, 0)
            except Exception as exc:
                failed = True
                print(f"[전체 OFF] ON 명령 해제 실패: {on_address}: {exc}", flush=True)
        try:
            plc.set_device(address, 1)
            _notify_pm101_from_plc_address(address, False)
        except Exception as exc:
            failed = True
            print(f"[전체 OFF] OFF 명령 실패: {address}: {exc}", flush=True)
        if failed:
            failures.append(address)
    return failures


# IBIT 사전 정지: 밸브 4개 제외, 공용 칠러 STOP 포함.
IBIT_OFF_M_ADDRESSES = tuple(
    address for address in ACM_OFF_M_ADDRESSES
    if address not in ("M1535", "M1555", "M1595", "M1615", "M1655", "M1675")
)

# PLC ladder resets command pulses to 0. Pre-stop only writes STOP/OFF=1.
# Zero-based IBIT indices; chiller RUN STOP failure fails cooler/summary.
IBIT_STOP_FAILURE_ITEMS = {
    "M1015": (5,), "M1035": (5,), "M1755": (6,),
    **{f"M{n}": (4,) for n in range(1055, 1360, 20)},
    **{f"M{n}": (10,) for n in (1375, 1395, 1415)},
    **{f"M{n}": (10, 12) for n in (1435, 1455, 1475)},
    "M1495": (8,), "M1515": (8,),
    "M1695": (12,), "M1715": (12,),
}


# PLC 백그라운드 작업: 기존 plc_jobs.py에서 동작 변경 없이 통합.
class SerialPLCJobs:
    def __init__(self, name):
        self.queue = Queue()
        self.closed = False
        self.thread = threading.Thread(target=self._run, name=name, daemon=True)
        self.thread.start()
    def submit(self, function):
        result = Future()
        if self.closed:
            result.cancel()
        else:
            self.queue.put((function, result))
        return result
    def _run(self):
        while True:
            item = self.queue.get()
            if item is None: return
            function, result = item
            if not result.set_running_or_notify_cancel(): continue
            try: value = function()
            except BaseException as exc: result.set_exception(exc)
            else: result.set_result(value)
    def close(self):
        self.closed = True
        self.queue.put(None)


class _GuardedPLC:
    def __init__(self, source, valid): self.source, self.valid = source, valid
    def set_device(self, address, value):
        from Plc_control import EMERGENCY_ON_COMMAND_ADDRESSES
        guard = None
        if value == 1 and address.upper() in EMERGENCY_ON_COMMAND_ADDRESSES:
            guard = self.valid
        return self.source.submit('set_device', address, value, guard=guard).result()


class AsyncOpticalOutputs:
    def __init__(self, source, controller_class):
        self.source = source
        self.lock = threading.RLock()
        self.worker = SerialPLCJobs('ACM-Optical-Outputs')
        self.version = 0
        self.desired = None
        self.acknowledged = None
        self.pending_version = None
        self.reset_needed = False
        self.closed = False
        self._states = {}
        self._active_version = 0
        self.controller = controller_class(_GuardedPLC(source, self._valid))
    def _valid(self):
        with self.lock:
            busy = getattr(self.source, '_external_stop_pending', None)
            return (not self.closed and self._active_version == self.version
                    and not (busy is not None and busy.is_set()))
    @property
    def states(self):
        with self.lock: return dict(self._states)
    def notification_snapshot(self):
        with self.lock:
            return (tuple(sorted(self._states.items())), self.acknowledged,
                    self.pending_version is not None)
    def applied_for(self, state, wavelength):
        with self.lock: return self.acknowledged == self.controller._key(state, wavelength)
    def invalidate(self):
        with self.lock:
            self.version += 1
            self.desired = None
            self.acknowledged = None
            self.pending_version = None
            self._states = {}
            self.reset_needed = True
    def apply(self, state, wavelength):
        key = self.controller._key(state, wavelength)
        with self.lock:
            if key != self.desired:
                self.version += 1
                self.desired = key
                self.acknowledged = None
            version = self.version
            if self.acknowledged == key: return True
            if self.pending_version == version: return False
            self.pending_version = version
        def execute():
            with self.lock:
                if version != self.version or self.closed: return None
                self._active_version = version
                if self.reset_needed:
                    self.controller.invalidate()
                    self.reset_needed = False
            success = self.controller.apply(state, wavelength)
            with self.lock:
                if version == self.version:
                    self._states = dict(self.controller.states)
                    self.acknowledged = key if success else None
                    self.pending_version = None
            return success
        self.worker.submit(execute)
        return False
    def close(self):
        with self.lock:
            self.closed = True
            self.version += 1
        self.worker.close()


def stop_modules_for_ibit(plc):
    """양 모듈 STOP/OFF=1을 모두 시도하고 실패 주소를 반환한다."""
    failed = []
    for off_address in IBIT_OFF_M_ADDRESSES:
        try:
            plc.set_device(off_address, 1)
            _notify_pm101_from_plc_address(off_address, False)
        except Exception as exc:
            failed.append(off_address)
            print("IBIT pre-stop failed:", off_address, exc)
    return failed


def merge_ibit_stop_failures(result, failed_addresses):
    """진단 결과에 사전 정지 실패를 누적한다. 정상 재검사로 지우지 않는다."""
    result = list(result)
    for address in failed_addresses:
        for index in IBIT_STOP_FAILURE_ITEMS[address]:
            result[index] = 1
    # 하위 불량은 모듈 종합 항목에도 반영하고 기존 불량은 보존한다.
    if any(result[4:8]):
        result[0] = 1
    if any(result[8:13]):
        result[1] = 1
    return result


# ============================================================
# 수증기/에어로졸 공급 상태
# ============================================================

class AerosolRunState:
    IDLE = 0x00
    DYNAMIC = 0x01
    READY = 0x02
    STATIC = 0x03

    def __init__(self):
        self.state = self.IDLE
        self._last_feedback_percent = 0
        self.held_transmittance_percent = None
        self._active_request = None  # (wavelength, target) received from OCE

    @staticmethod
    def _to_icd_percent(value):
        """Match the 1%-resolution UINT8 field sent to OCE."""
        try:
            return max(0, min(100, int(round(float(value)))))
        except (TypeError, ValueError, OverflowError):
            return 0

    def update(self, cmd, latest_ui_percent, *, feedback_ready=False):
        """Latch READY after successful initial feedback stability.

        Once READY for an OCE request, a later out-of-band sample must not
        change state to DYNAMIC. Only OCE stop, firing, wavelength or target
        changes initiate transitions; in READY the feedback PID still runs.
        External firing pauses PID and disables BOTH measuring lasers,
        keeping power meters available for BIT.
        """
        active = cmd["aerosol_cmd"] == 0x01
        firing = (cmd["high_power_laser_state"] == 0x01 or
                  cmd["sodium_laser_state"] == 0x01)
        ui_percent = self._to_icd_percent(latest_ui_percent)

        if not active:
            self.state = self.IDLE
            self.held_transmittance_percent = None
            self._active_request = None
            return self.state

        request = (cmd.get("wavelength"), cmd.get("transmittance_cmd"))
        request_changed = request != self._active_request
        if request_changed:
            # A new OCE wavelength/target is a fresh command. An old READY
            # result must not carry across to a different request.
            self._active_request = request
            self.state = self.DYNAMIC
        if self.state == self.IDLE:
            self._last_feedback_percent = ui_percent
        if firing:
            if self.state != self.STATIC:
                self.held_transmittance_percent = self._last_feedback_percent
            self.state = self.STATIC
            return self.state

        self.held_transmittance_percent = None
        self._last_feedback_percent = ui_percent
        if self.state == self.STATIC or request_changed:
            self.state = self.DYNAMIC
        elif feedback_ready:
            self.state = self.READY
        # Otherwise retain READY for this OCE request; feedback error is not
        # a command to return to DYNAMIC.
        return self.state


def _feedback_ready_for_command(cmd, ui_state):
    """Reject stale feedback-ready flags after OCE changes target/wavelength."""
    expected_laser = {0x00: "laser1064", 0x01: "laser589"}.get(cmd.get("wavelength"))
    return bool(
        expected_laser is not None
        and ui_state.get("vapor_feedback_ready") is True
        and ui_state.get("vapor_feedback_laser") == expected_laser
        and ui_state.get("vapor_feedback_target") == cmd.get("transmittance_cmd")
    )


class AerosolOpticalOutputs:
    """SICD DYNAMIC auto-powers its selected measuring laser and meter.

    Normal manual UI ON/OFF remains independent of either PID button. SICD
    DYNAMIC/READY will switch ON its requested wavelength without switching
    OFF the other manually powered wavelength. External firing (STATIC) or
    remote STOP (IDLE) switch OFF the measuring LASERS only, leaving both
    power meters running for BIT/CBIT monitoring. Explicit UI OFF, emergency,
    and PowerDown still control the meter supply. States record successful
    PLC commands, not readback.
    """

    DEVICES = {
        "laser589": ("M1505", "M1515"),
        "laser1064": ("M1485", "M1495"),
        "powermeter589": ("M1645", "M1655"),
        "powermeter1064": ("M1665", "M1675"),
    }

    def __init__(self, plc):
        self.plc = plc
        self.states = {}
        self._applied_key = None

    def invalidate(self):
        # Emergency/IBIT/PowerDown own their stop commands and must not be
        # followed by a cached optical ON decision.
        self._applied_key = None
        self.states = {}

    @staticmethod
    def _key(state, wavelength):
        # READY is a no-write continuation of DYNAMIC. A new DYNAMIC after
        # external firing has a different key and automatically restarts optics.
        measuring = state in (AerosolRunState.DYNAMIC, AerosolRunState.READY)
        # Distinguish IDLE and STATIC: manual UI might have enabled optics
        # while idle, so entering external firing must issue new OFF commands.
        return ("measuring", wavelength) if measuring else (state, None)

    def applied_for(self, state, wavelength):
        return self._applied_key == self._key(state, wavelength)

    def _write(self, name, enabled):
        on, off = self.DEVICES[name]
        self.states.pop(name, None)
        # Clear the opposing command before either ON or OFF.
        try:
            self.plc.set_device(off if enabled else on, 0)
        except Exception:
            if not enabled:
                # Still attempt the OFF pulse when clearing ON failed.
                self.plc.set_device(off, 1)
            raise
        self.plc.set_device(on if enabled else off, 1)
        if name in ("powermeter589", "powermeter1064"):
            _notify_pm101_from_plc_address(on if enabled else off, enabled)
        self.states[name] = enabled

    def _off_lasers(self):
        # Do not remove PM101 supply on STATIC/IDLE: CBIT needs live meters.
        success = True
        for name in ("laser589", "laser1064"):
            try:
                self._write(name, False)
            except Exception as exc:
                success = False
                print("Aerosol measuring laser OFF failed:", name, exc)
        return success

    def apply(self, state, wavelength):
        if self.applied_for(state, wavelength):
            return True
        self._applied_key = None
        self.states = {}  # report only outputs actually commanded in this step
        if state in (AerosolRunState.DYNAMIC, AerosolRunState.READY):
            suffix = {0x00: "1064", 0x01: "589"}.get(wavelength)
            if suffix is None:
                return False
            try:
                # Power meter first, then measuring laser. Do not interfere
                # with the other wavelength's manual UI power state.
                self._write("powermeter" + suffix, True)
                self._write("laser" + suffix, True)
            except Exception as exc:
                print("Aerosol optical ON failed:", exc)
                # Stop only the requested laser on failure. Meter power stays
                # ON for the continuous BIT health check, even on PID failure.
                try:
                    self._write("laser" + suffix, False)
                except Exception as off_exc:
                    print("Aerosol laser rollback OFF failed:", off_exc)
                return False
        elif state in (AerosolRunState.STATIC, AerosolRunState.IDLE):
            # External firing or remote STOP: measuring LASERS OFF only.
            # Failed laser OFF commands are retried on the next OCE packet.
            if not self._off_lasers():
                return False
        else:
            return False
        self._applied_key = self._key(state, wavelength)
        return True


# ============================================================
# 비상정지 M101=1 명령 및 M201=1 완료 확인
# ============================================================

EMERGENCY_COMMAND_ADDRESS = "M101"
EMERGENCY_STATUS_ADDRESS = "M201"
EMERGENCY_POLL_SECONDS = 0.1


class EmergencyStopState:
    def __init__(self, source_plc, stop_event):
        self._source = source_plc
        self._stop = stop_event
        self._lock = threading.Lock()
        self._active = False
        self._requested = False
        self._done = False
        self._started = False
        self._generation = 0
        self._popup_generation = 0
        self._worker = None
        self.last_values = {}
        self.last_error = ""

    def handle_command(self, cmd):
        requested = cmd["system_mode"] == 0x04
        with self._lock:
            if requested and not self._requested and (not self._active or self._done):
                self._generation += 1
                self._active = True
                self._done = False
                self._started = False
                self.last_values = {}
                self.last_error = ""
            elif not requested and self._done:
                self._active = False
            # 완료 확인 후에는 OCE 비상정지 모드 여부만으로 START를 차단한다.
            self._requested = requested
            self._sync_inhibit_locked()

    def _sync_inhibit_locked(self):
        inhibit = getattr(self._source, "_emergency_command_inhibit", None)
        if inhibit is not None:
            blocked = self._requested or (self._active and not self._done)
            inhibit.set() if blocked else inhibit.clear()

    def blocks_commands(self):
        with self._lock:
            return self._requested or (self._active and not self._done)

    def status_for_tx(self):
        with self._lock:
            return 0x01 if self._active and not self._done else 0x00

    def notification_snapshot(self):
        """A successful M101 write is a persistent UI event, not a mode flag."""
        with self._lock:
            return (self._requested or (self._active and not self._done),
                    self._popup_generation, self._active and not self._done)

    def output_off_confirmed(self):
        """Only M201=1 can authorize showing emergency-stopped outputs as OFF."""
        with self._lock:
            return bool(self._done and self._generation > 0
                        and self._popup_generation == self._generation)

    def release(self, generation):
        # Serialize a local release against a newly arriving emergency request.
        # The OCE mode interlock remains in effect until mode 0x04 is exited.
        with self._lock:
            if generation != self._generation or not self._done:
                raise RuntimeError("비상정지 완료 확인 후 해제할 수 있습니다.")
            self._source.set_device(EMERGENCY_COMMAND_ADDRESS, 0)

    def on_status_sent(self, sent_status):
        """Called only after sendto succeeds: M101 cannot precede first 0x01 TX."""
        with self._lock:
            if (sent_status != 0x01 or not self._active or self._started
                    or self._done or self._stop.is_set()):
                return
            self._started = True
            generation = self._generation
            worker = threading.Thread(target=self._run, args=(generation,),
                                      name="ACM-Emergency-Stop", daemon=True)
            self._worker = worker
        worker.start()

    def _is_active(self, generation):
        with self._lock:
            return (not self._stop.is_set() and self._active
                    and self._generation == generation and not self._done)

    def _run(self, generation):
        # A dedicated COM connection must be created/closed in this same worker.
        plc = None
        com_initialized = False
        command_written = False
        try:
            if self._source.test_mode:
                with self._lock:
                    self.last_error = "PLC 미연결 시험 모드: 실제 M201 완료 상태를 확인할 수 없습니다."
                print("[EMG]", self.last_error)
                return  # Test values must not acknowledge physical stop.
            pythoncom.CoInitialize()
            com_initialized = True
            plc = PLCController(self._source.logical_station_number, test_mode=False)
            while self._is_active(generation):
                try:
                    if not plc.is_connected:
                        plc.connect()
                        command_written = False
                    if not self._is_active(generation):
                        break
                    if not command_written:
                        plc.set_device(EMERGENCY_COMMAND_ADDRESS, 1)
                        command_written = True
                        with self._lock:
                            self._popup_generation = generation
                        print("[EMG] M101=1 비상정지 명령 기록")
                    value = int(plc.get_device(EMERGENCY_STATUS_ADDRESS))
                    with self._lock:
                        if self._generation != generation or not self._active:
                            return
                        self.last_values = {EMERGENCY_STATUS_ADDRESS: value}
                        self.last_error = ""
                        if value == 1:
                            self._done = True
                            self._sync_inhibit_locked()
                            print("[EMG] M201=1 확인: 비상정지 완료")
                            return
                except Exception as error:
                    with self._lock:
                        if self._generation != generation or not self._active:
                            return
                        if str(error) != self.last_error:
                            print("[EMG] M101 출력 또는 M201 확인 실패, 명령 차단 유지:", error)
                        self.last_error = str(error)
                        self.last_values = {}
                    command_written = False
                    try:
                        plc.disconnect()
                    except Exception:
                        pass
                self._stop.wait(EMERGENCY_POLL_SECONDS)
        except Exception as error:
            with self._lock:
                if self._generation == generation:
                    self.last_error = str(error)
            print("[EMG] 작업 오류, 수행 중 유지:", error)
        finally:
            if plc is not None:
                try:
                    plc.disconnect()
                except Exception as error:
                    print("[EMG] PLC 연결 해제 오류:", error)
            if com_initialized:
                pythoncom.CoUninitialize()


def turn_off_all_outputs(plc: PLCController) -> list[str]:
    """OCE 종료준비: UI X 종료와 동일한 36개 OFF 주소를 기록한다."""
    return turn_off_outputs(plc, ACM_OFF_M_ADDRESSES)


class _CombinedCancelEvent:
    """여러 취소 Event 중 하나라도 설정되면 취소로 동작한다."""

    def __init__(self, *events: threading.Event) -> None:
        self._events = events

    def is_set(self) -> bool:
        return any(event.is_set() for event in self._events)

    def wait(self, timeout: float | None = None) -> bool:
        deadline = None if timeout is None else time.monotonic() + max(0.0, timeout)
        while not self.is_set():
            if deadline is None:
                remaining = 0.05
            else:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                remaining = min(0.05, remaining)
            # IBIT 명령 해제용 Event를 기다리면서 전역 취소도 50 ms마다 확인한다.
            self._events[-1].wait(remaining)
        return self.is_set()


class IbitState:
    """OCE 자체점검 명령의 1회 실행과 결과 유지를 관리한다.

    ICD 결과: 0=양호, 1=불량.
    검사 진행(0x01) 중에는 직전에 확정된 IBIT 16개 결과를 유지한다.
    검사 완료(0x02) 시 새로운 16개 검사 결과와 진행상태를 함께 갱신한다.
    최초 검사 전에는 이전 결과가 없으므로 초기값 [0] * 16을 유지한다.
    """

    _RESERVED_INDICES = (2, 3, 13, 14, 15)

    @classmethod
    def _unverified_result(cls) -> list[int]:
        """ICD 규칙을 지키는 미확정 결과: 미검증 사용 항목은 PASS 아님."""
        values = [1] * 16
        for index in cls._RESERVED_INDICES:
            values[index] = 0
        return values

    @classmethod
    def _normalize_completed_result(cls, values) -> list[int]:
        """잘못된 검사 결과를 정상으로 송신하지 않는다."""
        if not isinstance(values, (list, tuple)) or len(values) != 16:
            raise ValueError("IBIT 검사 결과는 16개 항목이어야 합니다")
        verified = []
        for index, value in enumerate(values):
            if type(value) is not int or value not in (0, 1):
                raise ValueError(f"IBIT[{index}] 결과가 0/1이 아닙니다: {value!r}")
            verified.append(value)
        for index in cls._RESERVED_INDICES:
            verified[index] = 0
        # Summary fields must never PASS if their subcomponents have a FAIL.
        if any(verified[4:8]):
            verified[0] = 1
        if any(verified[8:13]):
            verified[1] = 1
        return verified

    NOT_RUN = 0x00
    RUNNING = 0x01
    COMPLETE = 0x02

    def __init__(self) -> None:
        self.progress = self.NOT_RUN
        self.result = [0] * 16
        self._command_active = False
        self._request_level = False  # OCE IBIT 명령은 1 펄스 후 0이 될 수 있다.
        self._generation = 0
        self._lock = threading.Lock()
        self._run_cancel = None
        # 취소 후 이전 작업이 아직 종료 중이면 CBIT를 계속 중지한다.
        self._running_tests: set[int] = set()

    def handle_command(self, cmd: dict, plc_checker: PlcChecker) -> None:
        in_self_test = cmd["system_mode"] == SYSTEM_MODE_SELF_TEST
        request_level = in_self_test and cmd["ibit_cmd"] == 0x01

        with self._lock:
            # 1->0 펄스 해제는 취소가 아니다. 자체점검 모드를 벗어날 때만
            # 취소한다. 그래야 검사 중 OCE 명령 펄스가 끝나도 결과가 확정된다.
            start_new_test = (
                request_level and not self._request_level
                and self.progress != self.RUNNING
            )
            if start_new_test:
                if self._run_cancel is not None:
                    self._run_cancel.set()
                run_cancel = threading.Event()
                self._run_cancel = run_cancel
                self._generation += 1
                generation = self._generation
                self.progress = self.RUNNING
                self._command_active = True
                # 검사 중에는 이전에 확정한 결과를 바꾸지 않는다.
                # 신규 결과와 COMPLETE 상태는 _run_test()에서 한 번에 갱신한다.
                print("[IBIT] 검사 진행 중: 직전 확정 결과 유지 (진행상태=0x01):",
                      self.result, flush=True)
                self._running_tests.add(generation)
                # Hold the previous confirmed CBIT result for the entire
                # IBIT AND until fresh fast/slow status reads follow it.
                resume_pending = getattr(plc_checker.plc, "_cbit_resume_pending", None)
                if resume_pending is not None:
                    # A second IBIT can start before the first post-IBIT
                    # snapshot finishes; distinguish each diagnostic cycle.
                    plc_checker.plc._cbit_resume_generation = (
                        getattr(plc_checker.plc, "_cbit_resume_generation", 0) + 1
                    )
                    resume_pending.set()
                print("[CBIT] IBIT 시작: CBIT 검사 일시중지, 직전 결과 유지", flush=True)
                cbit_pause = getattr(plc_checker.plc, "_ibit_test_running", None)
                if cbit_pause is not None:
                    cbit_pause.set()
            elif not in_self_test:
                # 모드 변경 / 비상정지 / 종료준비에서만 실행 중 검사를 취소.
                if self._run_cancel is not None:
                    self._run_cancel.set()
                self._generation += 1
                self.progress = self.NOT_RUN
                self._command_active = False
            # 완료한 결과도 자체점검 모드를 떠날 때까지 계속 전송한다.
            self._request_level = request_level

        # PLC 검사는 별도 작업에서 실행해 OCE 수신과 UI를 막지 않는다.
        if start_new_test:
            try:
                threading.Thread(
                    target=self._run_test,
                    args=(generation, plc_checker, run_cancel, cmd.get("ibit_ui_stopped")),
                    name="ACM-IBIT",
                    daemon=True,
                ).start()
            except Exception:
                with self._lock:
                    self._running_tests.discard(generation)
                    if not self._running_tests:
                        cbit_pause = getattr(plc_checker.plc, "_ibit_test_running", None)
                        if cbit_pause is not None:
                            cbit_pause.clear()
                    if self._generation == generation:
                        self.result = self._unverified_result()
                        self.progress = self.COMPLETE
                raise

    def _run_test(
        self,
        generation: int,
        plc_checker: PlcChecker,
        run_cancel: threading.Event,
        ui_stopped: threading.Event | None = None,
    ) -> None:
        worker_plc = None
        com_initialized = False
        try:
            pythoncom.CoInitialize()
            com_initialized = True
            source = plc_checker.plc
            worker_plc = PLCController(source.logical_station_number, test_mode=source.test_mode)
            # IBIT의 COM/I/O/진단 잠금은 독립적으로 유지한다.
            # 설정값 시험 쓰기~복원 동안의 스냅샷 잠금만 UI 상태 읽기와 공유해
            # 화면에 임시 진단값이 노출되지 않도록 한다.
            shared_snapshot_lock = getattr(source, "_diagnostic_snapshot_lock", None)
            if shared_snapshot_lock is not None:
                worker_plc._diagnostic_snapshot_lock = shared_snapshot_lock
            worker_plc._diagnostic_cancel = _CombinedCancelEvent(
                source._diagnostic_cancel,
                run_cancel,
            )
            worker_plc._emergency_command_inhibit = source._emergency_command_inhibit
            if source.test_mode:
                worker_plc._test_devices = source._test_devices
            worker_plc.connect()
            # UI의 순환/냉각 예약 취소가 끝난 다음에 실제 OFF를 기록한다.
            # 대기와 OFF는 이 작업에서 수행하므로 OCE 송신을 막지 않는다.
            while ui_stopped is not None and not ui_stopped.wait(0.05):
                if worker_plc._diagnostic_cancel.is_set():
                    return
            if worker_plc._diagnostic_cancel.is_set():
                return
            failed_stop_addresses = stop_modules_for_ibit(worker_plc)
            if worker_plc._diagnostic_cancel.is_set():
                return
            result = PlcChecker(
                worker_plc, plc_one_means_ok=plc_checker.plc_one_means_ok
            ).run_ibit()
            result = merge_ibit_stop_failures(result, failed_stop_addresses)
            result = self._normalize_completed_result(result)
        except Exception as exc:
            result = self._unverified_result()
            print("IBIT execution error:", exc)
        finally:
            if worker_plc is not None and not worker_plc.test_mode:
                try:
                    worker_plc.disconnect()
                except Exception as exc:
                    print("IBIT PLC disconnect error:", exc)
            # COM 해제 예외가 발생해도 CBIT 중지 플래그는 반드시 정리한다.
            try:
                if com_initialized:
                    pythoncom.CoUninitialize()
            finally:
                # 완료·취소·예외 모두 실제 IBIT 스레드 정리 후 CBIT 재개.
                # 오래된 IBIT 작업이 새 작업의 일시중지를 풀지 못하게 세대를 관리한다.
                with self._lock:
                    self._running_tests.discard(generation)
                    if not self._running_tests:
                        cbit_pause = getattr(plc_checker.plc, "_ibit_test_running", None)
                        if cbit_pause is not None:
                            cbit_pause.clear()

        with self._lock:
            if generation != self._generation or not self._command_active:
                return
            self.result = result
            self.progress = self.COMPLETE
        print("[IBIT] 검사 완료, OCE 송신 결과 (ICD 0=양호, 1=불량):", result, flush=True)
        print("[IBIT] 진행상태 0x02 / 불량 항목(1-based):",
              [i + 1 for i, value in enumerate(result) if value == 1], flush=True)

    def snapshot_for_tx(self) -> tuple[list[int], int]:
        """송신 시점의 결과/진행상태를 원자적으로 반환한다."""
        with self._lock:
            if not self._command_active:
                return list(self.result), self.NOT_RUN
            return list(self.result), self.progress


class PowerDownState:
    """종료준비 명령의 수행중/완료 응답 상태를 관리한다."""

    DEFAULT = 0x00
    RUNNING = 0x01
    COMPLETE = 0x02

    def __init__(self) -> None:
        self.status = self.DEFAULT
        self._command_active = False
        self._running_sent = False

    def handle_command(self, cmd: dict) -> bool:
        requested = (
            cmd["system_mode"] == SYSTEM_MODE_SHUTDOWN_READY
            and cmd["powerdown_cmd"] == 0x01
        )

        # 같은 명령이 반복 수신돼도 새 요청의 시작 시점에만 초기화한다.
        if requested and not self._command_active:
            self.status = self.RUNNING
            self._running_sent = False
            print("PowerDown preparation started")

        if not requested:
            self.status = self.DEFAULT
            self._running_sent = False

        self._command_active = requested
        return requested and self.status != self.COMPLETE

    def record_off_result(self, failed_addresses: list[str]) -> None:
        """OFF 주소 쓰기가 전부 성공했을 때만 완료 상태를 기록한다."""

        if failed_addresses:
            self.status = self.RUNNING
            print("PowerDown OFF write incomplete:", failed_addresses)
            return

        if self.status != self.COMPLETE:
            print("PowerDown OFF write completed")
        self.status = self.COMPLETE

    def status_for_tx(self) -> int:
        if not self._command_active:
            return self.DEFAULT

        # OCE가 수행중 상태를 확인할 수 있도록 첫 송신은 반드시 0x01로 보낸다.
        if not self._running_sent:
            return self.RUNNING

        return self.status

    def on_status_sent(self, sent_status: int) -> None:
        if self._command_active and sent_status == self.RUNNING:
            self._running_sent = True


def is_old_system_count(current: int, last: int) -> bool:
    """
    UDP 순서 역전 패킷 제거.
    문서 기준: 이전에 받은 System Count보다 작은 값이면 폐기.
    """

    return current < last


def turbulence_ready_for_command(cmd, ui_state, communication_ok) -> int:
    """UI 적용 전의 이전 구간 준비완료가 새 OCE 구간 응답에 섞이지 않게 한다."""
    if (cmd["turbulence_cmd"] != 0x01 or communication_ok is False
            or cmd["wavelength"] not in (0x00, 0x01)
            or not 0 <= cmd["r0_cmd"] <= 0x09):
        return 0
    section = 2 if cmd["wavelength"] == 0x01 else 1
    expected_key = f"{section}-{cmd['r0_cmd'] + 1}"
    return int(ui_state.get("turbulence_pattern_key") == expected_key
               and ui_state.get("turbulence_ready_done") == 1)


class TurbulenceReadyState:
    """한 START/구간에서 한 번 온도에 도달하면 완료를 유지한다."""

    def __init__(self):
        self._key = None
        self._ready = False

    def observe_command(self, cmd):
        key = ((cmd["wavelength"], cmd["r0_cmd"])
               if cmd["turbulence_cmd"] == 0x01
               and cmd["wavelength"] in (0x00, 0x01)
               and 0 <= cmd["r0_cmd"] <= 0x09 else None)
        if key is None or key != self._key:
            self._ready = False
        self._key = key

    def ready_for_tx(self, cmd, ui_state, communication_ok):
        self.observe_command(cmd)
        if self._key is None or communication_ok is False:
            return 0
        section = 2 if cmd["wavelength"] == 0x01 else 1
        if ui_state.get("turbulence_pattern_key") != f"{section}-{cmd['r0_cmd'] + 1}":
            self._ready = False
            return 0
        if turbulence_ready_for_command(cmd, ui_state, communication_ok):
            self._ready = True
        return int(self._ready)


class TurbulenceCountdownState:
    """준비 예상시간 300초. 미완료이면 만료 후에도 1초를 유지한다."""

    def __init__(self, clock=None):
        self._clock = clock if clock is not None else time.monotonic
        self._key = None
        self._started_at = None

    def observe_command(self, cmd):
        key = ((cmd["wavelength"], cmd["r0_cmd"])
               if cmd["turbulence_cmd"] == 0x01
               and cmd["wavelength"] in (0x00, 0x01)
               and 0 <= cmd["r0_cmd"] <= 0x09 else None)
        if key != self._key:
            self._started_at = self._clock() if key is not None else None
        self._key = key

    def seconds_for_tx(self, cmd, turbulence_state):
        self.observe_command(cmd)
        if turbulence_state != 0x01 or self._started_at is None:
            return 0
        elapsed = max(0.0, self._clock() - self._started_at)
        return max(1, math.ceil(300.0 - elapsed))


def print_packet_header(data: bytes) -> None:
    sequence, message_id, data_length = struct.unpack_from(HEADER_FMT, data)
    checksum, = struct.unpack_from(ENDIAN + "I", data, HEADER_SIZE + data_length)
    print("  sequence_number           =", sequence)
    print("  message_id                =", f"0x{message_id:04X}")
    print("  data_length               =", data_length)
    print("  checksum                  =", f"0x{checksum:08X}", f"({checksum})")


def print_rx_log(cmd: dict, rx_data: bytes, sender_addr) -> None:
    print("RX OCE->ACM")
    print("  sender                 =", sender_addr)
    print("  rx_size                =", len(rx_data))
    print_packet_header(rx_data)
    print("  system_count           =", cmd["system_count"])
    print("  system_mode            =", cmd["system_mode"])
    print("  ibit_cmd               =", cmd["ibit_cmd"])
    print("  powerdown_cmd          =", cmd["powerdown_cmd"])
    print("  reserved1              =", cmd["reserved1"])
    print("  reserved2              =", cmd["reserved2"])
    print("  turbulence_cmd         =", cmd["turbulence_cmd"])
    print("  transmittance_cmd      =", cmd["transmittance_cmd"])
    print("  aerosol_cmd            =", cmd["aerosol_cmd"])
    print("  reserved_container_cmd =", cmd["reserved_container_cmd"])
    print("  high_power_laser_state =", cmd["high_power_laser_state"])
    print("  sodium_laser_state     =", cmd["sodium_laser_state"])
    print("  wavelength             =", cmd["wavelength"])
    print("  optical_diameter_mm    =", cmd["optical_diameter_mm"])
    print("  r0_cmd                 =", cmd["r0_cmd"])
    print("  reserved3              =", cmd["reserved3"])
    print("  raw_hex                =", rx_data.hex(" "))


def print_tx_log(
    tx_data: bytes,
    target_addr,
    system_count_return: int,
    acm_fields: dict,
) -> None:
    # reserved 고정값을 반영한 실제 송신 본문을 로그에 사용한다.
    values = struct.unpack_from(ACM_TO_OCE_FMT, tx_data, HEADER_SIZE)
    print("TX ACM->OCE (UDP sent)")
    print("  target                    =", target_addr)
    print("  system_count_return       =", system_count_return)
    print("  tx_size                   =", len(tx_data))
    print_packet_header(tx_data)

    print("  pbit                      =", list(values[1:17]))
    print("  ibit                      =", list(values[17:33]))
    print("  cbit                      =", list(values[33:37]))

    print("  ibit_progress             =", acm_fields["ibit_progress"])
    print("  system_mode_return        =", acm_fields["system_mode_return"])
    print("  powerdown_return          =", acm_fields["powerdown_return"])

    print("  r0_return                 =", acm_fields["r0_return"])
    print("  turbulence_state          =", acm_fields["turbulence_state"])
    print("  turbulence_countdown_sec  =", acm_fields["turbulence_countdown_sec"])

    print("  wavelength_return         =", acm_fields["wavelength_return"])
    print("  optical_diameter_return_mm=", acm_fields["optical_diameter_return_mm"])
    print("  transmittance_percent     =", acm_fields["transmittance_percent"])

    print("  aerosol_supply_state      =", acm_fields["aerosol_supply_state"])
    print("  reserved_container_state  =", acm_fields["reserved_container_state"])
    print("  emergency_stop_state      =", acm_fields["emergency_stop_state"])

    print("  raw_hex                   =", tx_data.hex(" "))


class _ACMSocketUnavailable(OSError):
    """The UDP socket is between attempts; its owner already logged the fault."""


class _ACMDatagramSocket:
    """Reopen only the UDP socket, preserving the server's control state."""
    RETRY_SECONDS = 1.0
    IDLE_SECONDS = 0.005

    def __init__(self, stop_event, *, clock=None, socket_factory=None):
        self.stop_event = stop_event
        self.clock = clock or time.monotonic
        self.socket_factory = socket_factory or socket.socket
        self.current = None
        self.closed = False
        self.timeout = self.IDLE_SECONDS
        self.next_retry_at = 0.0
        self.last_error = ""

    def _discard(self):
        current, self.current = self.current, None
        if current is not None:
            try:
                current.close()
            except OSError:
                pass

    def _failed(self, error):
        self._discard()
        self.next_retry_at = self.clock() + self.RETRY_SECONDS
        text = str(error)
        if text != self.last_error:
            print(f"[OCE UDP] 소켓 오류: {text} (1초 후 재시도)")
            self.last_error = text

    def _succeeded(self):
        if self.last_error:
            print("[OCE UDP] 송수신 복구")
            self.last_error = ""

    def open(self):
        if self.closed or self.stop_event.is_set():
            return False
        if self.current is not None:
            return True
        if self.clock() < self.next_retry_at:
            return False
        try:
            self.current = self.socket_factory(socket.AF_INET, socket.SOCK_DGRAM)
            self.current.bind((ACM_BIND_IP, ACM_RX_PORT))
            self.current.settimeout(self.timeout)
        except OSError as error:
            self._failed(error)
            return False
        return True

    def settimeout(self, value):
        self.timeout = value
        if self.current is not None:
            try:
                self.current.settimeout(value)
            except OSError as error:
                self._failed(error)

    def recvfrom(self, size):
        if not self.open():
            # No busy loop during backoff; stop remains responsive.
            self.stop_event.wait(self.IDLE_SECONDS)
            raise socket.timeout()
        try:
            result = self.current.recvfrom(size)
        except socket.timeout:
            raise
        except OSError as error:
            self._failed(error)
            raise socket.timeout() from error
        self._succeeded()
        return result

    def sendto(self, data, target):
        if not self.open():
            raise _ACMSocketUnavailable("OCE UDP 소켓 재연결 대기 중")
        try:
            result = self.current.sendto(data, target)
        except OSError as error:
            self._failed(error)
            raise _ACMSocketUnavailable(str(error)) from error
        self._succeeded()
        return result

    def close(self):
        self.closed = True
        self._discard()


class _RejectedPacketLog:
    """Bound rejected-packet logging even when incoming traffic is noisy."""
    def __init__(self, *, clock=None):
        self.clock = clock or time.perf_counter
        self.last_log_at = None
        self.pending_count = 0

    def __call__(self, reason):
        self.pending_count += 1
        now = self.clock()
        if self.last_log_at is None or now - self.last_log_at >= 1.0:
            print(f"RX packet discarded: {reason} (count={self.pending_count})")
            self.last_log_at = now
            self.pending_count = 0


def _accepted_oce_command(data, sender, last_system_count, rejected):
    """Return only valid, current commands; rejection never skips the TX path."""
    if len(data) != OCE_TO_ACM_SIZE:
        rejected(f"invalid size {len(data)} bytes from {sender}")
        return None
    try:
        cmd = unpack_oce_to_acm(data)
    except SicdPacketError as error:
        rejected(f"decode error: {error}")
        return None
    if (last_system_count is not None
            and is_old_system_count(cmd["system_count"], last_system_count)):
        rejected(f"old system_count: last={last_system_count}, current={cmd['system_count']}")
        return None
    return cmd


def run_acm_server(
    plc_controller: PLCController,
    ui_state_provider: Callable[[], dict[str, int | float | str]],
    stop_event: threading.Event,
    oce_command_handler: Callable[[dict[str, int]], None] | None = None,
    initial_pbit_raw: dict[str, int] | None = None,
    plc_communication_provider: Callable[[], bool] | None = None,
    cbit_sensor_provider: Callable[[], dict[str, int]] | None = None,
) -> None:
    """UI와 같은 PLCController를 공유해 SICD UDP 처리를 실행한다."""
    # PLC 상태 read -> SICD 상태 필드 변환
    plc_checker = PlcChecker(
        plc_controller=plc_controller,
        plc_one_means_ok=PLC_ONE_MEANS_OK,
        initial_pbit_raw=initial_pbit_raw,
    )
    if not plc_checker.pbit_results_complete():
        print("[PBIT] 전체 결과 미확정: OCE 상태 송신 시작 보류")
        return
    print("[PBIT] 전체 항목 결과 확정: OCE 상태 송신 준비 (Good/Fail 포함)")

    sock = _ACMDatagramSocket(stop_event)
    sock.open()
    packet_logger = PacketConsoleLogger(print_rx_log, print_tx_log)

    print("ACM started")
    print("  ACM RX bind            =", (ACM_BIND_IP, ACM_RX_PORT))
    print("  OCE TX target          =", (OCE_IP, OCE_RX_PORT))
    print("  use sender target      =", USE_RX_SENDER_AS_TX_TARGET)
    print("  OCE->ACM size          =", OCE_TO_ACM_SIZE)
    print("  ACM->OCE size          =", ACM_TO_OCE_SIZE)
    print("  send rate              =", SEND_HZ, "Hz")
    print("  CBIT source            = cached 1 Hz sensor self-test (temperature/meter/temperature)")

    latest_cmd = None
    latest_oce_sender_addr = None
    last_system_count = None

    next_send_time = time.perf_counter()
    rx_count = 0
    tx_count = 0
    tx_sequence_number = 0
    ibit_state = IbitState()
    powerdown_state = PowerDownState()
    aerosol_state = AerosolRunState()
    async_io = callable(getattr(plc_controller, "submit", None))
    aerosol_outputs = (AsyncOpticalOutputs(plc_controller, AerosolOpticalOutputs)
                       if async_io else AerosolOpticalOutputs(plc_controller))
    powerdown_worker = SerialPLCJobs("ACM-PowerDown") if async_io else None
    powerdown_future = None
    powerdown_generation = 0
    powerdown_task_generation = 0
    previous_powerdown_requested = False
    powerdown_latched = plc_controller._powerdown_command_inhibit.is_set()
    powerdown_ui_generation = plc_controller._powerdown_generation
    powerdown_inhibit = plc_controller._powerdown_command_inhibit
    turbulence_ready_state = TurbulenceReadyState()
    turbulence_countdown = TurbulenceCountdownState()
    emergency_stop_state = EmergencyStopState(plc_controller, stop_event)
    plc_controller._emergency_release_handler = emergency_stop_state.release
    ibit_ui_stopped = None
    last_ibit_tx_progress = IbitState.NOT_RUN
    last_ui_emergency_snapshot = None
    last_ui_optical_snapshot = None
    rejected_packet_log = _RejectedPacketLog()

    def notify_ui(cmd, ibit_requested):
        nonlocal last_ui_emergency_snapshot, last_ui_optical_snapshot
        if oce_command_handler is None:
            return
        try:
            ui_cmd = dict(cmd)
            snapshot = emergency_stop_state.notification_snapshot()
            ui_cmd["emergency_stop_active"] = snapshot[0]
            ui_cmd["emergency_popup_generation"] = snapshot[1]
            ui_cmd["emergency_stop_pending"] = snapshot[2]
            # A successful M101 write is NOT proof that the physical outputs
            # stopped. Synchronize all output ON/OFF buttons only after M201=1.
            ui_cmd["emergency_outputs_confirmed_off"] = emergency_stop_state.output_off_confirmed()
            ui_cmd["powerdown_active"] = powerdown_latched
            ui_cmd["powerdown_generation"] = powerdown_ui_generation
            ui_cmd["ibit_requested"] = ibit_requested
            ui_cmd["ibit_ui_stopped"] = ibit_ui_stopped
            ui_cmd["aerosol_supply_state"] = aerosol_state.state
            optical_snapshot = aerosol_outputs.notification_snapshot() if async_io else None
            outputs_ready = (optical_snapshot[1] == aerosol_outputs.controller._key(
                                aerosol_state.state, cmd["wavelength"])) if async_io else (
                                aerosol_outputs.applied_for(aerosol_state.state, cmd["wavelength"]))
            if (aerosol_state.state == AerosolRunState.READY
                    and not outputs_ready):
                ui_cmd["aerosol_supply_state"] = AerosolRunState.DYNAMIC
            ui_cmd["aerosol_held_transmittance_percent"] = aerosol_state.held_transmittance_percent
            ui_cmd["aerosol_output_states"] = (dict(optical_snapshot[0]) if async_io
                                               else dict(aerosol_outputs.states))
            oce_command_handler(ui_cmd)
            last_ui_emergency_snapshot = snapshot
            if async_io:
                last_ui_optical_snapshot = optical_snapshot
        except Exception as exc:
            print("OCE command UI apply error:", exc)

    try:
        while not stop_event.is_set():
            run_powerdown = False
            first_powerdown = False
            if powerdown_future is not None and powerdown_future.done():
                try:
                    failed = powerdown_future.result()
                except Exception as exc:
                    print("PowerDown worker error:", exc)
                    failed = list(ACM_OFF_M_ADDRESSES)
                if (powerdown_task_generation == powerdown_generation
                        and previous_powerdown_requested):
                    powerdown_state.record_off_result(failed)
                busy = getattr(plc_controller, "_external_stop_pending", None)
                if busy is not None:
                    busy.clear()
                powerdown_future = None
                if not powerdown_latched:
                    powerdown_inhibit.clear()
            if async_io and latest_cmd is not None:
                remaining = max(0.0005, next_send_time - time.perf_counter())
                sock.settimeout(min(0.005, remaining))
            # ====================================================
            # 1. OCE -> ACM 32 byte ICD 명령 수신
            # ====================================================
            try:
                rx_data, sender_addr = sock.recvfrom(2048)

                cmd = _accepted_oce_command(rx_data, sender_addr, last_system_count,
                                            rejected_packet_log)
                if cmd is not None:
                    latest_cmd = cmd
                    latest_oce_sender_addr = sender_addr
                    last_system_count = cmd["system_count"]
                    emergency_stop_state.handle_command(cmd)
                    ibit_progress_now = ibit_state.snapshot_for_tx()[1]
                    # IBIT 명령 1 펄스가 0으로 되돌아와도 실행 중이면
                    # UI/출력 잠금을 해제하지 않는다.
                    ibit_requested = (cmd["system_mode"] == SYSTEM_MODE_SELF_TEST
                                      and (cmd["ibit_cmd"] == 1
                                           or ibit_progress_now == IbitState.RUNNING)
                                      and not emergency_stop_state.blocks_commands())
                    ibit_inhibit = getattr(plc_controller, "_ibit_command_inhibit", None)
                    if ibit_inhibit is not None:
                        ibit_inhibit.set() if ibit_requested else ibit_inhibit.clear()
                    if ibit_requested and ibit_ui_stopped is None:
                        ibit_ui_stopped = threading.Event()
                        if oce_command_handler is None:
                            ibit_ui_stopped.set()  # UI 없는 독립 서버에는 예약 작업이 없다.
                    elif not ibit_requested:
                        ibit_ui_stopped = None
                    modules_blocked = ibit_requested or emergency_stop_state.blocks_commands()
                    powerdown_requested = (cmd["system_mode"] == SYSTEM_MODE_SHUTDOWN_READY
                                           and cmd["powerdown_cmd"] == 1)
                    run_powerdown = powerdown_state.handle_command(cmd)
                    first_powerdown = powerdown_requested and not previous_powerdown_requested
                    if powerdown_requested != previous_powerdown_requested:
                        powerdown_generation += 1
                        previous_powerdown_requested = powerdown_requested
                    if first_powerdown:
                        next_send_time = time.perf_counter()
                    if powerdown_requested and not powerdown_latched:
                        powerdown_inhibit.set()
                        plc_controller._powerdown_generation += 1
                        powerdown_latched = True
                        powerdown_ui_generation += 1
                    elif cmd["system_mode"] != SYSTEM_MODE_SHUTDOWN_READY:
                        powerdown_latched = False
                        if powerdown_future is None:
                            powerdown_inhibit.clear()
                    if modules_blocked or powerdown_latched:
                        cancel = getattr(plc_controller, "_cancel_queued_starts", None)
                        if cancel is not None:
                            cancel()
                    module_cmd = (dict(cmd, turbulence_cmd=0, aerosol_cmd=0,
                                       high_power_laser_state=0, sodium_laser_state=0)
                                  if modules_blocked else cmd)
                    if powerdown_latched:
                        module_cmd = dict(module_cmd, turbulence_cmd=0, aerosol_cmd=0,
                                          high_power_laser_state=0, sodium_laser_state=0)
                    # UI 큐/송신 사이의 짧은 STOP 또는 구간 전환도 놓치지 않는다.
                    turbulence_ready_state.observe_command(module_cmd)
                    turbulence_countdown.observe_command(module_cmd)

                    # SICD DYNAMIC switches ON its selected optical channel,
                    # READY leaves it ON. STATIC (external firing) and IDLE (STOP)
                    # switch OFF both. Apply RX transitions even if UI coalesces.
                    feedback_ui = ui_state_provider()
                    aerosol_state.update(
                        module_cmd, feedback_ui["transmittance_percent"],
                        feedback_ready=_feedback_ready_for_command(module_cmd, feedback_ui),
                    )
                    if modules_blocked or powerdown_latched:
                        aerosol_outputs.invalidate()
                    else:
                        aerosol_outputs.apply(aerosol_state.state, cmd["wavelength"])
                    if not first_powerdown:
                        notify_ui(cmd, ibit_requested)

                    if cmd["system_mode"] not in VALID_SYSTEM_MODES:
                        print("RX unsupported system_mode:", cmd["system_mode"])

                    # 0x02 자체점검 모드에서 IBIT 명령 0x01을 함께 받았을 때만 실행.
                    # 종료준비는 진행 중 진단을 취소하고, 새 IBIT 요청은 취소를 해제한다.
                    if (emergency_stop_state.blocks_commands()
                            or powerdown_latched):
                        plc_controller._diagnostic_cancel.set()
                    elif cmd["system_mode"] == SYSTEM_MODE_SELF_TEST and cmd["ibit_cmd"] == 1:
                        plc_controller._diagnostic_cancel.clear()
                    ibit_state.handle_command(
                        dict(cmd, ibit_cmd=0, system_mode=SYSTEM_MODE_STANDBY)
                        if emergency_stop_state.blocks_commands()
                        else dict(cmd, ibit_ui_stopped=ibit_ui_stopped),
                        plc_checker,
                    )

                    rx_count += 1
                    # Keep the original 1st/30th/60th... detailed output,
                    # without blocking the UDP processing thread on CMD I/O.
                    if rx_count == 1 or rx_count % max(1, LOG_EVERY_N_RX) == 0:
                        packet_logger.rx(cmd, rx_data, sender_addr)

            except socket.timeout:
                pass

            # 완료 확인으로 차단 상태가 바뀌면 새 RX 없이도 UI 상태를 갱신한다.
            if (not first_powerdown and latest_cmd is not None and oce_command_handler is not None
                    and (last_ui_emergency_snapshot != emergency_stop_state.notification_snapshot()
                         or (async_io and last_ui_optical_snapshot != aerosol_outputs.notification_snapshot()))):
                notify_ui(latest_cmd, ibit_ui_stopped is not None
                          and not emergency_stop_state.blocks_commands())

            # ====================================================
            # 2. ACM -> OCE 68 byte ICD 상태 송신
            # ====================================================
            now = time.perf_counter()

            if latest_cmd is not None and now >= next_send_time:
                try:
                    # IBIT 검사 중에도 정상적인 68바이트 상태 패킷을 전송한다.
                    # 0x01 동안에는 직전 확정한 결과 16개를 유지하고,
                    # 0x02가 되면 실제 검사 결과 16개와 함께 전송한다.
                    # 둘은 IbitState 잠금에서 원자적으로 읽어 중간 결과가 섞이지 않는다.
                    ibit_result, ibit_progress = ibit_state.snapshot_for_tx()
                    if ibit_progress != last_ibit_tx_progress:
                        if ibit_progress == IbitState.RUNNING:
                            print("[IBIT] 검사 진행: 30Hz 상태 송신 유지 (진행상태=0x01 / 직전 결과)",
                                  flush=True)
                        elif ibit_progress == IbitState.COMPLETE:
                            print("[IBIT] 검사 완료: 30Hz 상태 송신 (진행상태=0x02 / 새 결과):",
                                  ibit_result, flush=True)
                        last_ibit_tx_progress = ibit_progress
                    # CBIT 판정은 1 Hz로 캐시하며 평상시 30 Hz 상태 송신 유지.
                    # PBIT/IBIT 중에는 주기 자체점검을 수행하지 않는다.
                    cbit_communication_ok = (
                        bool(plc_communication_provider())
                        if plc_communication_provider is not None
                        else None
                    )
                    pbit_running = getattr(plc_controller, "_pbit_test_running", None)
                    ibit_running = getattr(plc_controller, "_ibit_test_running", None)
                    resume_pending = getattr(plc_controller, "_cbit_resume_pending", None)
                    cbit_paused = (
                        ibit_progress == IbitState.RUNNING
                        or any(event is not None and event.is_set()
                               for event in (pbit_running, ibit_running, resume_pending))
                    )
                    # Do not even evaluate the CBIT sensor provider while
                    # PBIT/IBIT is running or post-IBIT recovery is pending.
                    cbit_sensors = (cbit_sensor_provider()
                                    if not cbit_paused and cbit_sensor_provider is not None
                                    else None)
                    plc_raw = plc_checker.read_raw(
                        cbit_communication_ok,
                        cbit_sensor_status=cbit_sensors,
                        cbit_suspended=cbit_paused,
                    )
                    ui_state = ui_state_provider()
                    # READY is grounded in two complete, in-tolerance PM101 PID windows.
                    emergency_active = emergency_stop_state.blocks_commands()
                    module_cmd = (dict(latest_cmd, turbulence_cmd=0, aerosol_cmd=0,
                                       high_power_laser_state=0, sodium_laser_state=0)
                                  if emergency_active or (
                                      latest_cmd["system_mode"] == SYSTEM_MODE_SELF_TEST
                                      and (latest_cmd["ibit_cmd"] == 1
                                           or ibit_progress == IbitState.RUNNING)) else latest_cmd)
                    if powerdown_latched:
                        module_cmd = dict(module_cmd, turbulence_cmd=0, aerosol_cmd=0,
                                          high_power_laser_state=0, sodium_laser_state=0)
                    aerosol_state.update(
                        module_cmd, ui_state["transmittance_percent"],
                        feedback_ready=_feedback_ready_for_command(module_cmd, ui_state),
                    )
                    plc_raw["turbulence_ready_done"] = turbulence_ready_state.ready_for_tx(
                        module_cmd, ui_state, cbit_communication_ok
                    )
                    plc_raw["ui_wavelength_return"] = ui_state["wavelength_return"]
                    plc_raw["ui_transmittance_percent"] = (
                        aerosol_state.held_transmittance_percent
                        if aerosol_state.held_transmittance_percent is not None
                        else ui_state["transmittance_percent"]
                    )
                    # PLC 자체 준비 플래그 대신 이번 OCE 레이저/동작명령
                    # 시퀀스로 판정한 상태를 패킷 응답에 사용한다.
                    plc_raw["ui_aerosol_supply_state"] = aerosol_state.state
                    if (aerosol_state.state == AerosolRunState.READY
                            and not aerosol_outputs.applied_for(
                                aerosol_state.state, latest_cmd["wavelength"])):
                        # Do not report READY until the safety transition is applied.
                        plc_raw["ui_aerosol_supply_state"] = AerosolRunState.DYNAMIC

                    # PLC 상태를 SICD 필드로 변환
                    acm_fields = plc_checker.build_acm_fields(
                        latest_cmd,
                        plc_raw,
                        ibit_result=ibit_result,
                        ibit_progress=ibit_progress,
                        powerdown_return=powerdown_state.status_for_tx(),
                    )
                    acm_fields["emergency_stop_state"] = emergency_stop_state.status_for_tx()
                    if powerdown_latched:
                        acm_fields["turbulence_state"] = 0x00
                        acm_fields["aerosol_supply_state"] = 0x00
                    if emergency_active:
                        # M201 완료 응답 후에도 비상정지 모드 중에는 두 모듈 대기.
                        # 모드를 먼저 벗어나도 M201 완료 확인 전까지 대기를 유지한다.
                        acm_fields["turbulence_state"] = 0x00
                        acm_fields["aerosol_supply_state"] = 0x00
                    acm_fields["turbulence_countdown_sec"] = turbulence_countdown.seconds_for_tx(
                        module_cmd, acm_fields["turbulence_state"]
                    )

                    # 68 byte ICD 상태 패킷 생성
                    tx_data = pack_acm_to_oce(
                        system_count_return=latest_cmd["system_count"],
                        sequence_number=tx_sequence_number,
                        **acm_fields,
                    )

                    if USE_RX_SENDER_AS_TX_TARGET and latest_oce_sender_addr is not None:
                        target_addr = latest_oce_sender_addr
                    else:
                        target_addr = (OCE_IP, OCE_RX_PORT)

                    # 실제 UDP 송신
                    sock.sendto(tx_data, target_addr)
                    powerdown_state.on_status_sent(acm_fields["powerdown_return"])
                    emergency_stop_state.on_status_sent(acm_fields["emergency_stop_state"])
                    tx_sequence_number = (tx_sequence_number + 1) & 0xFFFFFFFF

                    tx_count += 1

                    if tx_count == 1 or tx_count % max(1, LOG_EVERY_N_TX) == 0:
                        packet_logger.tx(
                            tx_data, target_addr, latest_cmd["system_count"], acm_fields
                        )

                except _ACMSocketUnavailable:
                    pass  # 오류는 소켓 소유자가 기록한다. 제어 상태를 유지하며 재시도.
                except Exception as exc:
                    print("ACM status send error:", exc)

                if async_io and SEND_PERIOD_SEC > 0:
                    completed_at = time.perf_counter()
                    missed = max(1, int((completed_at - next_send_time) / SEND_PERIOD_SEC) + 1)
                    next_send_time += missed * SEND_PERIOD_SEC
                else:
                    next_send_time = now + SEND_PERIOD_SEC

            if first_powerdown:
                notify_ui(latest_cmd, ibit_requested)

            # 0x05 종료준비 모드에서 PowerDown 명령 0x01을 받아야 OFF한다.
            if run_powerdown:
                if async_io:
                    if powerdown_future is None:
                        busy = getattr(plc_controller, "_external_stop_pending", None)
                        if busy is not None:
                            busy.set()
                        powerdown_task_generation = powerdown_generation
                        powerdown_future = powerdown_worker.submit(
                            lambda: turn_off_all_outputs(plc_controller))
                else:
                    failed_addresses = turn_off_all_outputs(plc_controller)
                    powerdown_state.record_off_result(failed_addresses)
    finally:
        packet_logger.close(timeout=1.0)
        if async_io:
            aerosol_outputs.close()
            powerdown_worker.close()
        sock.close()



if __name__ == "__main__":
    raise SystemExit("acm_side.py는 Turbulence_controller.py에서 실행됩니다.")
