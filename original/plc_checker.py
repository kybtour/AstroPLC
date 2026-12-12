"""PLC 자가진단(BIT) 모듈: PBIT(전원 투입 시), IBIT(OCE 요청 시), CBIT(운전 중 1초 주기) 판정과
SICD 상태 패킷 필드 생성.

- 내부 플래그는 1=정상, 0=불량. ICD로 보낼 때는 0=Good, 1=Fail로 바꾼다(good_fail_bit).
- 온도: D3070~D3078, 0.1℃ 단위 1워드. 900℃ 이상이면 불량.
- 히터 현재온도: D3042/D3046. 0℃이거나 300℃ 이상이면 불량.
- 레이저/파워미터: 레이저 OFF/ON 각각 PM101 3샘플 중앙값 차이가 0.010mW 이상이면 정상.
"""

import math
import statistics
import time
from contextlib import nullcontext
from typing import Dict, List, Optional

from Plc_control import PLCController


CBIT_CHECK_INTERVAL_SEC = 1.0
# 500ms 상태 폴링이 잠깐 늦어진 것을 센서 고장으로 보지 않는다.
# 실제 한계 초과 값은 다음 PLC 원시값 읽기 성공 시 바로 불량 처리된다.
CBIT_TEMPERATURE_MAX_SAMPLE_AGE_SEC = 10.0
# PLC D3070~D3078은 온도를 0.1℃ 단위 16비트 1워드로 저장한다.
# 원시값 9000 이상(=900.0℃ 이상)은 불량.
TEMPERATURE_PLC_SCALE = 10
TEMPERATURE_FAIL_C = 900
TEMPERATURE_FAIL_RAW = TEMPERATURE_FAIL_C * TEMPERATURE_PLC_SCALE

# 히터 현재온도(PV) 센서도 UI와 같은 0.1℃ 단위.
# D3042 = 히터1 PV, D3046 = 히터2 PV.
HEATER_CURRENT_TEMPERATURE_ADDRESSES = ("D3042", "D3046")
HEATER_CURRENT_FAIL_C = 300
HEATER_CURRENT_FAIL_RAW = HEATER_CURRENT_FAIL_C * TEMPERATURE_PLC_SCALE


def heater_current_temperature_ok(raw_value) -> bool:
    """히터 현재온도(PV) 판정: 0℃이거나 300℃(HEATER_CURRENT_FAIL_C) 이상이면 불량, 그 외 정상.

    (원래 영문 주석의 '520℃'는 코드 값 300℃와 달라 코드 기준으로 고침.)
    """
    raw = int(raw_value)
    return raw != 0 and raw < HEATER_CURRENT_FAIL_RAW


def temperature_sensor_value_ok(raw_value) -> bool:
    """온도 판정: 900℃ 미만이면 0℃를 포함해 정상, 900℃ 이상이면 불량."""
    raw = int(raw_value)
    return raw < TEMPERATURE_FAIL_RAW

CBIT_SENSOR_KEYS = (
    "turbulence_chamber_temp_sensor_ok",  # D3070~D3077, 온도계 8개
    "power_meter_ok",                     # PM101: 전원 ON이면 MEAS 측정값 최신 여부, OFF면 마지막 BIT 결과
    "aerosol_temp_sensor_ok",             # D3078, 수증기 온도계
)

def cbit_sensor_status_from_status_cache(
    values: Dict[str, object],
    updated_at: Dict[str, float | None],
    *,
    now: float | None = None,
    stale_seconds: float = 3.0,
    temperature_stale_seconds: float | None = None,
) -> Dict[str, int]:
    """*기존* 상태 폴링 값만으로 CBIT 센서 3종을 판정한다.

    일반 상태 작업 스레드가 UI 반올림 전 PLC 원시 워드를 제공한다. 센서 그룹마다
    최근에 성공한 읽기가 있어야 한다. 천천히 변하는 온도는 더 긴(상한 있는) 유효시간을
    쓸 수 있어, 상태 폴링이 잠깐 늦어져도 온도계 고장으로 보이지 않는다.
    여기서는 PLC 입출력, Tk 접근, ON/OFF 명령을 하지 않는다.
    """
    if now is None:
        now = time.monotonic()
    health = {key: 0 for key in CBIT_SENSOR_KEYS}

    def fresh(group: str, maximum_age: float) -> bool:
        """해당 그룹 값이 maximum_age초 안에 읽힌 것인지."""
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
        # CBIT는 *TST?를 보내지 않고 작업 스레드의 통신 상태만 본다.
        # ON: 최신의 유효한 MEAS:POW?(0W 포함). OFF: 최근 PBIT/IBIT 결과.
        checks = values.get("_cbit_power_meter_health")
        if isinstance(checks, (tuple, list)) and len(checks) == 2:
            health["power_meter_ok"] = int(all(value is True for value in checks))
    return health



def read_cbit_sensor_status(plc) -> Dict[str, int]:
    """상태 작업 스레드의 COM 연결로 읽기 전용 CBIT 점검을 한다.

    900℃ 미만 기준(0℃는 정상)을 적용하며, 주기적 CBIT 중에 히터·레이저·파워미터를
    켜거나 끄지 않는다. 센서별 PLC 고장 비트가 없으므로 D 값만으로는 알 수 없는 고장도 있다.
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

    # 대체 CBIT 경로는 시리얼 작업 스레드의 상태 스냅샷을 쓴다.
    # CBIT 점검에서 *TST?를 보내지 않으며, 광출력이 0이 아닐 것을 요구하지도 않는다.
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
POWER_METER_RESPONSE_TIMEOUT_SEC = 9.0  # *TST? 1초 x 3회 + 진행 중일 수 있는 측정 1회
LASER_MEASUREMENT_RESPONSE_TIMEOUT_SEC = 12.0  # 3샘플 1세트당 허용 시간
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


# 메인 HMI PBIT 상세 목록: 실제로 측정하는 PBIT 항목만 표시한다.
# 표시 순서는 모듈별로 묶었고, 패킷 인덱스는 build_pbit()에서 그대로 유지한다.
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
    """PBIT/IBIT/CBIT 실행과 결과 보관, SICD 상태 필드 생성을 담당한다."""
    # PBIT 실행 전에 EquipmentUI가 지정한다. 지정하지 않으면 아무 영향 없음.
    _pm101_manager = None

    @classmethod
    def register_pm101_manager(cls, manager):
        """PBIT 전에 UI가 PM101 관리자를 등록한다."""
        cls._pm101_manager = manager

    def _serial_meter_name(self, label):
        """'589'/'1064' 표시를 PM101 채널 이름으로 바꾼다."""
        return "laser589" if str(label) == "589" else "laser1064"

    def _serial_meter_enabled(self, label, enabled):
        """PM101 채널 측정을 켜거나 끈다(설정된 경우만)."""
        manager = self._pm101_manager
        name = self._serial_meter_name(label)
        if manager is not None and manager.is_configured(name):
            manager.set_enabled(name, enabled)

    def _wait_meter_selftest(self, label):
        """PLC 전원 ON 명령 뒤 작업 스레드의 새 *TST? 응답을 기다린다.

        COM 미설정이나 시리얼 시간 초과는 불량이며, PLC D 읽기로 대체하지 않는다.
        COM 포트는 시리얼 작업 스레드만 쓰므로 BIT가 Tk/PLC 입출력을 막지 않는다.
        """
        manager = self._pm101_manager
        name = self._serial_meter_name(label)
        if manager is None:
            # 시리얼 관리자 없는 단독(구버전) 점검은 PLC D 경로를 쓴다.
            return None
        if not manager.is_configured(name):
            print(f"[BIT] PM101 {label} COM 포트 미설정: Fail", flush=True)
            return False
        # PBIT와 IBIT는 같은 *TST? 요청을 쓴다. 시리얼 작업 스레드는
        # 진단 중에 파장 설정 명령을 절대 보내지 않는다.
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
        """진단용 미터 값(mW). 시리얼 관리자가 있으면 그 값, 없으면 PLC DINT를 읽는다."""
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
        """진단 취소 요청(_diagnostic_cancel)이 있는지."""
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
            # 히터 연결 여부는 D3042/D3046 PV로만 판단한다.
            # D3040/D3044 설정값은 BIT에서 읽거나 쓰거나 복원하지 않는다.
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
            # ICD PBIT/IBIT 패킷에 들어가는 것과 같은 0=Good, 1=Fail 값을 표시한다.
            # 내부의 1=정상 플래그는 진단 결과 집계에 아직 필요하므로
            # 그대로 둔다.
            print("[BIT] 항목별 결과 (ICD 0=양호, 1=불량):",
                  self.diagnostic_results_icd(raw), flush=True)
            return raw

    def _collect_laser_power_samples(self, name, measurement, *, sampled_after):
        """PM101 샘플 3개(mW)를 모은다. 캐시된 같은 값을 3번 읽는 것이 아니라 *서로 다른* 측정이어야 한다.

        COM 포트는 시리얼 작업 스레드만 쓴다. 스냅샷마다 MEAS:POW? 완료 시각이 있어,
        그 시각이 바뀔 때까지 같은 스냅샷은 무시한다. PLC 전용 대체 경로는 단독 시험용으로 남아 있으며
        DINT mW x 1000 값을 쓴다.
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
                        break  # 관리자가 설정돼 있으면 오래된 PLC 값으로 대체하면 안 된다
                    snap = manager.snapshot(channel)
                    value = snap.get('mw')
                    updated = snap.get('updated')
                    fresh = (updated is not None and updated > last_update)
                    if fresh and value is not None and math.isfinite(value) and value >= 0.0:
                        samples.append(float(value))
                        last_update = updated
                else:
                    # PLC D3060/D3062는 mW가 아니라 mW x 1000 값이다.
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
        """PBIT/IBIT: PM101 자가진단 후 레이저별 OFF/ON 차이 시험.

        레이저마다: OFF 상태 3샘플 → 레이저 ON → 1초 안정화 → ON 3샘플 →
        중앙값(ON) - 중앙값(OFF) >= 0.010mW 이면 정상.
        기준 레이저는 한 번에 하나만 켠다. 시도한 출력은 실패·취소 시에도 모두 끈다.
        파워미터는 연속 자가진단/CBIT를 위해 BIT 후에도 켜 둔다. BIT에서 PM101 파장 설정은 보내지 않는다.
        """
        laser_results = []
        meter_results = []
        attempted_lasers = []
        ready_channels = []
        laser_cleanup_ok = True
        laser_outputs_safe = True
        try:
            # 두 채널 모두 현재의 '미터 먼저' 시험 순서를 유지한다.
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
                        if selftest is None:  # 구버전 PLC 전용 시험 환경
                            if self._wait_diagnostic(POWER_METER_STARTUP_DELAY_SEC):
                                meter_good = self._read_meter_for_diagnostic(name, measurement) > 0
                        else:
                            meter_good = selftest
                        print(f"[BIT meter] {name}: {'PASS' if meter_good else 'FAIL'}")
                except Exception as error:
                    print(f"[BIT meter] {name} check failed: {error}")
                meter_results.append(meter_good)
                ready_channels.append((name, laser_on, laser_off, measurement, meter_started))

            # 기준선 측정 전에 두 기준 레이저가 모두 OFF인지 명시적으로 확인한다.
            # 여기서 실패하면 이번 시험에서 어느 레이저도 켜지 않는다.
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
                    # OFF 기준선을 잴 때는 어떤 레이저도 켜져 있지 않다.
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
                    # 중요: 다음 레이저의 기준선을 재기 *전에* 이 레이저를 끈다.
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
            # 오류를 포함한 모든 종료 경로에서 두 채널 OFF를 다시 보낸다.
            for name, on, off, _, _ in ready_channels:
                for address, value in ((on, 0), (off, 1)):
                    try:
                        self.plc.set_device(address, value)
                    except Exception as error:
                        laser_cleanup_ok = False
                        print(f"[BIT laser] final OFF failed ({address}): {error}")
            # 다음 CBIT 점검을 위해 전원이 들어간 두 PM101 채널은 켜 둔다.
            # UI의 명시적 OFF, 비상정지, 종료준비는 여전히 이보다 우선한다.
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
        """출력이나 설정값을 바꾸지 않고 두 히터의 현재온도(PV)를 점검한다.

        PLC 워드는 각각 0.1℃ 단위이며, 읽기 실패나 값 없음은 불량이다.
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
        """주소별 온도가 900℃ 미만인지 점검한다. 모두 정상이면 1."""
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

    # 예전 이름 유지용. 실제 기준은 이제 온도 < 900℃.
    _test_nonzero_temperatures = _test_temperatures_below_900

    def _wait_diagnostic(self, seconds: float) -> bool:
        """seconds초 기다린다. 도중에 진단이 취소되면 False."""
        event = getattr(self.plc, "_diagnostic_cancel", None)
        if event is not None:
            return not event.wait(seconds)
        time.sleep(seconds)
        return True

    def _test_power_meter(self, name, on_address, off_address, measurement) -> bool:
        """PLC로 미터 전원 ON → PM101 *TST? 자가진단. 이후 BIT/CBIT를 위해 켜 둔다."""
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
                    # 구버전 PLC 전용 단독 시험 환경에서만 남겨 둔 경로.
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
        # 진단 뒤에도(자가진단 실패 포함) PM101 전원과 시리얼은 켜 둬서
        # 다음 BIT가 전원을 다시 껐다 켜지 않고 재시도할 수 있게 한다.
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
        """처음 PBIT 결과는 고정 유지하고, 읽기 전용 센서 CBIT만 1초마다 갱신한다.

        일반 UI/OCE 경로는 캐시된 센서 결과를 넘겨주므로 30Hz UDP 송신기가 PLC를
        직접 읽지 않는다. IBIT 중에는 새 자가진단 없이 마지막 CBIT 결과를 유지한다.
        """
        if not self.pbit_results_complete():
            self.run_pbit()

        now = time.monotonic()
        if self._cbit_raw is None:
            self._cbit_raw = {key: 0 for key in CBIT_SENSOR_KEYS}
        if not cbit_suspended and now >= self._next_cbit_check_time:
            if cbit_sensor_status is not None:
                # 센서 제공 함수가 이미 원시값 유효시간(온도 10초, 시리얼 측정 3초)을
                # 적용한다. 일시적인 PLC 하트비트 공백이 확인된 정상
                # 온도값을 지우면 안 된다. 통신 상태는
                # 따로 보고한다.
                status = {
                    key: int(cbit_sensor_status.get(key) in (True, 1))
                    for key in CBIT_SENSOR_KEYS
                }
                if cbit_communication_ok is False:
                    # PLC 연결이 끊긴 상태에서는 미터 상태를 정상으로 인정하지 않는다.
                    status["power_meter_ok"] = 0
            elif cbit_communication_ok is False:
                status = {key: 0 for key in CBIT_SENSOR_KEYS}
            elif cbit_communication_ok is None:
                # UI 없는 단독 점검기: 최대 1초에 한 번만 점검한다.
                status = read_cbit_sensor_status(self.plc)
            else:
                # 통신만으로는 센서 연결을 확인할 수 없다.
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
        """활성 PBIT/IBIT 항목 전체의 ICD 이름과 비트값.

        내부 진단 플래그는 1=정상, 0=불량이지만, 사용자에게 보이는 BIT 로그는
        ICD 값(0=Good, 1=Fail)으로 출력해야 한다. 실제 패킷 변환도 good_fail_bit()를 쓴다.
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

        # 대기 중이거나 없는 IBIT 데이터가 16개 PASS로 보이면 안 된다.
        # IBIT 진행상태 필드로 이 임시 1(불량)과 완료된 진단을 구분하며,
        # 예약 바이트는 ICD대로 0으로 둔다.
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
