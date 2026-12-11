import math
import statistics
import time
from contextlib import nullcontext
from typing import Dict, List, Optional

from Plc_control import PLCController


CBIT_CHECK_INTERVAL_SEC = 1.0
# Do not treat a brief delay in 500-ms status polling as a sensor fault.
# Real over-limit readings fail on the next successful raw PLC sample.
CBIT_TEMPERATURE_MAX_SAMPLE_AGE_SEC = 10.0
# PLC D3070~D3078 store temperature as one 16-bit word in 0.1 C units.
# A raw value of 9000 or greater means 900.0 C or higher and must fail.
TEMPERATURE_PLC_SCALE = 10
TEMPERATURE_FAIL_C = 900
TEMPERATURE_FAIL_RAW = TEMPERATURE_FAIL_C * TEMPERATURE_PLC_SCALE

# Heater process-value sensors use the same 0.1 C scaling as the UI.
# D3042 = heater 1 PV, D3046 = heater 2 PV.
HEATER_CURRENT_TEMPERATURE_ADDRESSES = ("D3042", "D3046")
HEATER_CURRENT_FAIL_C = 300
HEATER_CURRENT_FAIL_RAW = HEATER_CURRENT_FAIL_C * TEMPERATURE_PLC_SCALE


def heater_current_temperature_ok(raw_value) -> bool:
    """Heater PV is Good except for 0 C or >=520 C."""
    raw = int(raw_value)
    return raw != 0 and raw < HEATER_CURRENT_FAIL_RAW


def temperature_sensor_value_ok(raw_value) -> bool:
    """Temperature is Good below 900 C, including zero; >=900 C is Fail."""
    raw = int(raw_value)
    return raw < TEMPERATURE_FAIL_RAW

CBIT_SENSOR_KEYS = (
    "turbulence_chamber_temp_sensor_ok",  # D3070~D3077, 8 thermometers
    "power_meter_ok",                     # PM101 MEAS freshness when ON; BIT latch when OFF
    "aerosol_temp_sensor_ok",             # D3078, vapor thermometer
)

def cbit_sensor_status_from_status_cache(
    values: Dict[str, object],
    updated_at: Dict[str, float | None],
    *,
    now: float | None = None,
    stale_seconds: float = 3.0,
    temperature_stale_seconds: float | None = None,
) -> Dict[str, int]:
    """Judge three CBIT sensors using *existing* status poll reads only.

    The normal status worker provides raw PLC words (before UI rounding).
    The sensor groups must have a successful, recent read. A longer (bounded)
    window may be selected for slowly-changing temperatures, so transient
    status polling delays do not look like physical thermometer failures.
    No PLC I/O, Tk access, or ON/OFF commands happen here.
    """
    if now is None:
        now = time.monotonic()
    health = {key: 0 for key in CBIT_SENSOR_KEYS}

    def fresh(group: str, maximum_age: float) -> bool:
        sampled = updated_at.get(group)
        return (
            sampled is not None
            and 0.0 <= now - sampled <= maximum_age
        )

    temp_max_age = (stale_seconds if temperature_stale_seconds is None
                    else temperature_stale_seconds)
    if fresh("slow", temp_max_age):
        try:
            chamber = values.get("_cbit_chamber_temperature_raw")
            if isinstance(chamber, (list, tuple)) and len(chamber) == 8:
                health["turbulence_chamber_temp_sensor_ok"] = int(
                    all(temperature_sensor_value_ok(value) for value in chamber)
                )
        except (TypeError, ValueError, OverflowError):
            pass
        try:
            vapor = values.get("_cbit_vapor_temperature_raw")
            if vapor is not None:
                health["aerosol_temp_sensor_ok"] = int(temperature_sensor_value_ok(vapor))
        except (TypeError, ValueError, OverflowError):
            pass

    if fresh("fast", stale_seconds):
        # CBIT performs no *TST?; it reads the worker's communication health.
        # ON: fresh, valid MEAS:POW? (including 0 W). OFF: latest PBIT/IBIT.
        checks = values.get("_cbit_power_meter_health")
        if isinstance(checks, (tuple, list)) and len(checks) == 2:
            health["power_meter_ok"] = int(all(value is True for value in checks))
    return health



def read_cbit_sensor_status(plc) -> Dict[str, int]:
    """Read-only CBIT checks on the status worker's COM connection.

    Apply below-900 C temperature criteria (zero is Good); never switch
    heaters, lasers, or power meters ON/OFF as part of periodic CBIT.
    Missing sensor-specific PLC fault bits cannot be inferred from a D read.
    """
    health = {key: 0 for key in CBIT_SENSOR_KEYS}
    if getattr(plc, "test_mode", False):
        return health

    try:
        temperatures = plc.read_device_block2("D3070", 8)
        health["turbulence_chamber_temp_sensor_ok"] = int(
            len(temperatures) == 8 and all(temperature_sensor_value_ok(value) for value in temperatures)
        )
    except Exception as error:
        print("[CBIT] 난류 챔버 온도계 읽기 실패:", error)

    # Alternative CBIT path uses the serial worker's health snapshot. Never
    # send *TST? from a CBIT check, and never require nonzero optical power.
    manager = PlcChecker._pm101_manager
    if manager is not None:
        try:
            health["power_meter_ok"] = int(all(
                manager.is_configured(name)
                and manager.cbit_healthy(name)
                for name in ("laser589", "laser1064")
            ))
        except Exception as error:
            print("[CBIT] 파워미터 측정 통신상태 조회 실패:", error)

    try:
        temperature = plc.read_device_block2("D3078", 1)
        health["aerosol_temp_sensor_ok"] = int(
            len(temperature) == 1 and temperature_sensor_value_ok(temperature[0])
        )
    except Exception as error:
        print("[CBIT] 수증기 온도계 읽기 실패:", error)

    return health
POWER_METER_STARTUP_DELAY_SEC = 0.5
POWER_METER_RESPONSE_TIMEOUT_SEC = 9.0  # 3 x 1 s *TST? and possible in-flight measurement
LASER_MEASUREMENT_RESPONSE_TIMEOUT_SEC = 12.0  # time budget for each 3-sample set
LASER_POWER_SAMPLE_COUNT = 3
LASER_POWER_MIN_DELTA_MW = 0.010
LASER_ON_STABILIZATION_SEC = 1.0
POWER_METER_POLL_INTERVAL_SEC = 0.1
FAN_TEST_OUTPUT_PERCENT = 20  # PBIT/IBIT에서 실제 FAN 출력 20%로 검사한다.
FAN_TEST_PLC_SCALE = 10      # UI 20% -> PLC 설정값 200 (난류/FOG 공통).
FAN_TEST_VALUE = FAN_TEST_OUTPUT_PERCENT * FAN_TEST_PLC_SCALE
FAN_STARTUP_DELAY_SEC = 1.0
FAN_RESPONSE_TIMEOUT_SEC = 3.0
FAN_POLL_INTERVAL_SEC = 0.1

# (이름, 설정 D, ON M, OFF M, RPM D). 모든 RPM은 2워드 DINT.
TURBULENCE_FAN_TEST_DEVICES = tuple(
    (f"{label}{i + 1}", f"D{set_base + i * 2}",
     f"M{on_base + i * 20}", f"M{on_base + i * 20 + 10}",
     f"D{rpm_base + i * 2}")
    for label, set_base, on_base, rpm_base in (
        ("H.FAN", 3000, 1045, 3020),
        ("C.FAN", 3100, 1205, 3120),
    )
    for i in range(8)
)
# 김서림방지장치 PBIT·IBIT 공통 검사: FOG FAN 1만 시험한다.
# FAN 2·3은 ON/OFF하지 않으며 D3136 (FAN 1 RPM) 비영점으로 판정.
# 원래 D3138 설정값은 _test_fan_rotation()에서 백업/복원한다.
ANTI_FOG_FAN_TEST_DEVICES = (
    ("FOG FAN 1", "D3138", "M1425", "M1435", "D3136"),
)

# 수증기 발생장치 PBIT/IBIT 실동작 검사.
# (이름, 발생량 설정 DINT, ON 명령 M, OFF 명령 M, PLC 실제 ON 상태 M)
# 기존 UI와 동일한 10배 스케일: 100.0% = DINT 1000.
FOG_GENERATOR_TEST_PERCENT = 100
FOG_GENERATOR_TEST_SCALE = 10
FOG_GENERATOR_TEST_VALUE = FOG_GENERATOR_TEST_PERCENT * FOG_GENERATOR_TEST_SCALE
FOG_GENERATOR_STARTUP_DELAY_SEC = 1.0
FOG_GENERATOR_RESPONSE_TIMEOUT_SEC = 3.0
FOG_GENERATOR_POLL_INTERVAL_SEC = 0.1
FOG_GENERATOR_TEST_DEVICES = (
    ("FOG 1", "D3200", "M1365", "M1375", "M1363"),
    ("FOG 2", "D3202", "M1385", "M1395", "M1383"),
    ("FOG 3", "D3204", "M1405", "M1415", "M1403"),
)

# 설정 영역만 시험하며 측정값/PV에는 쓰지 않는다.
# FOG 1/2/3은 설정값 왕복만으로 PASS 처리할 수 없어 별도 실동작 검사한다.
SETPOINT_TEST_GROUPS = {
    "turbulence_fan_ok": tuple(
        (f"D{n}", 2) for n in (*range(3000, 3016, 2), *range(3100, 3116, 2))
    ),
    "anti_fog_device_ok": (("D3048", 1), ("D3052", 1)),
}
POWER_METER_TEST_DEVICES = (
    ("589", "M1645", "M1655", "D3060"),
    ("1064", "M1665", "M1675", "D3062"),
)
PBIT_REFERENCE_LASER_DEVICES = (
    # 파장, 레이저 ON/OFF, 파워미터 ON/OFF, 측정 DINT
    ("589", "M1505", "M1515", "M1645", "M1655", "D3060"),
    ("1064", "M1485", "M1495", "M1665", "M1675", "D3062"),
)


# 독립 CBIT 경로의 통신 검사 주소. PBIT/IBIT의 M 읽기 검사와 분리한다.
# D 주소의 두 번째 값은 실제로 읽을 WORD 수이다.
CBIT_DEVICE_GROUPS = {
    "turbulence_comm_ok": {
        "m": (
            "M1005", "M1015", "M1025", "M1035",
            "M1745", "M1755",
            *(f"M{address}" for address in range(1045, 1360, 10)),
            "M1525", "M1535", "M1545", "M1555",
            "M1585", "M1595", "M1605", "M1615",
        ),
        "d": (
            *((f"D{address}", 2) for address in range(3000, 3016, 2)),
            *((f"D{address}", 2) for address in range(3020, 3036, 2)),
            ("D3042", 1), ("D3046", 1),
            *((f"D{address}", 1) for address in range(3070, 3078)),
            *((f"D{address}", 2) for address in range(3100, 3116, 2)),
            *((f"D{address}", 2) for address in range(3120, 3136, 2)),
            ("D3142", 1),
        ),
    },
    "aerosol_comm_ok": {
        "m": (
            *(f"M{address}" for address in range(1365, 1500, 10)),
            "M1505", "M1515",
            *(f"M{address}" for address in range(1645, 1720, 10)),
        ),
        "d": (
            *((f"D{address}", 1) for address in range(3048, 3056, 2)),
            ("D3060", 2), ("D3062", 2), ("D3078", 1),
            ("D3136", 2), ("D3138", 1),
            ("D3200", 2), ("D3202", 2), ("D3204", 2),
        ),
    },
}

# PBIT/IBIT 공통 주소 목록: 일반 그룹은 D 읽기만 사용한다.
# 예외: 수증기 발생장치는 ON 이후 M1363/M1383/M1403 상태를 별도로 읽는다.
# FAN/레이저/FOG 실동작 시험에 필요한 M 명령 쓰기는 별도 정의를 사용한다.
PBIT_DEVICE_GROUPS = {
    "turbulence_comm_ok": {"m": (), "d": CBIT_DEVICE_GROUPS["turbulence_comm_ok"]["d"]},
    "aerosol_comm_ok": {"m": (), "d": CBIT_DEVICE_GROUPS["aerosol_comm_ok"]["d"]},
    "turbulence_fan_ok": {
        "m": (),
        "d": (
            *((f"D{address}", 2) for address in range(3000, 3016, 2)),
            *((f"D{address}", 2) for address in range(3020, 3036, 2)),
            *((f"D{address}", 2) for address in range(3100, 3116, 2)),
            *((f"D{address}", 2) for address in range(3120, 3136, 2)),
        ),
    },
    "turbulence_heater_ok": {
        "m": (),
        "d": (("D3042", 1), ("D3046", 1)),
    },
    "turbulence_cooler_ok": {
        "m": (),
        "d": (("D3142", 1),),
    },
    "turbulence_chamber_temp_sensor_ok": {
        "m": (),
        "d": tuple((f"D{address}", 1) for address in range(3070, 3078)),
    },
    "reference_laser_ok": {
        "m": (),
        "d": (),
    },
    "power_meter_ok": {
        "m": (),
        "d": (("D3060", 2), ("D3062", 2)),
    },
    "water_vapor_generator_ok": {
        "m": (),  # 실제 ON 상태 M1363/M1383/M1403은 명령 후 별도 검사
        "d": (("D3200", 2), ("D3202", 2), ("D3204", 2)),
    },
    "aerosol_temp_sensor_ok": {
        "m": (),
        "d": (("D3078", 1),),
    },
    "anti_fog_device_ok": {
        "m": (),
        "d": (),
    },
}


# Main HMI PBIT detail list: only active, measured PBIT fields are shown.
# The display order groups modules; packet indices stay unchanged in build_pbit().
PBIT_DISPLAY_ITEMS = (
    ("난류모사모듈", "통신 상태", "turbulence_comm_ok"),
    ("난류모사모듈", "FAN 연결 상태", "turbulence_fan_ok"),
    ("난류모사모듈", "히터 연결 상태", "turbulence_heater_ok"),
    ("난류모사모듈", "쿨러 연결 상태", "turbulence_cooler_ok"),
    ("난류모사모듈", "챔버 온도계 연결 상태", "turbulence_chamber_temp_sensor_ok"),
    ("수증기/에어로졸모사모듈", "통신 상태", "aerosol_comm_ok"),
    ("수증기/에어로졸모사모듈", "기준 레이저 연결 상태", "reference_laser_ok"),
    ("수증기/에어로졸모사모듈", "파워미터 연결 상태", "power_meter_ok"),
    ("수증기/에어로졸모사모듈", "수증기 발생장치 연결 상태", "water_vapor_generator_ok"),
    ("수증기/에어로졸모사모듈", "온도계 연결 상태", "aerosol_temp_sensor_ok"),
    ("수증기/에어로졸모사모듈", "김서림 방지장치 연결 상태", "anti_fog_device_ok"),
)


class PlcChecker:
    # Assigned by EquipmentUI before running PBIT; no side effects if unconfigured.
    _pm101_manager = None

    @classmethod
    def register_pm101_manager(cls, manager):
        cls._pm101_manager = manager

    def _serial_meter_name(self, label):
        return "laser589" if str(label) == "589" else "laser1064"

    def _serial_meter_enabled(self, label, enabled):
        manager = self._pm101_manager
        name = self._serial_meter_name(label)
        if manager is not None and manager.is_configured(name):
            manager.set_enabled(name, enabled)

    def _wait_meter_selftest(self, label):
        """Wait for a fresh worker *TST? reply after the PLC power-on command.

        No COM configuration or serial timeout is FAIL, not a PLC D read fallback.
        The serial worker alone owns the COM port, so BIT never blocks Tk/PLC IO.
        """
        manager = self._pm101_manager
        name = self._serial_meter_name(label)
        if manager is None:
            # Isolated legacy checks without a serial manager use the D path.
            return None
        if not manager.is_configured(name):
            print(f"[BIT] PM101 {label} COM 포트 미설정: Fail", flush=True)
            return False
        # PBIT and IBIT use the same *TST? request. The serial worker never
        # sends a wavelength-setting command as part of diagnostics.
        request = getattr(manager, "request_self_test", None)
        if request is not None and not request(name):
            print(f"[BIT] PM101 {label} *TST? 요청 불가: Fail", flush=True)
            return False
        deadline = time.monotonic() + POWER_METER_RESPONSE_TIMEOUT_SEC
        while not self._cancelled():
            snap = manager.snapshot(name)
            if snap.get("test_ok") is not None:
                print(f"[BIT] PM101 {label} *TST?={snap.get('test_response')!r} "
                      f"{'PASS' if snap['test_ok'] is True else 'FAIL'}", flush=True)
                return snap["test_ok"] is True
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not self._wait_diagnostic(
                min(POWER_METER_POLL_INTERVAL_SEC, remaining)
            ):
                break
        print(f"[BIT] PM101 {label} *TST? 응답 없음: Fail", flush=True)
        return False

    def _read_meter_for_diagnostic(self, label, plc_address):
        manager = self._pm101_manager
        name = self._serial_meter_name(label)
        if manager is not None and manager.is_configured(name):
            value = manager.snapshot(name)["mw"]
            return 0.0 if value is None else value
        return self.plc.read_int32(plc_address)

    """
    PLC 상태를 읽어서 SICD ACM->OCE 상태 필드로 변환하는 모듈.

    SICD PBIT / IBIT / CBIT 규칙:
        0 = Good / 정상
        1 = Fail / 불량

    주의:
        PLC에서 1이 정상인지, 1이 불량인지는 현장 PLC 주소 정의에 따라 다름.
        이 방향은 plc_one_means_ok 값으로 설정함.
    """

    def __init__(
        self,
        plc_controller: PLCController,
        plc_one_means_ok: bool = True,
        initial_pbit_raw: Optional[Dict[str, int]] = None,
    ):
        """
        plc_one_means_ok=True:
            PLC raw bit 1 = 정상
            PLC raw bit 0 = 불량

        plc_one_means_ok=False:
            PLC raw bit 0 = 정상
            PLC raw bit 1 = 불량
        """

        self.plc_one_means_ok = plc_one_means_ok
        self.plc = plc_controller
        self._pbit_raw = dict(initial_pbit_raw) if initial_pbit_raw is not None else None
        self._cbit_raw: Dict[str, int] | None = None
        self._next_cbit_check_time = 0.0

    # ============================================================
    # 1. PLC 원본 값 읽기
    # ============================================================

    def pbit_results_complete(self) -> bool:
        """모든 사용 항목의 결과 확정 여부. Good/Fail 어느 쪽이든 완료다."""
        return self._pbit_raw is not None and all(
            key in self._pbit_raw and self._pbit_raw[key] in (0, 1)
            for key in PBIT_DEVICE_GROUPS
        )

    def run_pbit(self) -> List[int]:
        """최초 진단을 실행하고 이후 송신에 같은 결과를 사용한다."""
        if not self.pbit_results_complete():
            result = self.run_diagnostics(verify_fan_rotation=True)
            if self._cancelled():
                raise RuntimeError("PBIT 검사가 취소되어 전체 결과가 확정되지 않았습니다.")
            if not all(key in result and result[key] in (0, 1) for key in PBIT_DEVICE_GROUPS):
                raise RuntimeError("PBIT 항목별 검사 결과가 모두 수집되지 않았습니다.")
            # 검사 중간 결과는 게시하지 않고 모든 항목 확정 후 한 번에 보관.
            self._pbit_raw = dict(result)
        return self.build_pbit(self._pbit_raw)

    def run_ibit(self) -> List[int]:
        """명령마다 PBIT와 같은 실동작 시퀀스로 재점검한다.

        최초 PBIT 결과는 바꾸지 않으며, IBIT 결과만 새로 만든다.
        """
        return self.build_ibit(self.run_diagnostics(verify_fan_rotation=True))

    def _cancelled(self) -> bool:
        event = getattr(self.plc, "_diagnostic_cancel", None)
        return event is not None and event.is_set()

    def run_diagnostics(self, *, verify_fan_rotation: bool = False) -> Dict[str, int]:
        """설정값/온도/미터 진단. PBIT 경로는 FAN 회전과 두 파장 레이저도 검사."""
        with getattr(self.plc, "_diagnostic_lock", nullcontext()):
            raw = {key: 0 for key in PBIT_DEVICE_GROUPS}
            if self.plc.test_mode:
                # PLC가 없는 통신 시험에서는 가상 M/D 읽기·쓰기를 진단 성공으로
                # 간주하지 않는다. 사용 항목은 모두 불량으로 두고, Reserved만
                # build_pbit/build_ibit에서 규격값 0으로 유지한다.
                print("[BIT] PLC 미연결 시험 모드: 사용 진단 항목을 모두 불량으로 처리")
                return raw
            # 여러 BIT 그룹에 중복 등록된 D 주소는 같은 진단 회차에서
            # 한 번만 검사한다. BIT 수행 중 PLC 요청 부하를 줄이기 위한 것으로
            # 설정값 왕복/복원 및 센서·파워미터 실측 검사는 생략하지 않는다.
            read_cache: dict[tuple, bool] = {}
            for key, devices in PBIT_DEVICE_GROUPS.items():
                if self._cancelled():
                    return raw
                if key in ("turbulence_heater_ok", "turbulence_cooler_ok"):
                    continue  # 히터/쿨러는 현재온도(PV)만 읽어 자체 판정한다.
                if verify_fan_rotation and key in ("turbulence_comm_ok", "aerosol_comm_ok"):
                    continue  # PBIT 1·2번은 하위 BIT 결과만 종합한다.
                if key == "power_meter_ok" and self._pm101_manager is not None:
                    serial_devices = {
                        "laser589": "D3060", "laser1064": "D3062"
                    }
                    serial_addresses = {
                        address for meter, address in serial_devices.items()
                        if self._pm101_manager.is_configured(meter)
                    }
                    if serial_addresses:
                        devices = {**devices, "d": tuple(
                            pair for pair in devices["d"] if pair[0] not in serial_addresses
                        )}
                raw[key] = self._check_device_group(devices, read_cache)
            for key, devices in SETPOINT_TEST_GROUPS.items():
                if verify_fan_rotation and key in ("turbulence_fan_ok", "anti_fog_device_ok"):
                    continue  # PBIT 5·13번은 아래에서 ON/RPM/복원 검사한다.
                passed = bool(raw[key])
                # 일부 실패에도 나머지를 검사하고 각 복원 처리는 항상 실행한다.
                for address, words in devices:
                    if self._cancelled():
                        return {name: 0 for name in raw}
                    if not self._test_setpoint(address, words):
                        passed = False
                raw[key] = int(passed)
            # Heater connection is decided by D3042/D3046 PV only.
            # D3040/D3044 setpoints are never read, written or restored by BIT.
            raw["turbulence_heater_ok"] = int(self._test_turbulence_heater_currents())
            raw["turbulence_cooler_ok"] = int(self._test_turbulence_cooler_current())
            if verify_fan_rotation:
                for key, devices in (
                    ("turbulence_fan_ok", TURBULENCE_FAN_TEST_DEVICES),
                    ("anti_fog_device_ok", ANTI_FOG_FAN_TEST_DEVICES),
                ):
                    if self._cancelled():
                        return {name: 0 for name in raw}
                    rotation_ok = self._test_fan_rotation(devices)
                    # 김서림 PBIT는 열선 주소 대신 시험한 FAN 주소/응답으로 판정.
                    raw[key] = int(rotation_ok and (
                        bool(raw[key]) if key == "turbulence_fan_ok" else True
                    ))
            raw["turbulence_chamber_temp_sensor_ok"] = self._test_temperatures_below_900(
                tuple(f"D{n}" for n in range(3070, 3078))
            )
            raw["aerosol_temp_sensor_ok"] = self._test_temperatures_below_900(("D3078",))
            if verify_fan_rotation:
                laser_ok, meter_ok = self._test_reference_lasers_and_power_meters()
                raw["reference_laser_ok"] = int(bool(raw["reference_laser_ok"]) and laser_ok)
                raw["power_meter_ok"] = int(bool(raw["power_meter_ok"]) and meter_ok)
            else:
                meter_results = []
                for name, on_address, off_address, measurement in POWER_METER_TEST_DEVICES:
                    if self._cancelled():
                        meter_results.append(False)
                        continue
                    meter_results.append(self._test_power_meter(
                        name, on_address, off_address, measurement
                    ))
                raw["power_meter_ok"] = int(bool(raw["power_meter_ok"]) and all(meter_results))
            if verify_fan_rotation:
                # 다른 BIT 항목과 별도로 FOG 1~3을 모두 100%로 시험 구동한다.
                # D 설정값 왕복 성공만으로는 정상 판정하지 않는다.
                raw["water_vapor_generator_ok"] = int(
                    bool(raw["water_vapor_generator_ok"])
                    and self._test_fog_generator_connection()
                )
            raw["turbulence_comm_ok"] = int((verify_fan_rotation or bool(raw["turbulence_comm_ok"])) and all(
                raw[key] for key in (
                    "turbulence_fan_ok", "turbulence_heater_ok", "turbulence_cooler_ok",
                    "turbulence_chamber_temp_sensor_ok",
                )
            ))
            raw["aerosol_comm_ok"] = int((verify_fan_rotation or bool(raw["aerosol_comm_ok"])) and all(
                raw[key] for key in (
                    "reference_laser_ok", "power_meter_ok", "water_vapor_generator_ok",
                    "aerosol_temp_sensor_ok", "anti_fog_device_ok",
                )
            ))
            # Display the same 0=Good, 1=Fail values the ICD PBIT/IBIT
            # packets contain. Keep the internal positive-good flags unchanged
            # because they are still needed to aggregate diagnostic results.
            print("[BIT] 항목별 결과 (ICD 0=양호, 1=불량):",
                  self.diagnostic_results_icd(raw), flush=True)
            return raw

    def _collect_laser_power_samples(self, name, measurement, *, sampled_after):
        """Collect 3 *different* PM101 samples (mW), not 3 reads of one cached value.

        The serial worker is the sole COM-port owner. During a real run each
        snapshot includes the MEAS:POW? completion timestamp, so repeated
        snapshots are ignored until that timestamp advances. The PLC-only
        fallback is retained for isolated tests and uses DINT mW x 1000.
        """
        samples = []
        last_update = sampled_after
        deadline = time.monotonic() + LASER_MEASUREMENT_RESPONSE_TIMEOUT_SEC
        channel = self._serial_meter_name(name)
        manager = self._pm101_manager
        serial_mode = manager is not None
        while len(samples) < LASER_POWER_SAMPLE_COUNT and not self._cancelled():
            try:
                if serial_mode:
                    if not manager.is_configured(channel):
                        break  # a configured manager must not fall back to stale PLC data
                    snap = manager.snapshot(channel)
                    value = snap.get('mw')
                    updated = snap.get('updated')
                    fresh = (updated is not None and updated > last_update)
                    if fresh and value is not None and math.isfinite(value) and value >= 0.0:
                        samples.append(float(value))
                        last_update = updated
                else:
                    # PLC D3060/D3062 are mW x 1000, not directly mW.
                    value = self.plc.read_int32(measurement) / 1000.0
                    if math.isfinite(value) and value >= 0.0:
                        samples.append(value)
            except (TypeError, ValueError, OverflowError) as error:
                print(f"[BIT laser] {name} invalid sample: {error}")
            if len(samples) >= LASER_POWER_SAMPLE_COUNT:
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not self._wait_diagnostic(
                min(POWER_METER_POLL_INTERVAL_SEC, remaining)
            ):
                break
        if len(samples) != LASER_POWER_SAMPLE_COUNT:
            print(f"[BIT laser] {name} sample timeout: {len(samples)}/{LASER_POWER_SAMPLE_COUNT}")
            return None
        return samples

    def _test_reference_lasers_and_power_meters(self) -> tuple[bool, bool]:
        """PBIT/IBIT: PM101 self-tests, then sequential OFF/ON delta tests.

        For each laser: OFF 3 fresh samples -> laser ON -> 1 second settle ->
        ON 3 fresh samples -> median(ON)-median(OFF) >= 0.010 mW.
        Only one reference laser is ON at a time. Every attempted output is
        switched OFF, including failures and cancellation. Power meters remain
        ON after BIT for continuous self-test/CBIT. No PM101 wavelength setting
        is sent from BIT.
        """
        laser_results = []
        meter_results = []
        attempted_lasers = []
        ready_channels = []
        laser_cleanup_ok = True
        laser_outputs_safe = True
        try:
            # Preserve current meter-first test sequence for both channels.
            for name, laser_on, laser_off, meter_on, meter_off, measurement in PBIT_REFERENCE_LASER_DEVICES:
                meter_started = False
                meter_good = False
                try:
                    if not self._cancelled():
                        self.plc.set_device(meter_off, 0)
                        self.plc.set_device(meter_on, 1)
                        self._serial_meter_enabled(name, True)
                        meter_started = True
                        selftest = self._wait_meter_selftest(name)
                        if selftest is None:  # legacy PLC-only fixture
                            if self._wait_diagnostic(POWER_METER_STARTUP_DELAY_SEC):
                                meter_good = self._read_meter_for_diagnostic(name, measurement) > 0
                        else:
                            meter_good = selftest
                        print(f"[BIT meter] {name}: {'PASS' if meter_good else 'FAIL'}")
                except Exception as error:
                    print(f"[BIT meter] {name} check failed: {error}")
                meter_results.append(meter_good)
                ready_channels.append((name, laser_on, laser_off, measurement, meter_started))

            # Explicitly ensure BOTH reference lasers are OFF before baselines.
            # A failure here forbids turning either laser ON for this test.
            for name, laser_on, laser_off, _, _ in ready_channels:
                for address, value in ((laser_on, 0), (laser_off, 1)):
                    try:
                        self.plc.set_device(address, value)
                    except Exception as error:
                        laser_outputs_safe = False
                        laser_cleanup_ok = False
                        print(f"[BIT laser] {name} initial OFF failed ({address}): {error}")

            for name, laser_on, laser_off, measurement, meter_started in ready_channels:
                laser_good = False
                started = False
                if not laser_outputs_safe or self._cancelled() or not meter_started:
                    laser_results.append(False)
                    continue
                try:
                    # No laser is on while its OFF baseline is measured.
                    baseline_after = time.monotonic()
                    off_samples = self._collect_laser_power_samples(
                        name, measurement, sampled_after=baseline_after)
                    if off_samples is not None and not self._cancelled():
                        attempted_lasers.append((laser_on, laser_off))
                        started = True
                        self.plc.set_device(laser_off, 0)
                        self.plc.set_device(laser_on, 1)
                        if self._wait_diagnostic(LASER_ON_STABILIZATION_SEC):
                            on_after = time.monotonic()
                            on_samples = self._collect_laser_power_samples(
                                name, measurement, sampled_after=on_after)
                            if on_samples is not None:
                                off_median = statistics.median(off_samples)
                                on_median = statistics.median(on_samples)
                                delta = on_median - off_median
                                laser_good = delta + 1e-9 >= LASER_POWER_MIN_DELTA_MW
                                print(f"[BIT laser] {name} OFF={off_median:.3f}mW "
                                      f"ON={on_median:.3f}mW dP={delta:.3f}mW "
                                      f"(min={LASER_POWER_MIN_DELTA_MW:.3f}mW) "
                                      f"{'PASS' if laser_good else 'FAIL'}")
                except Exception as error:
                    print(f"[BIT laser] {name} check failed: {error}")
                finally:
                    # Crucial: OFF this laser *before* next laser's baseline.
                    if started:
                        for address, value in ((laser_on, 0), (laser_off, 1)):
                            try:
                                self.plc.set_device(address, value)
                            except Exception as error:
                                laser_cleanup_ok = False
                                laser_outputs_safe = False
                                laser_good = False
                                print(f"[BIT laser] {name} OFF failed ({address}): {error}")
                laser_results.append(laser_good)
        finally:
            # Reissue OFF for both channels on all exit paths, including errors.
            for name, on, off, _, _ in ready_channels:
                for address, value in ((on, 0), (off, 1)):
                    try:
                        self.plc.set_device(address, value)
                    except Exception as error:
                        laser_cleanup_ok = False
                        print(f"[BIT laser] final OFF failed ({address}): {error}")
            # Keep both powered PM101 channels ON for the next CBIT poll.
            # Explicit UI OFF, emergency and PowerDown still override this.
        active = not self._cancelled()
        return (
            active and len(laser_results) == 2 and all(laser_results) and laser_cleanup_ok,
            active and len(meter_results) == 2 and all(meter_results),
        )

    def _test_fog_generator_connection(self) -> bool:
        """FOG 1~3: DINT 1000(100%) -> ON -> 각 M 상태 == 1 -> OFF/복원.

        단순 D 설정값 왕복 성공은 연결상태의 정상 판정 근거가 아니다.
        취소/명령 실패/타임아웃에서도 ON을 해제하고 기존 설정값을 복원한다.
        """
        originals = {}
        attempted = []
        feedback_ok = False
        cleanup_ok = True
        last_status = {}
        try:
            # 일반 PLC 상태 읽기가 FOG 임시 시험값을 가져가지 않도록 보호한다.
            # 대기 시간에는 PLC 잠금을 유지하지 않는다.
            with getattr(self.plc, "_diagnostic_snapshot_lock", nullcontext()):
                with getattr(self.plc, "_lock", nullcontext()):
                    for name, setting, _, _, _ in FOG_GENERATOR_TEST_DEVICES:
                        if self._cancelled():
                            return False
                        words = self.plc.read_device_block2(setting, 2)
                        if len(words) != 2:
                            raise ValueError(f"{name} {setting} 백업 실패")
                        originals[setting] = [int(value) & 0xFFFF for value in words]
                    for name, setting, _, _, _ in FOG_GENERATOR_TEST_DEVICES:
                        if self._cancelled():
                            return False
                        self.plc.write_device_block2(setting, [FOG_GENERATOR_TEST_VALUE, 0])
                        readback = self.plc.read_device_block2(setting, 2)
                        if [int(value) & 0xFFFF for value in readback] != [FOG_GENERATOR_TEST_VALUE, 0]:
                            raise ValueError(f"{name} {setting} 100% 설정 확인 실패")
                    for name, _, on_address, off_address, _ in FOG_GENERATOR_TEST_DEVICES:
                        if self._cancelled():
                            return False
                        # OFF 명령 0 -> ON 명령 1: 기존 FOG 버튼과 동일한 명령 주소.
                        attempted.append((name, on_address, off_address))
                        self.plc.set_device(off_address, 0)
                        self.plc.set_device(on_address, 1)
            if self._wait_diagnostic(FOG_GENERATOR_STARTUP_DELAY_SEC):
                deadline = time.monotonic() + FOG_GENERATOR_RESPONSE_TIMEOUT_SEC
                while not self._cancelled():
                    # 실제 운전 상태는 히터 M1003/M1023처럼 GetDevice(M)으로 읽는다.
                    last_status = {
                        status_address: int(self.plc.get_device(status_address))
                        for _, _, _, _, status_address in FOG_GENERATOR_TEST_DEVICES
                    }
                    if all(value == 1 for value in last_status.values()):
                        feedback_ok = True
                        break
                    remaining = deadline - time.monotonic()
                    if remaining <= 0 or not self._wait_diagnostic(
                        min(FOG_GENERATOR_POLL_INTERVAL_SEC, remaining)
                    ):
                        break
        except Exception as error:
            print(f"[BIT] 수증기 발생장치 FOG 검사 실패: {error}")
        finally:
            for name, on_address, off_address in attempted:
                # 개별 오류가 나도 다른 FOG OFF/복원을 계속 진행한다.
                for address, value in ((on_address, 0), (off_address, 1)):
                    try:
                        self.plc.set_device(address, value)
                    except Exception as error:
                        cleanup_ok = False
                        print(f"[BIT] {name} OFF 실패 ({address}): {error}")
            with getattr(self.plc, "_diagnostic_snapshot_lock", nullcontext()):
                with getattr(self.plc, "_lock", nullcontext()):
                    for setting, words in originals.items():
                        try:
                            self.plc.write_device_block2(setting, words)
                            restored = self.plc.read_device_block2(setting, len(words))
                            if [int(value) & 0xFFFF for value in restored] != words:
                                raise ValueError("기존 발생량 복원 검증 불일치")
                        except Exception as error:
                            cleanup_ok = False
                            print(f"[BIT] {setting} 발생량 복원 실패: {error}")
        passed = feedback_ok and cleanup_ok and not self._cancelled()
        print(f"[BIT] 수증기 발생장치 FOG 상태 {last_status}: "
              f"{'양호' if passed else '불량'} (100% 구동 후 M 상태 1 확인, OFF/복원)")
        return passed

    def _test_fan_rotation(self, devices) -> bool:
        """원래 D값 보관 -> 출력 20% (PLC 값 200) -> FAN ON -> RPM 비영점 -> OFF/복원.

        실패·시간초과·진단취소에도 이미 시도한 FAN의 OFF와 설정값 복원을
        각각 수행한다. 긴 기동 대기 중에는 상태 읽기 잠금을 잡지 않는다.
        """
        original = {}
        attempted = []
        passed = False
        cleanup_ok = True
        try:
            with getattr(self.plc, "_diagnostic_snapshot_lock", nullcontext()):
                with getattr(self.plc, "_lock", nullcontext()):
                    for _, setting, _, _, _ in devices:
                        if self._cancelled():
                            return False
                        if setting not in original:
                            # FOG FAN 1의 D3138은 1워드 설정값이다.
                            # 다른 난류 FAN 설정값은 기존 2워드 DINT로 유지한다.
                            word_count = 1 if setting == "D3138" else 2
                            words = self.plc.read_device_block2(setting, word_count)
                            if len(words) != word_count:
                                raise ValueError(f"{setting} 설정값 백업 실패")
                            original[setting] = [int(v) & 0xFFFF for v in words]
                    for setting, saved_words in original.items():
                        if self._cancelled():
                            return False
                        test_words = [FAN_TEST_VALUE] + [0] * (len(saved_words) - 1)
                        self.plc.write_device_block2(setting, test_words)
                        words = self.plc.read_device_block2(setting, len(test_words))
                        if [int(v) & 0xFFFF for v in words] != test_words:
                            raise ValueError(f"{setting} 시험값 검증 실패")
                    for name, _, on, off, _ in devices:
                        if self._cancelled():
                            return False
                        attempted.append((name, on, off))
                        self.plc.set_device(off, 0)
                        self.plc.set_device(on, 1)
            if self._wait_diagnostic(FAN_STARTUP_DELAY_SEC):
                deadline = time.monotonic() + FAN_RESPONSE_TIMEOUT_SEC
                rpm_devices = tuple(dict.fromkeys(device[4] for device in devices))
                while not self._cancelled():
                    # 각 RPM이 같은 읽기 회차에서 모두 비영점이어야 통과한다.
                    values = {address: self.plc.read_int32(address) for address in rpm_devices}
                    if all(value != 0 for value in values.values()):
                        passed = True
                        print("[PBIT] FAN RPM 확인:", values)
                        break
                    remaining = deadline - time.monotonic()
                    if remaining <= 0 or not self._wait_diagnostic(
                        min(FAN_POLL_INTERVAL_SEC, remaining)
                    ):
                        break
        except Exception as error:
            print(f"[PBIT] FAN 검사 실패: {error}")
        finally:
            for name, on, off in attempted:
                for address, value in ((on, 0), (off, 1)):
                    try:
                        self.plc.set_device(address, value)
                    except Exception as error:
                        cleanup_ok = False
                        print(f"[PBIT] {name} OFF 실패 ({address}): {error}")
            with getattr(self.plc, "_diagnostic_snapshot_lock", nullcontext()):
                with getattr(self.plc, "_lock", nullcontext()):
                    for setting, words in original.items():
                        try:
                            self.plc.write_device_block2(setting, words)
                            restored = self.plc.read_device_block2(setting, len(words))
                            if [int(v) & 0xFFFF for v in restored] != words:
                                raise ValueError("설정값 복원 검증 불일치")
                        except Exception as error:
                            cleanup_ok = False
                            print(f"[PBIT] {setting} 복원 실패: {error}")
        return passed and cleanup_ok and not self._cancelled()

    def _test_setpoint(self, address: str, word_count: int) -> bool:
        """기존 WORD 전체 보관 -> 값 1 쓰기/검증 -> WORD 전체 복원/검증."""
        # 상태 읽기 COM은 별도 I/O 잠금을 사용하므로, 이 짧은 구간만
        # 스냅샷용 잠금으로 보호한다. 사용자 PLC 쓰기는 기존 _lock으로 보호.
        with getattr(self.plc, "_diagnostic_snapshot_lock", nullcontext()):
            return self._test_setpoint_transaction(address, word_count)

    def _test_setpoint_transaction(self, address: str, word_count: int) -> bool:
        """원래 값 복원까지 연속으로 수행하는 설정값 검사 트랜잭션."""
        passed = False
        original = None
        with getattr(self.plc, "_lock", nullcontext()):
            try:
                original = self.plc.read_device_block2(address, word_count)
                if len(original) != word_count:
                    raise ValueError("설정값 백업 워드 수 불일치")
                original = [int(v) & 0xFFFF for v in original]
                test_words = [1] + [0] * (word_count - 1)
                if self._cancelled():
                    return False
                self.plc.write_device_block2(address, test_words)
                received = self.plc.read_device_block2(address, word_count)
                passed = [int(v) & 0xFFFF for v in received] == test_words
            except Exception as error:
                print(f"[BIT] {address} 쓰기/읽기 실패: {error}")
            finally:
                if original is not None and len(original) == word_count:
                    try:
                        self.plc.write_device_block2(address, original)
                        restored = self.plc.read_device_block2(address, word_count)
                        if [int(v) & 0xFFFF for v in restored] != original:
                            raise ValueError("기존 설정값 복원 검증 불일치")
                    except Exception as error:
                        passed = False
                        print(f"[BIT] {address} 기존 설정값 복원 실패: {error}")
        print(f"[BIT] {address}: {'양호' if passed else '불량'} (설정값 왕복/복원)")
        return passed

    def _test_turbulence_heater_currents(self) -> bool:
        """Check both heater PVs without changing outputs or setpoints.

        The two PLC words are 0.1 C each; missing/failed readings are Fail.
        """
        passed = True
        for address in HEATER_CURRENT_TEMPERATURE_ADDRESSES:
            try:
                if self._cancelled():
                    return False
                words = self.plc.read_device_block2(address, 1)
                if len(words) != 1:
                    raise ValueError("히터 현재온도 읽기 워드 수 불일치")
                raw = int(words[0])
                good = heater_current_temperature_ok(raw)
                print(
                    f"[BIT] 히터 현재온도 {address}: {raw / TEMPERATURE_PLC_SCALE:g}℃ "
                    f"({'양호' if good else '불량'}; 0℃ 또는 520℃ 이상 Fail)"
                )
            except Exception as error:
                good = False
                print(f"[BIT] 히터 현재온도 {address} 읽기 실패: {error}")
            passed = passed and good
        return passed

    def _test_turbulence_cooler_current(self) -> bool:
        """쿨러 연결상태: D3142 현재온도 0이면 Fail, 비영점이면 Good.

        설정온도 D3140은 진단용으로 읽거나 쓰거나 복원하지 않는다.
        """
        if self._cancelled():
            return False
        try:
            words = self.plc.read_device_block2("D3142", 1)
            if len(words) != 1:
                raise ValueError("쿨러 현재온도 읽기 워드 수 불일치")
            raw = int(words[0])
            good = raw != 0
            print(f"[BIT] 쿨러 현재온도 D3142={raw}: {'양호' if good else '불량'} (0이면 Fail)")
            return good and not self._cancelled()
        except Exception as error:
            print(f"[BIT] 쿨러 현재온도 D3142 읽기 실패: {error}")
            return False

    def _test_temperatures_below_900(self, addresses) -> int:
        passed = True
        for address in addresses:
            try:
                good = not self._cancelled() and temperature_sensor_value_ok(self.plc.get_device(address))
            except Exception as error:
                good = False
                print(f"[BIT] 온도계 {address} 읽기 실패: {error}")
            passed = passed and good
            print(f"[BIT] 온도계 {address}: {'양호' if good else '불량'} (900℃ 이상 Fail)")
        return int(passed)

    # Backward-compatible name; the actual criterion is now temperature < 900 C.
    _test_nonzero_temperatures = _test_temperatures_below_900

    def _wait_diagnostic(self, seconds: float) -> bool:
        event = getattr(self.plc, "_diagnostic_cancel", None)
        if event is not None:
            return not event.wait(seconds)
        time.sleep(seconds)
        return True

    def _test_power_meter(self, name, on_address, off_address, measurement) -> bool:
        """PLC ON -> PM101 *TST?; keep ON for later BIT/CBIT."""
        passed = False
        try:
            with getattr(self.plc, "_lock", nullcontext()):
                if self._cancelled():
                    return False
                self.plc.set_device(off_address, 0)
                self.plc.set_device(on_address, 1)
                self._serial_meter_enabled(name, True)
            if self._wait_diagnostic(POWER_METER_STARTUP_DELAY_SEC):
                selftest = self._wait_meter_selftest(name)
                if selftest is not None:
                    passed = selftest
                else:
                    # Only retained for isolated legacy PLC-only test fixtures.
                    deadline = time.monotonic() + POWER_METER_RESPONSE_TIMEOUT_SEC
                    while not self._cancelled():
                        value = self._read_meter_for_diagnostic(name, measurement)
                        if value > 0:
                            passed = True
                            break
                        remaining = deadline - time.monotonic()
                        if remaining <= 0 or not self._wait_diagnostic(
                            min(POWER_METER_POLL_INTERVAL_SEC, remaining)
                        ):
                            break
        except Exception as error:
            print(f"[BIT] 파워미터 {name} 검사 실패: {error}")
        # PM101 stays powered/serial-enabled after diagnostics, including
        # a failed self-test, so the next BIT can retry without power cycling.
        if self._cancelled():
            passed = False
        print(f"[BIT] 파워미터 {name}: {'양호' if passed else '불량'} (전원 유지)")
        return passed

    def read_raw(
        self,
        cbit_communication_ok: Optional[bool] = None,
        cbit_sensor_status: Optional[Dict[str, int]] = None,
        cbit_suspended: bool = False,
    ) -> Dict[str, int]:
        """Keep initial PBIT latched; refresh read-only sensor CBIT at 1 Hz.

        The normal UI/OCE path supplies a cached sensor result so the 30 Hz
        UDP sender never performs direct PLC I/O. During IBIT the last CBIT
        result is held without any new self-test.
        """
        if not self.pbit_results_complete():
            self.run_pbit()

        now = time.monotonic()
        if self._cbit_raw is None:
            self._cbit_raw = {key: 0 for key in CBIT_SENSOR_KEYS}
        if not cbit_suspended and now >= self._next_cbit_check_time:
            if cbit_sensor_status is not None:
                # The sensor provider already applies its bounded raw-sample
                # TTL (10 s for temperatures, 3 s for serial metering). A
                # transient PLC heartbeat gap must not erase verified normal
                # temperature readings. Communication is reported separately.
                status = {
                    key: int(cbit_sensor_status.get(key) in (True, 1))
                    for key in CBIT_SENSOR_KEYS
                }
                if cbit_communication_ok is False:
                    # Do not certify meter status from a disconnected PLC.
                    status["power_meter_ok"] = 0
            elif cbit_communication_ok is False:
                status = {key: 0 for key in CBIT_SENSOR_KEYS}
            elif cbit_communication_ok is None:
                # Standalone checker without UI: run at most 1 check per second.
                status = read_cbit_sensor_status(self.plc)
            else:
                # Communications alone cannot establish sensor connectivity.
                status = {key: 0 for key in CBIT_SENSOR_KEYS}
            self._cbit_raw = status
            self._next_cbit_check_time = now + CBIT_CHECK_INTERVAL_SEC

        return {
            # ----------------------------------------------------
            # PBIT / IBIT / CBIT 정상/불량 판단용 값
            # ----------------------------------------------------
            **self._pbit_raw,
            **{f"cbit_{key}": self._cbit_raw[key] for key in CBIT_SENSOR_KEYS},

            # ----------------------------------------------------
            # PowerDown
            # ----------------------------------------------------
            # 상태 주소가 확정되지 않은 항목은 PLC에서 임의 주소를 읽지 않는다.
            "powerdown_ready_running": 0,
            "powerdown_ready_done": 0,
            "turbulence_ready_running": 0,
            "turbulence_ready_done": 0,
            "turbulence_countdown_sec": 0,
            "aerosol_ready_running": 0,
            "aerosol_ready_done": 0,
            "aerosol_dynamic_control": 0,
            "aerosol_static_control": 0,
            "emergency_stop_pressed": 0,
            "emergency_stop_running": 0,
            "emergency_stop_done": 0,
        }

    def _check_device_group(
        self,
        devices: Dict[str, object],
        read_cache: Optional[dict[tuple, bool]] = None,
    ) -> int:
        """M/D 통신 확인. 캐시는 같은 PBIT/IBIT 검사 회차에서만 쓴다."""

        if self.plc.test_mode:
            # CBIT도 실제 PLC 응답이 없으므로 통신 불량으로 처리한다.
            return 0

        try:
            for address in devices["m"]:
                cache_key = ("M", address)
                if read_cache is None or cache_key not in read_cache:
                    try:
                        self.plc.get_device(address)
                        good = True
                    except Exception:
                        good = False
                    if read_cache is not None:
                        read_cache[cache_key] = good
                else:
                    good = read_cache[cache_key]
                if not good:
                    return 0

            for start_address, word_count in devices["d"]:
                word_count = int(word_count)
                cache_key = ("D", start_address, word_count)
                if read_cache is None or cache_key not in read_cache:
                    try:
                        values = self.plc.read_device_block2(start_address, word_count)
                        good = len(values) == word_count
                    except Exception:
                        good = False
                    if read_cache is not None:
                        read_cache[cache_key] = good
                else:
                    good = read_cache[cache_key]
                if not good:
                    return 0
        except Exception:
            return 0

        return 1

    # ============================================================
    # 2. 공통 변환 함수
    # ============================================================

    def diagnostic_results_icd(self, raw: Dict[str, int]) -> Dict[str, int]:
        """ICD-facing names and bit values for every active PBIT/IBIT item.

        The internal diagnostic flags are 1=passed and 0=failed, but any
        user-facing BIT log must instead print ICD values (0=Good, 1=Fail).
        The actual packet conversion uses good_fail_bit() as well.
        """
        return {
            key: self.good_fail_bit(raw.get(key, 0))
            for key in PBIT_DEVICE_GROUPS
        }

    def good_fail_bit(self, raw_value: int) -> int:
        """
        PLC 정상/불량 값을 SICD PBIT/IBIT/CBIT 값으로 변환.

        리턴:
            0 = Good / 정상
            1 = Fail / 불량
        """

        try:
            raw_value = int(raw_value)
        except Exception:
            # 이상한 값이면 안전하게 Fail 처리
            return 1

        if raw_value not in (0, 1):
            # 0/1이 아닌 값도 안전하게 Fail 처리
            return 1

        if self.plc_one_means_ok:
            # PLC 1 = 정상
            is_good = raw_value == 1
        else:
            # PLC 0 = 정상
            is_good = raw_value == 0

        return 0 if is_good else 1

    @staticmethod
    def flag_on(raw: Dict[str, int], key: str) -> bool:
        """
        동작 상태 플래그 확인용.

        여기서는 PLC 값 1이면 ON으로 판단.
        예:
            ibit_running = 1
            ibit_done = 1
        """

        try:
            return int(raw.get(key, 0)) == 1
        except Exception:
            return False

    @staticmethod
    def u8(value: int, default: int = 0) -> int:
        """
        UINT8 범위로 제한.
        0~255
        """

        try:
            value = int(value)
        except Exception:
            value = default

        return max(0, min(255, value))

    @staticmethod
    def u16(value: int, default: int = 0) -> int:
        """
        UINT16 범위로 제한.
        0~65535
        """

        try:
            value = int(value)
        except Exception:
            value = default

        return max(0, min(65535, value))

    # ============================================================
    # 3. PBIT 생성
    # ============================================================

    def build_pbit(self, raw: Dict[str, int]) -> List[int]:
        """
        PBIT 16 byte 생성.

        각 항목:
            0 = 정상
            1 = 불량
        """

        return [
            self.good_fail_bit(raw.get("turbulence_comm_ok", 0)),                 # 0 난류모사모듈 통신상태
            self.good_fail_bit(raw.get("aerosol_comm_ok", 0)),                    # 1 수증기/에어로졸모사모듈 통신상태
            0,  # 2 reserved (온도모사모듈 항목 미사용)
            0,                                                                    # 3 reserved

            self.good_fail_bit(raw.get("turbulence_fan_ok", 0)),                  # 4 난류모사모듈 팬 연결상태
            self.good_fail_bit(raw.get("turbulence_heater_ok", 0)),               # 5 난류모사모듈 히터 연결상태
            self.good_fail_bit(raw.get("turbulence_cooler_ok", 0)),               # 6 난류모사모듈 쿨러 연결상태
            self.good_fail_bit(raw.get("turbulence_chamber_temp_sensor_ok", 0)),  # 7 난류모사 챔버 온도계 연결상태

            self.good_fail_bit(raw.get("reference_laser_ok", 0)),                 # 8 수증기/에어로졸모사모듈 기준레이저 연결상태
            self.good_fail_bit(raw.get("power_meter_ok", 0)),                     # 9 수증기/에어로졸모사모듈 파워미터 연결상태
            self.good_fail_bit(raw.get("water_vapor_generator_ok", 0)),           # 10 수증기/에어로졸모사모듈 수증기 발생장치 연결상태
            self.good_fail_bit(raw.get("aerosol_temp_sensor_ok", 0)),             # 11 수증기/에어로졸모사모듈 온도계 연결상태

            self.good_fail_bit(raw.get("anti_fog_device_ok", 0)),                 # 12 수증기/에어로졸모사모듈 김서림 방지 장치 연결상태
            0,  # 13 reserved (온도모사모듈 항목 미사용)
            0,                                                                    # 14 reserved
            0,                                                                    # 15 reserved
        ]

    # ============================================================
    # 4. IBIT 생성
    # ============================================================

    def build_ibit(self, raw: Dict[str, int]) -> List[int]:
        """
        IBIT 16 byte 생성.

        각 항목:
            0 = 정상
            1 = 불량
        """

        return [
            self.good_fail_bit(raw.get("turbulence_comm_ok", 0)),                 # 0 난류모사모듈 통신상태
            self.good_fail_bit(raw.get("aerosol_comm_ok", 0)),                    # 1 수증기/에어로졸모사모듈 통신상태
            0,  # 2 reserved (온도모사모듈 항목 미사용)
            0,                                                                    # 3 reserved

            self.good_fail_bit(raw.get("turbulence_fan_ok", 0)),                  # 4 난류모사모듈 팬 연결상태
            self.good_fail_bit(raw.get("turbulence_heater_ok", 0)),               # 5 난류모사모듈 히터 연결상태
            self.good_fail_bit(raw.get("turbulence_cooler_ok", 0)),               # 6 난류모사모듈 쿨러 연결상태
            self.good_fail_bit(raw.get("turbulence_chamber_temp_sensor_ok", 0)),  # 7 난류모사 챔버 온도계 연결상태

            self.good_fail_bit(raw.get("reference_laser_ok", 0)),                 # 8 수증기/에어로졸모사모듈 기준레이저 연결상태
            self.good_fail_bit(raw.get("power_meter_ok", 0)),                     # 9 수증기/에어로졸모사모듈 파워미터 연결상태
            self.good_fail_bit(raw.get("water_vapor_generator_ok", 0)),           # 10 수증기/에어로졸모사모듈 수증기 발생장치 연결상태
            self.good_fail_bit(raw.get("aerosol_temp_sensor_ok", 0)),             # 11 수증기/에어로졸모사모듈 온도계 연결상태

            self.good_fail_bit(raw.get("anti_fog_device_ok", 0)),                 # 12 수증기/에어로졸모사모듈 김서림 방지 장치 연결상태
            0,  # 13 reserved (온도모사모듈 항목 미사용)
            0,  # 14 reserved (온도모사모듈 항목 미사용)
            0,                                                                    # 15 reserved
        ]

    # ============================================================
    # 5. CBIT 생성
    # ============================================================

    def build_cbit(self, raw: Dict[str, int]) -> List[int]:
        """
        CBIT 4 byte 생성.

        각 항목:
            0 = 정상
            1 = 불량
        """

        return [
            self.good_fail_bit(raw.get("cbit_turbulence_chamber_temp_sensor_ok", 0)),  # 0 난류 챔버 온도계
            self.good_fail_bit(raw.get("cbit_power_meter_ok", 0)),                    # 1 수증기 파워미터 589/1064
            self.good_fail_bit(raw.get("cbit_aerosol_temp_sensor_ok", 0)),            # 2 수증기 온도계
            0,                                                                    # 3 reserved
        ]

    # ============================================================
    # 6. PBIT / IBIT / CBIT 외의 나머지 상태값 생성
    # ============================================================

    def build_runtime_status(self, cmd: Dict[str, int], raw: Dict[str, int]) -> Dict[str, int]:
        """
        OCE가 보낸 명령 cmd와 PLC raw 값을 보고
        ACM->OCE 상태 필드를 생성.

        cmd:
            OCE -> ACM 20 byte 명령을 unpack한 값

        raw:
            PLC에서 읽은 현재 상태값
        """

        # --------------------------------------------------------
        # IBIT 진행 상태
        #
        # OCE -> ACM:
        #   cmd["ibit_cmd"] == 0x01 : IBIT 수행 명령
        #
        # ACM -> OCE:
        #   0x00 : 미수행
        #   0x01 : 진행중
        #   0x02 : 진행완료
        # --------------------------------------------------------
        if cmd["ibit_cmd"] == 0x01:
            if self.flag_on(raw, "ibit_done"):
                ibit_progress = 0x02
            elif self.flag_on(raw, "ibit_running"):
                ibit_progress = 0x01
            else:
                ibit_progress = 0x01
        else:
            ibit_progress = 0x00

        # --------------------------------------------------------
        # 체계운용모드 Return
        #
        # 문서상 ACM은 OCE에서 받은 체계운용모드에 대한 Return을 송신.
        # OCE 수신값을 그대로 회신한다.
        # --------------------------------------------------------
        system_mode_return = cmd["system_mode"]

        # --------------------------------------------------------
        # PowerDown Return
        #
        # OCE -> ACM:
        #   cmd["powerdown_cmd"] == 0x01 : PowerDown 준비 명령
        #
        # ACM -> OCE:
        #   0x00 : Default
        #   0x01 : PowerDown 준비 수행중
        #   0x02 : PowerDown 준비 완료
        # --------------------------------------------------------
        if cmd["powerdown_cmd"] == 0x01:
            if self.flag_on(raw, "powerdown_ready_done"):
                powerdown_return = 0x02
            elif self.flag_on(raw, "powerdown_ready_running"):
                powerdown_return = 0x01
            else:
                powerdown_return = 0x01
        else:
            powerdown_return = 0x00

        # --------------------------------------------------------
        # 난류모사모듈 r0 설정 Return
        #
        # 현재는 OCE가 보낸 r0 명령값을 그대로 Return.
        # PLC 적용값으로 덮어쓰지 않는다.
        # --------------------------------------------------------
        r0_return = cmd["r0_cmd"]

        # --------------------------------------------------------
        # 난류모사모듈 동작 상태
        #
        # ACM -> OCE:
        #   0x00 : 대기 상태
        #   0x01 : 난류모사모듈 준비 수행중
        #   0x02 : 난류모사모듈 준비 완료
        # UI가 저장 패턴의 선택된 히터/공용 칠러 온도를 비교한 결과를
        # acm_side에서 현재 명령 구간과 대조한 뒤 turbulence_ready_done에 반영.
        # --------------------------------------------------------
        if cmd["turbulence_cmd"] == 0x01:
            if self.flag_on(raw, "turbulence_ready_done"):
                turbulence_state = 0x02
            elif self.flag_on(raw, "turbulence_ready_running"):
                turbulence_state = 0x01
            else:
                turbulence_state = 0x01
        else:
            turbulence_state = 0x00

        turbulence_countdown_sec = raw.get("turbulence_countdown_sec", 0)

        # --------------------------------------------------------
        # 레이저 기준 파장 Return
        #
        # OCE 수신값 그대로: 0x00=1064 nm, 0x01=589 nm.
        # --------------------------------------------------------
        wavelength_return = cmd["wavelength"]

        # --------------------------------------------------------
        # 광학계 모사 직경 Return
        #
        # 현재는 OCE가 보낸 광학계 모사 직경을 그대로 Return.
        # PLC 적용값으로 덮어쓰지 않는다.
        # --------------------------------------------------------
        optical_diameter_return_mm = cmd["optical_diameter_mm"]

        # --------------------------------------------------------
        # 수증기/에어로졸모사모듈 광 투과율
        #
        # UI에 계산되어 표시된 현재 투과율(%)을 사용한다.
        # --------------------------------------------------------
        transmittance_percent = raw.get("ui_transmittance_percent", 0)

        # --------------------------------------------------------
        # 수증기/에어로졸모사모듈 에어로졸 공급 상태
        #   0x00 : 대기 (수증기 동작명령 OFF)
        #   0x01 : 피드백 동작 중 (선택 측정 레이저/파워미터 ON)
        #   0x02 : 준비완료 (목표 ±5%p, 10초 평균 2회 연속;
        #                    측정 레이저/파워미터 ON, 피드백 계속 동작)
        #   0x03 : 정적 제어 (외부 고출력/소듐 발진,
        #                    측정 레이저 OFF, 파워미터 ON 유지, FOG/FAN 유지)
        # 발진 종료 후 동작명령에 따른 복귀 및 투과율 고정은
        # acm_side.AerosolRunState가 모든 수신 패킷을 보고 결정한다.
        # --------------------------------------------------------
        if cmd["aerosol_cmd"] != 0x01:
            aerosol_supply_state = 0x00
        elif "ui_aerosol_supply_state" in raw:
            aerosol_supply_state = raw["ui_aerosol_supply_state"]
        elif (cmd["high_power_laser_state"] == 0x01
              or cmd["sodium_laser_state"] == 0x01):
            aerosol_supply_state = 0x03
        else:
            aerosol_supply_state = 0x01

        # 기존 매질 컨테이너 상태 바이트는 reserved. 명령/상태를 처리하지 않는다.
        reserved_container_state = 0x00

        # --------------------------------------------------------
        # 비상정지 상태
        #
        # ACM -> OCE:
        #   0x00 : 비상정지 대기/완료
        #   0x01 : 비상정지 작업 중
        #
        # 문서:
        #   체계운용모드 비상정지 수신 시
        #   0x01 작업 중 송신 후
        #   0x00 대기/완료로 천이
        # --------------------------------------------------------
        if self.flag_on(raw, "emergency_stop_running"):
            emergency_stop_state = 0x01

        elif cmd["system_mode"] == 0x04 or self.flag_on(raw, "emergency_stop_pressed"):
            if self.flag_on(raw, "emergency_stop_done"):
                emergency_stop_state = 0x00
            else:
                emergency_stop_state = 0x01

        else:
            emergency_stop_state = 0x00

        # --------------------------------------------------------
        # 송신할 상태값 dict 생성
        # --------------------------------------------------------
        return {
            "ibit_progress": self.u8(ibit_progress),
            "system_mode_return": self.u8(system_mode_return),
            "powerdown_return": self.u8(powerdown_return),

            "r0_return": self.u8(r0_return),
            "turbulence_state": self.u8(turbulence_state),
            "turbulence_countdown_sec": self.u16(turbulence_countdown_sec),

            "wavelength_return": self.u8(wavelength_return),
            "optical_diameter_return_mm": self.u16(optical_diameter_return_mm),

            "transmittance_percent": self.u8(round(float(transmittance_percent))),

            "aerosol_supply_state": self.u8(aerosol_supply_state),
            "reserved_container_state": reserved_container_state,
            "emergency_stop_state": self.u8(emergency_stop_state),
        }

    # ============================================================
    # 7. 최종 ACM->OCE 필드 생성
    # ============================================================

    def build_acm_fields(
        self,
        cmd: Dict[str, int],
        raw: Dict[str, int],
        *,
        ibit_result: Optional[List[int]] = None,
        ibit_progress: Optional[int] = None,
        powerdown_return: Optional[int] = None,
    ) -> Dict[str, object]:
        """
        sicd_packet.py의 pack_acm_to_oce()에 그대로 넘길 필드 dict 생성.

        사용 예:
            plc_raw = plc.read_raw()
            acm_fields = plc.build_acm_fields(cmd, plc_raw)

            tx_data = pack_acm_to_oce(
                system_count_return=cmd["system_count"],
                **acm_fields,
            )
        """

        # Pending/missing IBIT data must not masquerade as 16 PASS values.
        # The IBIT progress field distinguishes these provisional 1s from a
        # completed diagnostic; keep reserved bytes as zero per ICD.
        pending_ibit = [1] * 16
        for reserved_index in (2, 3, 13, 14, 15):
            pending_ibit[reserved_index] = 0
        fields: Dict[str, object] = {
            "pbit": self.build_pbit(raw),
            "ibit": (list(ibit_result) if ibit_result is not None
                     else pending_ibit if ibit_progress in (1, 2) else [0] * 16),
            "cbit": self.build_cbit(raw),
        }

        fields.update(self.build_runtime_status(cmd, raw))

        if ibit_progress is not None:
            fields["ibit_progress"] = self.u8(ibit_progress)

        if powerdown_return is not None:
            fields["powerdown_return"] = self.u8(powerdown_return)

        # 자체점검 명령을 유지하는 동안 두 모듈의 ICD 상태는 대기.
        # IBIT 완료 응답 후에도 명령 해제 전까지 대기를 유지한다.
        # 실제 출력 제어와 진단 시퀀스는 기존 경로에서 처리한다.
        if cmd["system_mode"] == 0x02 and cmd["ibit_cmd"] == 0x01:
            fields["turbulence_state"] = 0x00
            fields["aerosol_supply_state"] = 0x00

        return fields
