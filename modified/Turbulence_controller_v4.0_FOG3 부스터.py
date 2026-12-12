"""대기환경 모사장비 메인 제어 프로그램 (Tkinter HMI, v4.0 FOG3 부스터).

구성:
- 상단 상수: 실행 모드(ENABLE_PLC, ENABLE_OCE_COMM, DEBUG_MODE), 화면 갱신 주기, PLC 주소표
  (히터/칠러/FAN/밸브/풍량/수증기 FOG·FAN·레이저·파워미터·열선).
- EquipmentUI: 화면(Design.EquipmentUIDesign) + 히터 튜닝(HeaterTuneMixin) + 운전 로직.
  · 시작: PLC 연결 → PBIT → 상태 읽기 스레드 → 첫 CBIT/하트비트 확인 → OCE(SICD) 서버 시작.
  · 난류 모듈: 구간(1-1~3-10) 선택, 히터/칠러 운전, FAN 패턴 순환, 냉각모드.
  · 수증기 모듈: FOG/FAN 수동 제어, 투과율 자동제어(vapor_control), 그래프·분석 로그.
  · OCE 명령 처리: 비상정지, IBIT, 종료준비, 난류/에어로졸 원격 운전.
  · 종료: 모든 출력 OFF 후 PLC 연결 해제.
- PLC 입출력은 QueuedPLCController 전용 스레드에서 실행되며, ui_async가 이 파일 소스를 읽어
  PLC를 쓰는 메서드를 비차단 코루틴으로 다시 컴파일한다(메서드 이름을 바꿀 때 주의).

수정 이력: 26.12.11 수정 구간은 '##### 수정 26.12.11 ###' 표시 참고.
"""

# v3.2.4_261128 : 팬순서 변경(178)

from __future__ import annotations

import os
if os.name == "nt" and __name__ == "__main__":
    os.system("cls")  # Windows에서 직접 실행할 때만 터미널 초기화

import csv
import json
import math
import sys
import threading
import time
import tkinter as tk
import pythoncom
from collections.abc import Iterator
from datetime import datetime
from concurrent.futures import Future
from pathlib import Path
from queue import Empty, Queue
from tkinter import filedialog, messagebox

from Design import (
    DEFAULT_FAN_STATES,
    FAN_LAYOUT,
    PATTERN_STAGE_COUNT,
    EquipmentUIDesign,
    GradientButton,
    NumericValueLabel,
    StatusBox,
    UIConfig,
    ValueEntry,
    fan_button_text,
    fan_type_name,
    state_text,
    turbulence_space_display_source,
    valve_button_text,
)
from NumericKeypad import attach_numeric_keypad
from Plc_control import (PLCController, QueuedPLCController, PLCError,
                         snapshot_pm101_command_states, reset_pm101_command_states,
                         confirm_pm101_power_off)
from acm_side import run_acm_server
from plc_checker import (PlcChecker, PBIT_DISPLAY_ITEMS, CBIT_CHECK_INTERVAL_SEC, CBIT_SENSOR_KEYS,
                         CBIT_TEMPERATURE_MAX_SAMPLE_AGE_SEC,
                         cbit_sensor_status_from_status_cache)
from vapor_history import VaporHistory
##### 수정 26.12.11 ###
from vapor_analysis import VaporAnalysisCapture, build_log_stem
##### 수정 26.12.11 끝 ###
from vapor_control import VaporControl
from ui_async import UIActions, GraphRefresh, BackgroundFiles
from runtime_optimization import CoalescingOCEQueue, AtomicDATWriter
from plc_heartbeat import PLCHeartbeat
from powermeter_serial import PM101Manager
from heater_tuning_runtime import (HeaterTuneMixin, pid_dint_words)
from settings_store import (migrate as migrate_settings, read_pattern as csv_read_pattern,
    write_pattern as csv_write_pattern, read_pid_dat, write_pid_dat,
    load_vapor, save_vapor, fog2_initial_duty, read_turbulence,
    TURBULENCE_NAME, VAPOR_NAME)
##### 수정 26.12.11 ###
from settings_store import validate_fog2_table
##### 수정 26.12.11 끝 ###
from acm_side import register_pm101_manager


# 실행 모드 설정
# 1) PLC 없이 ACM-OCE 패킷 시험: False, True
# 2) OCE 통신 없이 PLC만 제어: True, False
# 3) PLC + ACM-OCE 통합 운용: True, True
ENABLE_PLC = True
ENABLE_OCE_COMM = True
# True: 기존처럼 PLC/PBIT/CBIT 준비 후 ACM-OCE 통신을 항상 유지.
# False: '중앙제어' 선택 중에만 ACM-OCE UDP 송수신을 실행.
#        '수동'으로 전환하면 UDP 서버를 정지하고, 중앙제어로 돌아오면 재시작.
# ENABLE_OCE_COMM=False이면 DEBUG_MODE 값과 관계없이 OCE 통신을 사용하지 않음.
DEBUG_MODE = False

SYSTEMS = (1, 2)
SECTION_COUNT = 3
ZONES_PER_SECTION = 10
STATUS_FIELDS = ("heating", "cooling")
ZONE_KEYS = tuple(
    f"{section}-{zone}"
    for section in range(1, SECTION_COUNT + 1)
    for zone in range(1, ZONES_PER_SECTION + 1)
)
VAPOR_LASER_DEVICES = ("laser589", "laser1064")

FAN_STATE_VALUES = {
    "ON": True,
    "TRUE": True,
    "1": True,
    "OFF": False,
    "FALSE": False,
    "0": False,
}
PATTERN_TABLE_HEADER = (
    "시스템,단계,시간(sec),"
    "H.Fan1,H.Fan2,C.Fan1,C.Fan2,"
    "H.Fan3,H.Fan4,C.Fan3,C.Fan4"
)
CONTROL_SETTING_KEYS = (
    "system1_heating_set",
    "system1_cooling_set",
    "system1_hwind1_set",
    "system1_hwind2_set",
    "system1_hwind3_set",
    "system1_hwind4_set",
    "system1_cwind1_set",
    "system1_cwind2_set",
    "system1_cwind3_set",
    "system1_cwind4_set",
    "system2_heating_set",
    "system2_hwind1_set",
    "system2_hwind2_set",
    "system2_hwind3_set",
    "system2_hwind4_set",
    "system2_cwind1_set",
    "system2_cwind2_set",
    "system2_cwind3_set",
    "system2_cwind4_set",
)
CONTROL_SETTING_HEADER = (
    "제어설정,"
    "#1 Heating(℃),#1 Cooling(℃),"
    "#1 H.wind1(%),#1 H.wind2(%),#1 H.wind3(%),#1 H.wind4(%),"
    "#1 C.wind1(%),#1 C.wind2(%),#1 C.wind3(%),#1 C.wind4(%),"
    "#2 Heating(℃),"
    "#2 H.wind1(%),#2 H.wind2(%),#2 H.wind3(%),#2 H.wind4(%),"
    "#2 C.wind1(%),#2 C.wind2(%),#2 C.wind3(%),#2 C.wind4(%)"
)
BASIC_FAN_KEYS = tuple(
    (system, is_heater, fan_no)
    for system in SYSTEMS for is_heater, fan_no in FAN_LAYOUT
)
# 100ms: 두 레이저 원시값, 200ms: 운전상태/FOG, 500ms: RPM과 온도.
STATUS_REFRESH_MS = 100
STATUS_MEDIUM_REFRESH_MS = 200
STATUS_SLOW_REFRESH_MS = 500
PLC_STATUS_STALE_SECONDS = 3.0  # 새 상태 응답이 없으면 UI에서 통신 불량 표시
CLOCK_REFRESH_MS = 1000
VAPOR_RUNTIME_REFRESH_MS = 200
BUTTON_FEEDBACK_MS = 1000
AIRFLOW_PLC_SCALE = 10  # PC 100.0% = PLC DINT 1000
TEMPERATURE_PLC_SCALE = 10  # PC 35.0℃ = PLC 1워드 350
VAPOR_PERCENT_PLC_SCALE = 10  # PC 80.0% = PLC DINT 800
OCE_VAPOR_READY_TOLERANCE_PERCENT = 5.0  # 투과율 %p
SPACE_TEMPERATURE_START_DEVICE = "D3070"
SPACE_TEMPERATURE_COUNT = 8
VAPOR_SPACE_TEMPERATURE_DEVICE = "D3078"

PLC_LOGICAL_STATION_NUMBER = 1

# 현재 프로그램에서 실제로 읽거나 쓰는 D 시작주소만 검사한다.
# 두 번째 값은 WORD 항목=1, DINT 항목=2의 실제 사용 워드 수이다.
PBIT_PROGRAM_D_DEVICES = (
    *((f"D{address}", 2) for address in range(3000, 3016, 2)),
    *((f"D{address}", 2) for address in range(3020, 3036, 2)),
    *((f"D{address}", 1) for address in (3042, 3046, 3048, 3050, 3052, 3054)),
    ("D3060", 2),
    ("D3062", 2),
    *((f"D{address}", 1) for address in range(3070, 3079)),
    *((f"D{address}", 2) for address in range(3100, 3116, 2)),
    *((f"D{address}", 2) for address in range(3120, 3140, 2)),
    ("D3142", 1),
    ("D3200", 2),
    ("D3202", 2),
    ("D3204", 2),
)

# 선택 시스템 히터의 RUN/STOP 명령 주소
HEATER_COMMAND_DEVICES = {
    1: {True: "M1005", False: "M1015"},  # 히터 AMC
    2: {True: "M1025", False: "M1035"},  # 히터 BMC
}

# START/STOP에서 사용하는 공용 칠러 RUN/STOP 명령 (전원 명령과 별도).
SYSTEM_OPERATION_COMMAND_DEVICES = {True: "M1745", False: "M1755"}

# Heater AMC/BMC 실제 ON RUN 상태
HEATER_RUN_STATUS_DEVICES = {
    1: "M1003",  # 히터 AMC ON RUN
    2: "M1023",  # 히터 BMC ON RUN
}

# 칠러 전원 ON/OFF 제어는 사용하지 않는다. 공용 RUN/STOP만 제어한다.
CHILLER_RUN_STATUS_DEVICE = "M1743"

# (시스템 번호, H.FAN 여부, 팬 번호): {ON 주소, OFF 주소}
FAN_COMMAND_DEVICES = {
    # 히터 FAN
    (1, True, 1): {True: "M1045", False: "M1055"}, #1
    (1, True, 2): {True: "M1065", False: "M1075"}, #2
    (1, True, 4): {True: "M1085", False: "M1095"}, #3
    (1, True, 3): {True: "M1105", False: "M1115"}, #4

    (2, True, 2): {True: "M1125", False: "M1135"},
    (2, True, 1): {True: "M1145", False: "M1155"},
    (2, True, 3): {True: "M1165", False: "M1175"},
    (2, True, 4): {True: "M1185", False: "M1195"},

    # 쿨러 FAN
    (1, False, 2): {True: "M1205", False: "M1215"},
    (1, False, 1): {True: "M1225", False: "M1235"},
    (1, False, 4): {True: "M1245", False: "M1255"},
    (1, False, 3): {True: "M1265", False: "M1275"},

    (2, False, 1): {True: "M1285", False: "M1295"},
    (2, False, 2): {True: "M1305", False: "M1315"},
    (2, False, 3): {True: "M1325", False: "M1335"},
    (2, False, 4): {True: "M1345", False: "M1355"},
}

# 난류 모사모듈 1/2 공급(IN)·환수(OUT) 밸브 원격 명령 주소
VALVE_COMMAND_DEVICES = {
    (1, "in"): {True: "M1525", False: "M1535"},
    (1, "out"): {True: "M1545", False: "M1555"},
    (2, "in"): {True: "M1585", False: "M1595"},
    (2, "out"): {True: "M1605", False: "M1615"},
}

# 난류모사 화면의 H.wind/C.wind 설정값
AIRFLOW_SETPOINT_DEVICES = {
    "system1_hwind1_set": "D3000",  # 히터 A FAN1
    "system1_hwind2_set": "D3002",  # 히터 A FAN2
    "system1_hwind3_set": "D3006",  # 히터 A FAN3
    "system1_hwind4_set": "D3004",  # 히터 A FAN4
    "system2_hwind1_set": "D3010",  # 히터 B FAN1
    "system2_hwind2_set": "D3008",  # 히터 B FAN2
    "system2_hwind3_set": "D3012",  # 히터 B FAN3
    "system2_hwind4_set": "D3014",  # 히터 B FAN4
    "system1_cwind1_set": "D3102",  # 쿨러 A FAN1
    "system1_cwind2_set": "D3100",  # 쿨러 A FAN2
    "system1_cwind3_set": "D3106",  # 쿨러 A FAN3
    "system1_cwind4_set": "D3104",  # 쿨러 A FAN4
    "system2_cwind1_set": "D3108",  # 쿨러 B FAN1
    "system2_cwind2_set": "D3110",  # 쿨러 B FAN2
    "system2_cwind3_set": "D3112",  # 쿨러 B FAN3
    "system2_cwind4_set": "D3114",  # 쿨러 B FAN4
}

# 수증기 모사모듈 열선 온도 설정값/현재값
VAPOR_HEATER_SETPOINT_DEVICES = {
    1: "D3048",
    2: "D3052",
}
VAPOR_HEATER_CURRENT_DEVICES = {
    1: "D3050",
    2: "D3054",
}
# 수증기모사모듈 열선 승온시간 설정 (PLC D3056: 0.1초/카운트, 단일 D 워드)
VAPOR_RISE_TIME_DEVICE = "D3056"
VAPOR_RISE_TIME_PLC_SCALE = 10

# PM101은 W 단위로 응답하고, 시리얼 드라이버는 mW 단위로 변환한다.
# PLC D3060~D3061 / D3062~D3063은 각각 2워드 DINT 정수이다.
# mW x 1000 정수(0.001 mW/카운트)로 보내 소수 측정값을 보존한다.
POWER_METER_PLC_SCALE = 1000


def pm101_mw_to_plc_dint(measured_mw: float) -> int:
    """PM101 mW 측정값을 PLC용 signed DINT(mW x 1000, 0.001mW 해상도)로 바꾼다."""
    measured_mw = float(measured_mw)
    if not math.isfinite(measured_mw) or measured_mw < 0.0:
        raise ValueError("PM101 측정값은 0 이상의 유한한 mW 값이어야 합니다.")
    scaled = round(measured_mw * POWER_METER_PLC_SCALE)
    if scaled > 0x7FFFFFFF:
        raise ValueError("PM101 측정값이 PLC DINT 범위를 초과했습니다.")
    return int(scaled)


# 선택된 측정 레이저별 파워미터 측정값 (2워드 DINT)
VAPOR_LASER_MEASUREMENT_DEVICES = {
    "laser589": "D3060",
    "laser1064": "D3062",
}

# 수증기 모사모듈 FOG/FAN/LASER/파워미터/열선 원격 명령 주소
VAPOR_COMMAND_DEVICES = {
    "humidifier1": {True: "M1365", False: "M1375"},
    "humidifier2": {True: "M1385", False: "M1395"},
    "humidifier3": {True: "M1405", False: "M1415"},
    "dehumidifier1": {True: "M1425", False: "M1435"},
    "dehumidifier2": {True: "M1445", False: "M1455"},
    "dehumidifier3": {True: "M1465", False: "M1475"},
    "laser1064": {True: "M1485", False: "M1495"},
    "laser589": {True: "M1505", False: "M1515"},
    "powermeter589": {True: "M1645", False: "M1655"},
    "powermeter1064": {True: "M1665", False: "M1675"},
    "heater_wire1": {True: "M1685", False: "M1695"},
    "heater_wire2": {True: "M1705", False: "M1715"},
}

# PBIT 초기 통신 확인에서는 M주소 읽기를 사용하지 않는다.
PBIT_PROGRAM_M_DEVICES = ()


def application_directory() -> Path:
    """일반 실행과 패키징 실행에서 공통으로 사용할 파일 폴더를 반환한다."""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


class EquipmentUI(HeaterTuneMixin, EquipmentUIDesign, tk.Tk):
    """장비 제어 메인 창. 화면 생성, PLC/OCE 통신 시작, 각 모듈 운전 로직을 모두 담당한다."""
    def __init__(self) -> None:
        """창을 만들고 상태 변수, 설정 파일, 화면, PLC 연결과 주기 작업을 순서대로 초기화한다."""
        super().__init__()
        self.protocol("WM_DELETE_WINDOW", self.on_close)

        self._initialize_state()
        reset_pm101_command_states()
        self._pm101_ui_power_revision = -1
        # 자동 기준값 저장과 중요한 패턴 DAT 저장이 함께 쓰는 원자적 저장기.
        self._dat_writer = AtomicDATWriter()
        self._heater_tune_init()
        app_directory = application_directory()
        migrate_settings(app_directory)
        self.vapor_settings_file_path = app_directory / VAPOR_NAME
        self.vapor_external_settings, self.vapor_fog2_table = load_vapor(self.vapor_settings_file_path)
        try:
            self.pm101_manager = PM101Manager.from_dat(app_directory / VAPOR_NAME)
        except (ValueError, OSError) as error:
            print(f"[PM101] 포트 설정 오류: {error}")
            self.pm101_manager = PM101Manager()
        register_pm101_manager(self.pm101_manager)
        PlcChecker.register_pm101_manager(self.pm101_manager)
        self.pm101_manager.start()
        self._load_indicator_images(app_directory)
        self._initialize_pattern_storage(app_directory)
        self._initialize_heater_pid_storage(app_directory)

        self.initialize_design()
        self.apply_pattern_to_widgets(self.current_section, self.current_zone)
        self.apply_zone_settings(self.current_section, self.current_zone)
        # 시작 시 저장된 시스템 선택 상태는 UI에만 반영한다.
        # PLC 운전 명령은 START 버튼을 누를 때만 실행된다.
        self.apply_recalled_system_selection()
        self.apply_cooling_settings()
        self.load_vapor_reference_settings()
        # FOG 자동제어는 항상 수동 OFF에서 시작한다.
        self.vapor_control = VaporControl()
        for entry in self.vapor_powermeter_reference_entries.values():
            entry.var.trace_add("write", self.schedule_vapor_reference_save)
            for event in ("<Return>", "<FocusOut>"):
                entry.bind(event, lambda _event: self.save_vapor_reference_settings(), add="+")
        self.enable_numeric_keypads()
        for entry in [self.vapor_fan_speed_entry, self.vapor_rise_time_entry,
                      *self.vapor_heater_entries.values(),
                      *self.vapor_fog_current_boxes.values()]:
            entry.bind("<KeyRelease>", lambda _event, entry=entry:
                       self._vapor_dirty_entries.add(entry), add="+")
            entry.bind("<Return>", lambda _event, entry=entry:
                       self.apply_keypad_value(entry, entry.get_value()), add="+")
        # 실시간 측정값과 달리 이 값은 PLC 설정값이다. 엔터/키패드 확인뿐 아니라
        # 입력칸에서 포커스가 벗어날 때도 수동 입력을 적용한다.
        for heater_entry in self.vapor_heater_entries.values():
            heater_entry.bind("<Return>", self.commit_vapor_heater_entry, add="+")
            heater_entry.bind("<FocusOut>", self.commit_vapor_heater_entry, add="+")
        self.vapor_rise_time_entry.bind(
            "<FocusOut>", self.commit_vapor_rise_time_entry, add="+",
        )
        self._acm_command_job = self.after(50, self.process_acm_command_queue)
        self.vapor_interval_entry.bind(
            "<KeyRelease>",
            self.restart_vapor_measurement_schedule,
        )
        # 입력 중인 숫자(예: "0.")를 방해하지 않는다. 최소값 제한은
        # 입력을 확정하거나 칸을 벗어날 때만 적용한다.
        for event in ("<Return>", "<FocusOut>"):
            self.vapor_interval_entry.bind(
                event, self.normalize_vapor_interval_entry, add="+",
            )
        self.initialize_control_mode_overlay()
        self._async_actions = UIActions.install(self, Path(__file__))
        self.plc_controller._cancel_queued_starts = self._async_actions.cancel_starts
        self._graph_refresh = GraphRefresh(self, self.draw_transmittance_data, interval_ms=200)
        self._background_files = BackgroundFiles(self)
        self.start_configured_interfaces()
        self.update_clock()
        self.update_vapor_runtime_display()
        self.refresh_vapor_control_info()

    def _initialize_state(self) -> None:
        """화면 생성 전에 필요한 실행 상태와 위젯 저장소를 준비한다."""
        self.current_page = "main"
        self.control_mode = "manual"
        self.control_mode_buttons = {}
        self._central_overlay = None
        self._central_overlay_geometry = None
        self._central_overlay_region = None
        self._central_overlay_watch_job = None
        self._central_last_foreground = None
        self._central_overlay_job = None
        self._central_guard_tag = f"CentralInputGuard_{id(self)}"
        self.current_zone = 1
        self.current_section = 1
        self.system_running = False
        self.running_systems: set[int] = set()
        # OCE 난류 명령은 지속 송신되므로 상태 변경 시 한 번만 실행한다.
        self._last_oce_turbulence_cmd: int | None = None
        # OCE STOP의 일시적 UI 선택 해제는 구간별 DAT 설정을 덮어쓰지 않는다.
        self._system_selection_is_transient = False
        self._oce_emergency_stop_active = False
        self._powerdown_ui_generation = 0
        self._emergency_popup = None
        self._emergency_popup_generation = 0
        self._emergency_stop_pending = False
        self._emergency_ui_off_generation = 0
        self._emergency_release_busy = False
        self._emergency_release_results = Queue()
        self.running = True
        self._closing = False
        self._shutdown_future = None
        self._shutdown_disconnect_at = None
        self.pbit = 1  # 0=PBIT 양호, 1=PBIT 불량
        self._initial_pbit_raw = None
        self.plc_controller = QueuedPLCController(
            PLC_LOGICAL_STATION_NUMBER,
            test_mode=not ENABLE_PLC,
        )
        self._plc_connect_thread: threading.Thread | None = None
        self._plc_connect_result_queue: Queue[tuple[bool, str]] = Queue()
        self._plc_connect_poll_job: str | None = None
        self._plc_open_future: Future | None = None
        self._plc_open_poll_job: str | None = None
        # 시작 실패는 재시도하지 않는다. 오류를 한 번 보여주고 사용자가 X로 닫게 한다.
        self._plc_connection_failed = False
        self._plc_connection_error_shown = False
        self._plc_ever_connected = False
        self._shutdown_failed = False
        self._acm_stop_event = threading.Event()
        self._acm_thread: threading.Thread | None = None
        self._acm_start_poll_job: str | None = None
        self._acm_command_queue = CoalescingOCEQueue()
        self._acm_command_job: str | None = None
        self._acm_transmittance_percent = 0.0
        self._saved_turbulence_patterns = {}  # 성공적으로 저장/로드한 온도·선택만 보관
        self._turbulence_status_received = False
        # READY는 실시간 피드백을 쓰고, 발사 중 STATIC만 마지막 측정값을 유지한다.
        self._oce_aerosol_supply_state = 0x00
        self._oce_aerosol_held_percent: int | None = None
        self._oce_pid_target_percent: float | None = None
        self._oce_vapor_applied_request = None
        self._oce_vapor_ready_windows = 0
        self._oce_vapor_feedback_ready = False
        self._oce_vapor_feedback_target = None
        self._oce_vapor_resume_after_static = False
        self._oce_vapor_static_hold = False
        self._oce_vapor_static_snapshot = None
        # OCE STOP은 30Hz로 반복 수신된다. FOG/FAN OFF는 상태 전환 때 한 번만 명령하고
        # (PLC 쓰기 실패 시에만 재시도).
        self._oce_vapor_stop_applied = False
        self._oce_vapor_stop_retry_at = 0.0
        self._oce_vapor_pid_retry_at = 0.0
        self._oce_vapor_pid_last_issue = None
        self._vapor_auto_from_oce = False
        self._clock_job: str | None = None
        self._vapor_runtime_job: str | None = None
        self._vapor_measurement_job: str | None = None
        self._status_poll_job: str | None = None
        self._status_worker = None
        self._status_worker_stop = threading.Event()
        self._status_results = Queue(maxsize=1)
        self._plc_runtime_connected = False
        self._last_plc_status_at = None
        self._last_plc_status_error = ""
        self._cbit_sensor_snapshot = ({key: 0 for key in CBIT_SENSOR_KEYS}, None)
        self._plc_heartbeat = None
        self._plc_fault_kind = ""
        self._vapor_settings_loaded = False
        self._vapor_dirty_entries = set()
        self._vapor_reference_save_job = None
        self._vapor_saved_reference_values = {}
        self.vapor_control = None
        self._vapor_auto_enabled = False
        # 작업 스레드의 PLC 가드는 Tk 위젯 상태가 아니라 이 Event를 읽는다.
        self._vapor_auto_armed = threading.Event()
        self._vapor_auto_job = None
        self._vapor_auto_generation = 0
        self._vapor_auto_session = 0
        self._vapor_auto_last_step_at = None
        self._vapor_auto_last_feedback_check_at = None
        self._vapor_auto_samples = []
        self._vapor_auto_due_at = 0.0
        self._vapor_auto_pending = []
        self._vapor_auto_pending_values = None
        self._vapor_auto_pending_generation = None
        self._vapor_auto_laser = None
        self._vapor_auto_active_outputs = None
        # 목표 100%는 FAN만 돌리는 퍼지 모드: 모든 FOG는 실제로 OFF지만
        # 피드백 세션과 PM101 실시간 감시는 계속 유지된다.
        self._vapor_auto_clear_for_100 = False
        self._vapor_auto_clear_pending = False
        ##### 수정 26.12.12 ###
        # FOG3 부스트 시작(v4.0, FOG1은 막힘): None(일반 제어) / "boost"(FOG3 분사 중) /
        # "settle"(FOG3 OFF 후 FOG2 초기값 유지, 남은 안개가 가라앉을 때까지 단계제어 보류)
        self._vapor_boost_request = False
        self._vapor_boost_phase = None
        self._vapor_boost_started_at = None
        self._vapor_boost_ended_at = None
        self._vapor_boost_duty0 = 0.0
        self._vapor_boost_last_mean = None
        ##### 수정 26.12.12 끝 ###
        # 화면 전용 Start / Dry 작업 식별자. 지연된 콜백의 재시작을 막는다.
        self._vapor_sequence_generation = 0
        self._vapor_dry_job = None
        self._vapor_dry_active = False
        self._vapor_sequence_pending = False
        self.zone_buttons: list[GradientButton] = []
        self.section_buttons: list[GradientButton] = []
        self.pattern_buttons: list[list[list[GradientButton]]] = []
        self.pattern_times: list[list[ValueEntry]] = []
        self.start_button: GradientButton | None = None
        self.stop_button: GradientButton | None = None
        self.cooling_mode_button: GradientButton | None = None
        self.cooling_setting_labels: list[NumericValueLabel] = []
        self._cooling_mode_job: str | None = None
        self._cooling_previous_airflows: dict[str, float] | None = None
        self.save_button: GradientButton | None = None
        self.recall_button: GradientButton | None = None

        self.circulation_buttons: dict[int, GradientButton] = {}
        self.circulation_active = {system: False for system in SYSTEMS}
        self.circulation_jobs: dict[int, str | None] = {system: None for system in SYSTEMS}
        self.circulation_pattern_keys: dict[int, str | None] = {system: None for system in SYSTEMS}
        self.circulation_current_stage: dict[int, int | None] = {
            system: None for system in SYSTEMS
        }
        self.circulation_saved_states: dict[
            int,
            dict[tuple[bool, int], bool],
        ] = {system: {} for system in SYSTEMS}
        self.fan_buttons: dict[tuple[int, bool, int], GradientButton] = {}
        # 기본모드의 선택값은 순환 패턴/냉각모드의 임시 출력과 분리한다.
        self.basic_fan_states = {key: False for key in BASIC_FAN_KEYS}
        self.fan_rpm_labels: dict[tuple[int, bool, int], tk.Label] = {}
        self.valve_buttons: dict[tuple[int, str], GradientButton] = {}
        # 새 시리얼 샘플만 PLC에 한 번씩 쓴다(100ms 폴링).
        self._pm101_plc_written_at: dict[str, float] = {}
        self._last_plc_values: dict[str, object] = {
            "heater1_current": 0.0,
            "heater2_current": 0.0,
            "heater1_output_percent": 0,
            "heater2_output_percent": 0,
            "heater1_running": False,
            "heater2_running": False,
            "chiller_current": 0.0,
            "chiller_running": False,
            "vapor_heater1_current": 0.0,
            "vapor_heater2_current": 0.0,
            "vapor_space_current": 0.0,
            "vapor_laser589_measurement": 0,
            "vapor_laser1064_measurement": 0,
            "fog1_input_current": 0,
            "fog2_input_current": 0,
            "fog3_input_current": 0,
            "vapor_fan1_rpm_current": 0,
            **{
                f"space_{system}_{sensor_no}": 0.0
                for system in SYSTEMS
                for sensor_no in range(1, 5)
            },
            **{
                f"{prefix}_{system}_{fan_no}": 0
                for prefix in ("hfan", "cfan")
                for system in SYSTEMS
                for fan_no in range(1, 5)
            },
        }
        self._plc_read_error_reported = False
        self.operation_indicators: dict[tuple[int, str], tk.Label] = {}
        self._notice_popup: tk.Toplevel | None = None
        self.vapor_buttons: dict[str, GradientButton] = {}
        self.vapor_laser_check_labels: dict[str, tk.Label] = {}
        self.selected_vapor_laser = "laser589"  # ICD 대표 파장은 기존 단일 값 유지
        self.vapor_visible_lasers = set(VAPOR_LASER_DEVICES)
        self._vapor_recording_paused = True
        self._vapor_recording_generation = 0
        # 기록은 사용자가 [저장] 버튼을 누를 때까지 RAM에만 둔다.
        # CSV 자동 생성이나 30분 이상 지난 샘플 삭제는 하지 않는다.
        self.vapor_history = VaporHistory()
        self._vapor_analysis_capture = None  # 기록 시작/정지마다 진단 CSV 1개.
        self._vapor_follow_latest = True
        self._vapor_view_start = 0.0
        self._vapor_old_view_redraw_at = 0.0
        self._vapor_elapsed_seconds = 0.0
        self._vapor_started_at: float | None = None

        self.textboxes: dict[str, ValueEntry | StatusBox] = {}
        self.clock_labels: list[tk.Label] = []

    # PLC 연결 / 오류 표시 -----------------------------------------------
    def start_configured_interfaces(self) -> None:
        """PLC/OCE 사용 여부 및 중앙제어 연동 설정에 맞게 시작한다."""
        print(
            "[실행 모드] "
            f"PLC={'ON' if ENABLE_PLC else 'TEST'}, "
            f"OCE={'ON' if ENABLE_OCE_COMM else 'OFF'}, "
            f"DEBUG_MODE={DEBUG_MODE}"
        )

        # PLC 없는 시험 모드는 OCE 서버를 실행하되 BIT 사용 항목은 모두 불량 처리한다.
        self.start_plc_connection()

    def start_plc_connection(self) -> None:
        """화면을 멈추지 않고 백그라운드에서 PLC 연결 가능 여부를 확인한다."""
        if (not self.running or getattr(self, "_closing", False)
                or getattr(self, "_plc_connection_failed", False)):
            return
        if self._plc_open_future is not None:
            return  # 주 PLC Open 처리 중 PBIT 재진입 금지
        if (
            self._plc_connect_thread is not None
            and self._plc_connect_thread.is_alive()
        ):
            return

        # 첫 PLC Open이 성공하기 전에는 하트비트를 시작하지 않는다.
        # 그렇지 않으면 연결 확인이 실패한 뒤에도 COM 연결을 계속 재시도한다.
        self.pbit = 1
        self.set_pbit_result(None)
        # PBIT 시작과 함께 CBIT를 중지하고, 완료/실패 후에는 재개한다.
        pbit_running = getattr(self.plc_controller, "_pbit_test_running", None)
        if pbit_running is not None:
            pbit_running.set()
        self._plc_connect_thread = threading.Thread(
            target=self._probe_plc_connection,
            name="PLC-Connect-Probe",
            daemon=True,
        )
        self._plc_connect_thread.start()
        self._plc_connect_poll_job = self.after(
            100,
            self.poll_plc_connection_result,
        )
        print("PLC 백그라운드 연결 확인 시작")

    def _probe_plc_connection(self) -> None:
        """별도 COM 객체로 PLC 응답을 확인하고 결과만 UI 스레드에 전달한다."""
        pythoncom.CoInitialize()
        probe = PLCController(PLC_LOGICAL_STATION_NUMBER, test_mode=not ENABLE_PLC)
        probe._lock = self.plc_controller._lock
        probe._diagnostic_lock = self.plc_controller._diagnostic_lock
        probe._diagnostic_cancel = self.plc_controller._diagnostic_cancel
        if not ENABLE_PLC:
            probe._test_devices = self.plc_controller._test_devices
        try:
            probe.connect()
            if not self.check_plc_communication(probe):
                raise PLCError("PLC 초기 통신검사에 실패했습니다.")
            # 시작 시 COM 포트 열림만 기다린다(*IDN?, *TST?, 파장 쓰기 없음).
            # COM 포트가 없으면 BIT 불량으로 처리한다.
            pm_manager = getattr(self, "pm101_manager", None)
            if pm_manager is not None:
                pm_manager.wait_for_connections()
            # PBIT는 *TST?를 보낸다. PBIT와 IBIT 모두 파장은 바꾸지 않는다.
            checker = PlcChecker(probe)
            result = checker.run_pbit()
            self._initial_pbit_raw = dict(checker._pbit_raw)
            print("[PBIT] 초기 점검 결과 (ICD 0=양호, 1=불량):", result)
        except Exception as error:
            self._plc_connect_result_queue.put((False, str(error)))
        else:
            self._plc_connect_result_queue.put((True, ""))
        finally:
            try:
                if not probe.test_mode:
                    probe.disconnect()
            except Exception:
                pass
            pbit_running = getattr(self.plc_controller, "_pbit_test_running", None)
            if pbit_running is not None:
                pbit_running.clear()
            pythoncom.CoUninitialize()

    def poll_plc_connection_result(self) -> None:
        """백그라운드 연결 결과를 Tk 메인 스레드에서 처리한다."""
        self._plc_connect_poll_job = None
        if not self.running:
            return

        try:
            connected, error_message = (
                self._plc_connect_result_queue.get_nowait()
            )
        except Empty:
            self._plc_connect_poll_job = self.after(
                100,
                self.poll_plc_connection_result,
            )
            return

        # 시작 PBIT는 별도 PLC 컨트롤러를 썼으므로, 메인 PLC 연결 전에
        # 마지막으로 성공한 미터 ON 명령 상태를 화면에 보여준다.
        self.sync_pm101_power_buttons()
        if not connected:
            self._report_plc_connection_failure(error_message)
            return

        # PBIT 검사 뒤에도 주 PLC의 MX Component Open()을 Tk에서 기다리지 않는다.
        # 큐 등록만 수행하고 완료는 poll_plc_open_result()에서 반영한다.
        self.connect_plc(communication_already_checked=True)

    def connect_plc(
        self,
        communication_already_checked: bool = False,
    ) -> None:
        """주 PLC 연결 요청을 비동기로 등록한다 (Tk 스레드에서 COM 대기 없음)."""
        if (not self.running or getattr(self, "_closing", False)
                or getattr(self, "_plc_connection_failed", False)):
            return
        if not communication_already_checked:
            # 통신 검사/PBIT도 별도 스레드에서 수행하도록 기존 시작 경로를 쓴다.
            self.start_plc_connection()
            return
        if self._plc_open_future is not None:
            # 이미 등록된 연결 요청은 중복 실행하지 않는다.
            return
        try:
            self._plc_open_future = self.plc_controller.submit("connect")
        except Exception as error:
            self._report_plc_connection_failure(str(error))
            return
        self._plc_open_poll_job = self.after(100, self.poll_plc_open_result)
        print("주 PLC 연결 요청 등록 (비동기)")

    def poll_plc_open_result(self) -> None:
        """주 PLC Open 결과를 확인한다. MX Component 호출은 하지 않는다."""
        self._plc_open_poll_job = None
        if not self.running or getattr(self, "_closing", False):
            return
        future = self._plc_open_future
        if future is None:
            return
        if not future.done():
            self._plc_open_poll_job = self.after(100, self.poll_plc_open_result)
            return
        self._plc_open_future = None
        try:
            future.result()  # 완료된 Future만 읽으므로 Tk를 대기시키지 않는다.
        except Exception as error:
            self._report_plc_connection_failure(str(error))
            return
        self._plc_ever_connected = True
        self.update_ui_pbit(True)
        print(f"PLC 연결 성공, PBIT={self.pbit}")
        # PBIT는 끝났지만 첫 CBIT 점검은 PBIT 값이 아니라 상태 작업 스레드의 새 샘플을 쓴다.
        # OCE 송신 전에 상태 읽기 스레드를 먼저 시작한다.
        self.start_status_polling()
        if self._oce_comm_allowed():
            self.wait_for_initial_cbit()
        elif not ENABLE_OCE_COMM:
            print("OCE 통신 비활성화: UDP 서버를 시작하지 않습니다.")
        else:
            print("[OCE] 수동 모드: 중앙제어 선택 전까지 UDP 서버 시작 보류")

    def _report_plc_connection_failure(self, message: str) -> None:
        """초기 연결 실패를 한 번만 보고한다. 재연결이나 자동 종료는 하지 않는다."""
        self._plc_connection_failed = True
        self.pbit = 1
        self.set_pbit_result(False)
        heartbeat = getattr(self, "_plc_heartbeat", None)
        if heartbeat is not None:
            heartbeat.stop()
        if not getattr(self, "_plc_connection_error_shown", False):
            self._plc_connection_error_shown = True
            messagebox.showerror("PLC 연결 오류", f"{message}")

    def update_ui_pbit(self, communication_ok: bool = True) -> None:
        """UI도 OCE 송신과 동일한 최초 PBIT 결과를 종합한다."""
        if not communication_ok:
            self.pbit = 1
            self.set_pbit_result(False)
            return
        if self._initial_pbit_raw is None:
            self.pbit = 1
            self.set_pbit_result(None)
            return
        result = PlcChecker(self.plc_controller).build_pbit(self._initial_pbit_raw)
        self.pbit = 0 if all(value == 0 for value in result) else 1
        self.set_pbit_result(self.pbit == 0)

    def get_pbit_result_snapshot(self) -> tuple[str, list[tuple[str, str, str]]]:
        """Read the latched startup PBIT only; no new PLC/serial calls from the UI.

        This is the same raw result used for the initial SICD PBIT packet.
        During startup / failed probe, missing items are '미확인' rather than
        falsely reporting Good or inventing device-level faults.
        """
        raw = getattr(self, "_initial_pbit_raw", None)
        plc_failed = bool(getattr(self, "_plc_connection_failed", False))
        if raw is None:
            summary = "불량" if plc_failed else "진행중"
            default_verdict = "불량" if plc_failed else "미확인"
            return summary, [
                (module, item, default_verdict) for module, item, _key in PBIT_DISPLAY_ITEMS
            ]

        converter = PlcChecker(self.plc_controller)
        diagnostics = converter.diagnostic_results_icd(raw)
        rows: list[tuple[str, str, str]] = []
        for module, item, key in PBIT_DISPLAY_ITEMS:
            if key not in raw or raw[key] not in (0, 1):
                verdict = "불량" if plc_failed else "미확인"
            else:
                verdict = "정상" if diagnostics[key] == 0 else "불량"
            rows.append((module, item, verdict))
        summary = ("진행중" if (not plc_failed and any(v == "미확인" for _, _, v in rows))
                   else "정상" if all(v == "정상" for _, _, v in rows)
                   else "불량")
        return summary, rows

    def _oce_comm_allowed(self) -> bool:
        """OCE 사용 설정과 디버그/중앙제어 모드를 동시에 확인한다."""
        return ENABLE_OCE_COMM and (DEBUG_MODE or self.control_mode == "central")

    def _sync_acm_communication(self) -> None:
        """모드 전환 시 UDP 송수신만 시작/중지한다. PLC 운전 시퀀스는 유지."""
        if self._oce_comm_allowed():
            # PBIT 및 주 PLC Open이 끝나기 전에는 기존 연결 순서를 유지한다.
            if (getattr(self, "_plc_ever_connected", False)
                    and self._initial_pbit_raw is not None
                    and self._acm_start_poll_job is None):
                self.wait_for_initial_cbit()
            return

        # 수동 전환: 준비 대기를 취소하고 UDP 스레드에 종료를 요청한다.
        # UI 스레드에서 join()을 호출하지 않아 화면이 멈추지 않는다.
        if self._acm_start_poll_job is not None:
            self.after_cancel(self._acm_start_poll_job)
            self._acm_start_poll_job = None
        self._acm_stop_event.set()
        if self._acm_thread is not None and self._acm_thread.is_alive():
            print("[OCE] 수동 모드: ACM-OCE UDP 송수신 종료 요청")
        # 이미 수신된 명령이 수동 전환 직후에 실행되지 않도록 큐를 비운다.
        # 오래된 30Hz UI 상태와 이전 모드 전환 서명을 버린다.
        if hasattr(self._acm_command_queue, "clear"):
            self._acm_command_queue.clear()
        else:
            while True:
                try:
                    self._acm_command_queue.get_nowait()
                except Empty:
                    break

    def wait_for_initial_cbit(self) -> None:
        """첫 독립 CBIT 결과와 하트비트 판정이 나온 뒤에만 OCE 통신을 시작한다.

        PLC 상태/하트비트 스레드가 초기화되는 동안 Tk 화면은 계속 반응하게 둔다.
        PBIT 결과를 빌려 쓰거나, CBIT 샘플이 없는 것을 정상으로 가정하지 않는다.
        실제 하트비트 실패는 숨기지 않고 실패로 넘긴다.
        """
        self._acm_start_poll_job = None
        if (not self.running or getattr(self, "_closing", False)
                or getattr(self, "_plc_connection_failed", False)
                or not self._oce_comm_allowed()):
            return
        if self._acm_thread is not None and self._acm_thread.is_alive():
            # 수동으로 종료 요청한 직후 다시 중앙제어로 바뀌어도
            # 이전 UDP 스레드가 완전히 닫힐 때까지 새 스레드를 만들지 않는다.
            if self._acm_stop_event.is_set():
                self._acm_start_poll_job = self.after(100, self.wait_for_initial_cbit)
            return
        snapshot = getattr(self, "_cbit_sensor_snapshot", (None, None))
        measured_at = snapshot[1]
        heartbeat = getattr(self, "_plc_heartbeat", None)
        heartbeat_state = heartbeat.snapshot().state if heartbeat is not None else "ok"
        # 첫 상태 패킷에는 실제 센서 값과 확정된 M100/M200 판정이 있어야 한다.
        # 'starting'(시작 중)은 통신 불량이 아니다.
        ready = (measured_at is not None
                 and getattr(self, "_turbulence_status_received", False)
                 and heartbeat_state != "starting")
        if not ready:
            self._acm_start_poll_job = self.after(100, self.wait_for_initial_cbit)
            return
        print("[CBIT] First sensor verdict ready; starting OCE 30Hz TX:",
              snapshot[0], "heartbeat=", heartbeat_state, flush=True)
        self.start_acm_server()

    def start_acm_server(self) -> None:
        """허용된 모드에서만 UI의 PLC 연결을 공유하는 SICD 서버를 시작한다."""
        if not self._oce_comm_allowed() or getattr(self, "_closing", False):
            return
        if self._initial_pbit_raw is None:
            print("[PBIT] 전체 결과 확정 전: OCE 상태 송신을 시작하지 않습니다.")
            return
        if self._acm_thread is not None and self._acm_thread.is_alive():
            return
        self._acm_stop_event.clear()
        self._acm_thread = threading.Thread(
            target=run_acm_server,
            args=(
                self.plc_controller,
                self.get_acm_ui_state,
                self._acm_stop_event,
                self.enqueue_acm_command,
                self._initial_pbit_raw,
                self.get_acm_plc_communication_state,
                self.get_acm_cbit_sensor_state,
            ),
            name="ACM-SICD",
            daemon=True,
        )
        self._acm_thread.start()

    def enqueue_acm_command(self, cmd: dict[str, int]) -> None:
        """SICD 수신 스레드에서 UI에 적용할 명령을 큐에 넣는다."""
        if (getattr(self, "_closing", False) or not self._oce_comm_allowed()
                or self._acm_stop_event.is_set()):
            return
        self._oce_emergency_stop_active = bool(cmd.get("emergency_stop_active", False))
        runtime = getattr(self, "_async_actions", None)
        if runtime is not None and (
                self._oce_emergency_stop_active or cmd.get("ibit_requested", False)
                or cmd.get("powerdown_active", False)
                or (cmd["turbulence_cmd"] == 0 and self._last_oce_turbulence_cmd != 0)):
            runtime.cancel_starts()
        self._acm_command_queue.put({
            "emergency_stop_active": self._oce_emergency_stop_active,
            "emergency_popup_generation": cmd.get("emergency_popup_generation", 0),
            "emergency_stop_pending": cmd.get("emergency_stop_pending", False),
            "emergency_outputs_confirmed_off": cmd.get("emergency_outputs_confirmed_off", False),
            "powerdown_active": cmd.get("powerdown_active", False),
            "powerdown_generation": cmd.get("powerdown_generation", 0),
            "ibit_requested": cmd.get("ibit_requested", False),
            "ibit_ui_stopped": cmd.get("ibit_ui_stopped"),
            "transmittance_cmd": cmd["transmittance_cmd"],
            "wavelength": cmd["wavelength"],
            "r0_cmd": cmd["r0_cmd"],
            "turbulence_cmd": cmd["turbulence_cmd"],
            "aerosol_supply_state": cmd["aerosol_supply_state"],
            "aerosol_held_transmittance_percent": cmd[
                "aerosol_held_transmittance_percent"
            ],
            "aerosol_output_states": dict(cmd.get("aerosol_output_states", {})),
        })

    def process_acm_command_queue(self) -> None:
        """OCE 명령의 최신값을 Tk 메인 스레드에서 UI에 반영한다."""
        release_results = getattr(self, "_emergency_release_results", None)
        if release_results is not None:
            while True:
                try:
                    generation, error = release_results.get_nowait()
                except Empty:
                    break
                self.finish_emergency_release(generation, error)
        latest_cmd = None
        emergency_seen = False
        transitions = []
        # 처리 상한: UI 큐 처리에 시간을 무제한으로 쓰지 않는다.
        # 반복되는 30Hz 상태 패킷은 CoalescingOCEQueue에서 합쳐지고, 중요한
        # 상태 전환은 FIFO로 남아 원래 순서대로 처리된다.
        for _ in range(24):
            try:
                incoming = self._acm_command_queue.get_nowait()
            except Empty:
                break
            if incoming.get("emergency_popup_generation", 0):
                self.update_emergency_popup(incoming)
            emergency_seen |= bool(incoming.get("emergency_stop_active", False))
            if incoming.get("powerdown_active", False):
                self.apply_oce_powerdown_standby(incoming)
            if incoming.get("ibit_requested", False):
                # IBIT 요청 패킷이 하나뿐이어도 반드시 대기 상태로 전환한다.
                self.apply_oce_ibit_standby(incoming)
            if latest_cmd is not None and latest_cmd.get("_oce_discrete_transition"):
                transitions.append(latest_cmd)
            latest_cmd = incoming

        if latest_cmd is not None:
            if latest_cmd.get("emergency_outputs_confirmed_off", False):
                self.apply_confirmed_emergency_output_ui(
                    latest_cmd.get("emergency_popup_generation", 0))
            if emergency_seen and not latest_cmd.get("emergency_stop_active", False):
                self.apply_oce_emergency_stop()
                self._last_oce_turbulence_cmd = int(latest_cmd["turbulence_cmd"])
            for transition in transitions:
                self.apply_acm_ui_command(transition)
            self.apply_acm_ui_command(latest_cmd)

        if self.running:
            self._acm_command_job = self.after(
                50,
                self.process_acm_command_queue,
            )

    def update_emergency_popup(self, cmd) -> None:
        """M101=1 쓰기 성공 이벤트마다 비상정지 팝업을 하나씩 유지한다(모드를 벗어나도 유지)."""
        generation = int(cmd["emergency_popup_generation"])
        if generation < self._emergency_popup_generation:
            return
        self._emergency_stop_pending = bool(cmd.get("emergency_stop_pending", False))
        if generation > self._emergency_popup_generation:
            self._emergency_popup_generation = generation
            self._emergency_release_busy = False
            self.show_emergency_popup()
            if self._emergency_popup is not None:
                self._emergency_popup_message.configure(
                    text="장비 상태를 확인한 후 해제해 주세요.", fg=UIConfig.BLACK)
        popup = self._emergency_popup
        if popup is not None and popup.winfo_exists():
            self._emergency_release_button.set_enabled(
                not self._emergency_stop_pending and not self._emergency_release_busy)

    def show_emergency_popup(self) -> None:
        """비상정지 팝업을 띄운다(승인된 남색/파란색 디자인, 위쪽에 빈 남색 띠)."""
        if self._closing:
            return
        popup = self._emergency_popup
        if popup is not None and popup.winfo_exists():
            popup.lift()
            return
        popup = tk.Toplevel(self)
        popup.withdraw()
        popup.overrideredirect(True)
        popup.transient(self)
        popup.resizable(False, False)
        popup.configure(bg=UIConfig.MAIN_BG, highlightbackground=UIConfig.NAVY,
                        highlightthickness=2)
        popup.protocol("WM_DELETE_WINDOW", lambda: None)
        self._emergency_popup = popup
        band = tk.Frame(popup, bg=UIConfig.HEADER_BG)
        band.place(x=0, y=0, relwidth=1, height=54)
        panel = tk.Frame(popup, bg=UIConfig.WHITE, highlightbackground=UIConfig.BORDER,
                         highlightthickness=1)
        panel.place(x=20, y=74, width=476, height=180)
        symbol = tk.Canvas(panel, width=38, height=38, bg=UIConfig.WHITE,
                           highlightthickness=0)
        symbol.pack(pady=(18, 10))
        symbol.create_polygon(19, 3, 36, 34, 2, 34, outline=UIConfig.RED,
                              fill=UIConfig.WHITE, width=2)
        symbol.create_text(19, 23, text="!", fill=UIConfig.RED,
                           font=(UIConfig.FONT, 18, "bold"))
        tk.Label(panel, text="장비가 비상정지되었습니다.", bg=UIConfig.WHITE,
                 fg=UIConfig.RED, font=(UIConfig.FONT, 15, "bold"),
                 wraplength=440).pack(pady=(0, 10))
        self._emergency_popup_message = tk.Label(
            panel, text="장비 상태를 확인한 후 해제해 주세요.", bg=UIConfig.WHITE,
            fg=UIConfig.BLACK, font=(UIConfig.FONT, 11), wraplength=440)
        self._emergency_popup_message.pack()
        footer = tk.Frame(popup, width=150, height=46, bg=UIConfig.MAIN_BG)
        footer.place(x=183, y=278, width=150, height=46)
        self._emergency_release_button = GradientButton(
            footer, "해제", 0, 0, 150, 46, toggle=False, mode="green", radius=10,
            font=(UIConfig.FONT, 14, "bold"), text_color=UIConfig.NAVY,
            border_color=UIConfig.NAVY, border_width=1.7,
            command=lambda _state: self.release_emergency_popup())
        self._emergency_release_button.set_enabled(not self._emergency_stop_pending)
        self.update_idletasks()
        x = max(0, self.winfo_rootx() + (self.winfo_width() - 520) // 2)
        y = max(0, self.winfo_rooty() + (self.winfo_height() - 352) // 2)
        popup.geometry(f"520x352+{x}+{y}")
        popup.bind("<Return>", lambda _event: self.release_emergency_popup())
        popup.deiconify()
        popup.update_idletasks()
        popup.lift()
        popup.grab_set()
        popup.focus_set()

    def release_emergency_popup(self) -> None:
        """비상정지 팝업의 [해제] 버튼: 별도 스레드에서 M101 해제를 쓴다."""
        if self._emergency_stop_pending or self._emergency_release_busy or self._closing:
            return
        self._emergency_release_busy = True
        self._emergency_release_button.set_enabled(False)
        generation = self._emergency_popup_generation
        threading.Thread(target=self.write_emergency_release, args=(generation,),
                         name="PLC-Emergency-Release", daemon=True).start()

    def write_emergency_release(self, generation) -> None:
        """작업 스레드는 쓰기와 결과 큐잉만 한다. Tk 호출은 모두 UI 스레드에서 한다."""
        error = None
        try:
            self.plc_controller._emergency_release_handler(generation)
        except Exception as exc:
            error = str(exc)
        self._emergency_release_results.put((generation, error))

    def finish_emergency_release(self, generation, error) -> None:
        """M101 해제 결과를 팝업에 반영한다(실패 시 오류 표시)."""
        if generation != self._emergency_popup_generation:
            return
        self._emergency_release_busy = False
        popup = self._emergency_popup
        if popup is None or not popup.winfo_exists():
            return
        if error is not None:
            self._emergency_popup_message.configure(text="해제 실패: " + error,
                                                    fg=UIConfig.RED)
            self._emergency_release_button.set_enabled(not self._emergency_stop_pending)
            return
        popup.grab_release()
        popup.destroy()
        self._emergency_popup = None

    def apply_acm_ui_command(self, cmd: dict[str, int]) -> None:
        """OCE 파장/구간/모듈 명령과 에어로졸 측정 고정을 Tk 메인 스레드에서 적용."""
        if not self._oce_comm_allowed() or getattr(self, "_closing", False):
            return
        if cmd.get("emergency_stop_active", False):
            self.apply_oce_emergency_stop()
            # 모드 0x04를 벗어날 때 START가 그대로여도 장비를 다시 시작하면 안 된다.
            self._last_oce_turbulence_cmd = int(cmd["turbulence_cmd"])
            return
        if cmd.get("ibit_requested", False):
            self.apply_oce_ibit_standby(cmd)
            return
        if cmd.get("powerdown_active", False) or self.plc_controller._powerdown_command_inhibit.is_set():
            return
        # 파장이 바뀐 패킷에서도 해당 파장 입력칸에만 설정값을 적용한다.
        wavelength = int(cmd["wavelength"])
        laser_name = {0x00: "laser1064", 0x01: "laser589"}.get(wavelength)
        if laser_name is not None and self.selected_vapor_laser != laser_name:
            # OCE 파장 변경은 그래프 체크박스 표시 여부를 바꾸지 않는다.
            self.selected_vapor_laser = laser_name
            self.sync_vapor_laser_display()
        # SICD 광학 ON은 DYNAMIC 시작 때, 레이저 OFF는 발사나 STOP 수신 때 화면에 반영한다.
        # 미터 전원은 BIT/CBIT를 위해 켜 둔다.
        # 이미 성공한 PLC 쓰기를 화면에 반영할 뿐, 다시 쓰지 않는다.
        captions = {"laser589": "레이저 589", "laser1064": "레이저 1064",
                    "powermeter589": "파워미터 589", "powermeter1064": "파워미터 1064"}
        for name, enabled in cmd.get("aerosol_output_states", {}).items():
            button = getattr(self, "vapor_buttons", {}).get(name)
            if button is not None and name in captions:
                button.set_state(enabled)
                button.set_text(f"{captions[name]} {state_text(enabled)}")
        if laser_name is None:
            print("OCE wavelength unsupported:", wavelength)
        aerosol_status = cmd.get("aerosol_supply_state", 0x00)
        self._oce_aerosol_supply_state = aerosol_status
        self._oce_aerosol_held_percent = (
            cmd.get("aerosol_held_transmittance_percent")
            if aerosol_status == 0x03 else None
        )
        if self._oce_aerosol_held_percent is not None:
            # 발사 중 STATIC일 때만 선택 채널의 측정값을 고정한다.
            # 파장 변경 직후에는 과거 대표 별칭에 쓰지 않도록 딕셔너리 우선.
            self._acm_transmittance_percent = self._oce_aerosol_held_percent
            current_box = getattr(self, "vapor_transmittance_current_boxes", {}).get(laser_name)
            if current_box is None:
                current_box = getattr(self, "vapor_transmittance_current_box", None)
            if current_box is not None:
                current_box.set_value(self._oce_aerosol_held_percent)
        transmittance = int(cmd["transmittance_cmd"])
        # 고정된 투과율은 실시간 PID 피드백이 아니다.
        # 외부 발사는 STATIC을 보고한다. 고정값이 있는 예전 대기 상태 패킷도
        # 재시작하지 않고 보수적으로 정지 처리한다.
        pid_status = (0x03 if aerosol_status == 0x01
                      and self._oce_aerosol_held_percent is not None
                      else aerosol_status)
        if laser_name is not None and 0 <= transmittance <= 100:
            # READY는 새 OCE 목표를 계속 받고, STATIC은 마지막 목표를 유지한다.
            if pid_status != 0x03:
                entry = self.vapor_transmittance_entries[laser_name]
                if entry.get_value() != transmittance:
                    entry.set_value(transmittance)
                    self.update_transmittance_reference()
        elif not 0 <= transmittance <= 100:
            print("OCE transmittance out of range:", transmittance)
        self._sync_oce_vapor_pid(pid_status, laser_name, transmittance)

        # 파장별 구간: 1064nm -> 1-1~1-10 / 589nm -> 2-1~2-10.
        r0_cmd = int(cmd["r0_cmd"])
        if laser_name is not None and 0x00 <= r0_cmd <= 0x09:
            section = 2 if wavelength == 0x01 else 1
            zone = r0_cmd + 1
            if self.current_section != section:
                self.select_section(section, True)
                if self.current_section != section:
                    # 가동 중 선택 상태가 다른 구간으로의 안전하지 않은 전환 차단.
                    return
            if self.current_zone != zone:
                self.click_zone(zone, True)
                if self.current_zone != zone:
                    # 요청된 구간 전환이 거부되면 다른 구간에서 START하지 않는다.
                    return
        else:
            print("OCE turbulence section unsupported:", wavelength, r0_cmd)

        # OCE는 같은 난류 명령을 주기적으로 송신한다. 값이 바뀐 경우에만
        # START/STOP과 FAN 모드 변경을 실행해 PLC 명령 반복 및 패턴 1단계
        # 재시작을 방지한다. 0x01에서 시스템 선택을 강제로 ON 하지 않는다.
        turbulence_cmd = int(cmd["turbulence_cmd"])
        if turbulence_cmd in (0x00, 0x01):
            previous_cmd = self._last_oce_turbulence_cmd
            if turbulence_cmd != previous_cmd:
                if turbulence_cmd == 0x01:
                    self.start_oce_turbulence()
                else:
                    # 프로그램 시작 시 들어온 초기 STOP은 저장/RECALL한
                    # 시스템 선택값을 지우지 않는다. 실제 START 이후의
                    # STOP이나 운전 중 STOP에서만 선택을 해제한다.
                    if (previous_cmd == 0x01 or self.system_running
                            or any(self.circulation_active.values())):
                        self.stop_oce_turbulence()
                self._last_oce_turbulence_cmd = turbulence_cmd
        else:
            print("OCE turbulence command unsupported:", turbulence_cmd)

    def apply_oce_ibit_standby(self, cmd) -> None:
        """IBIT 전 UI 재기동 예약 취소. 실제 OFF는 IBIT 작업이 수행."""
        self.apply_oce_emergency_stop()
        self._oce_aerosol_supply_state = 0x00
        self._oce_aerosol_held_percent = None
        if getattr(self, "_oce_vapor_static_hold", False):
            self._release_oce_vapor_static_hold()
        self._oce_pid_target_percent = None
        # 검사 후 같은 START가 반복돼도 자동 재기동하지 않는다.
        self._last_oce_turbulence_cmd = int(cmd["turbulence_cmd"])
        ready = cmd.get("ibit_ui_stopped")
        if ready is not None:
            ready.set()

    def apply_oce_emergency_stop(self) -> None:
        """OCE 비상정지 수신 시 UI 처리: 수증기 시작/퍼지 취소, 튜닝·자동제어 중지, 순환 예약 취소.

        M101 쓰기는 acm_side의 전용 작업이 담당한다.
        """
        self._cancel_vapor_start_and_purge()
        self._oce_vapor_applied_request = None
        self._oce_vapor_resume_after_static = False
        self._oce_vapor_stop_applied = False
        if getattr(self, "_heater_tune_active", False):
            self._heater_tune_stop(reason="OCE 비상정지", emergency=False)
        """M101 제어는 전용 작업이 담당. UI 순환 예약을 취소해 재기동을 방지."""
        if getattr(self, "_vapor_auto_enabled", False):
            self.stop_vapor_autocontrol()
        self._oce_aerosol_supply_state = 0x00
        self._oce_aerosol_held_percent = None
        if getattr(self, "_oce_vapor_static_hold", False):
            self._release_oce_vapor_static_hold()
        self._oce_pid_target_percent = None
        for system in SYSTEMS:
            self.cancel_circulation_job(system)
            self.circulation_active[system] = False
            self.circulation_current_stage[system] = None
            self.circulation_pattern_keys[system] = None
            self.set_circulation_button(system, False)
        if self._cooling_mode_job is not None:
            try:
                self.after_cancel(self._cooling_mode_job)
            except tk.TclError:
                pass
            self._cooling_mode_job = None
        self.set_cooling_mode_button(False)
        self.running_systems.clear()
        self.system_running = False
        self.sync_system_running_state()
        self.update_operation_indicators()

    def apply_oce_powerdown_standby(self, cmd) -> None:
        """OCE 종료준비(PowerDown) 수신 시 UI를 대기 상태로 만든다(세대 번호당 한 번)."""
        generation = int(cmd.get("powerdown_generation", 0))
        if generation <= self._powerdown_ui_generation:
            return
        self._powerdown_ui_generation = generation
        self._cancel_vapor_start_and_purge()
        self._oce_vapor_applied_request = None
        self._oce_vapor_resume_after_static = False
        self._oce_vapor_stop_applied = False
        if getattr(self, "_vapor_auto_enabled", False):
            self.stop_vapor_autocontrol()
        self._oce_aerosol_supply_state = 0x00
        self._oce_aerosol_held_percent = None
        if getattr(self, "_oce_vapor_static_hold", False):
            self._release_oce_vapor_static_hold()
        self._oce_pid_target_percent = None
        for system in SYSTEMS:
            self.cancel_circulation_job(system)
            self.circulation_active[system] = False
            self.circulation_current_stage[system] = None
            self.circulation_pattern_keys[system] = None
            self.circulation_saved_states[system] = {}
            self.set_circulation_button(system, False)
            self.show_basic_fan_selection(system)
        if self._cooling_mode_job is not None:
            try:
                self.after_cancel(self._cooling_mode_job)
            except tk.TclError:
                pass
            self._cooling_mode_job = None
        self.set_cooling_mode_button(False)
        self.running_systems.clear()
        self.system_running = False
        self.sync_system_running_state()
        self._cooling_previous_airflows = None
        self._last_oce_turbulence_cmd = 0
        self._set_vapor_auto_status()
        self.update_operation_indicators()

    def apply_confirmed_emergency_output_ui(self, generation: int) -> None:
        """M201=1 확인 후 출력 버튼을 정지 상태로 표시한다. DAT에 저장된 FAN 선택은 유지한다.

        실제 비상 차단은 PLC가 한다. 난류 FAN 버튼은 운전 상태가 아니라 운전자 선택 설정이므로
        그대로 두고, 나머지 실제 출력 버튼만 OFF로 표시한다. PLC 쓰기나 DAT 수정은 하지 않는다.
        """
        generation = int(generation)
        if generation <= 0 or generation <= getattr(self, "_emergency_ui_off_generation", 0):
            return
        self._emergency_ui_off_generation = generation
        # M201은 확인된 실제 비상 OFF이므로, PBIT·IBIT·UI·SICD에서 남은
        # 예전 명령 펄스 캐시보다 우선한다.
        confirm_pm101_power_off()

        # 수증기 모듈: FOG/FAN, 레이저, 파워미터, 열선.
        names = {
            **{f"humidifier{n}": f"Fog {n}" for n in (1, 2, 3)},
            **{f"dehumidifier{n}": f"Fan {n}" for n in (1, 2, 3)},
            "laser589": "레이저 589", "laser1064": "레이저 1064",
            "powermeter589": "파워미터 589", "powermeter1064": "파워미터 1064",
            "heater_wire1": "열선 1", "heater_wire2": "열선 2",
        }
        for name, label in names.items():
            button = getattr(self, "vapor_buttons", {}).get(name)
            if button is None:
                continue
            if name.startswith(("humidifier", "dehumidifier")):
                button._show_on_color_when_disabled = False
            button.set_state(False)
            button.set_text(f"{label} OFF")

        # 난류 FAN 버튼은 DAT에 저장된 *선택* ON/OFF 상태이지 실제 모터 운전
        # 표시가 아니다. 실제 출력은 PLC 비상정지가 끊으므로, 여기서 운전자 선택을
        # 지우거나 거짓으로 OFF 표시하지 않는다.
        # 임시 순환/냉각 단계 뒤에는 기본 선택으로 되돌려, 화면이
        # DAT에서 읽거나 저장한 값과 같게 한다.
        saved_fans = getattr(self, "basic_fan_states", {})
        for (system, is_heater, fan_no), button in getattr(self, "fan_buttons", {}).items():
            key = (system, is_heater, fan_no)
            selected = bool(saved_fans.get(key, button.state))
            button.set_state(selected)
            button.set_text(fan_button_text(system, fan_no, is_heater, selected))

        # 난류 입구/출구 밸브도 비상 OFF 목록에 포함된다.
        for (valve_no, direction), button in getattr(self, "valve_buttons", {}).items():
            button.set_state(False)
            button.set_text(valve_button_text(valve_no, direction, False))

        # 냉각수 순환 통합 버튼 초기화
        for name in (
            "turbulence_circulation_button",
            "vapor_circulation_button",
        ):
            button = getattr(self, name, None)
            if button is not None:
                button.set_state(False)
                button.set_text("냉각수 순환 OFF")

        # M201이 비상정지 완료를 확인했으므로, 다음 PLC 상태 읽기 전까지
        # 운전 표시등이 예전 히터/칠러 RUN 상태를 계속 보여주면 안 된다.
        # 이후 정기 폴링이 실제 값으로 덮어쓴다.
        cached = getattr(self, "_last_plc_values", None)
        if isinstance(cached, dict):
            for name in ("heater1_running", "heater2_running", "chiller_running"):
                cached[name] = False
        if hasattr(self, "_cooling_previous_airflows"):
            # 비상정지 후 예전 냉각 작업의 풍량 캐시 때문에
            # "냉각모드 동작 중"으로 잘못 보이지 않게 한다.
            self._cooling_previous_airflows = None
        self.update_operation_indicators()
        print(f"[비상정지 UI] M201=1 확인: 출력 OFF 표시 동기화, 난류 FAN DAT 선택상태 유지 (세대={generation})")

    def _sync_vapor_control_buttons(self, *, locked: bool | None = None) -> None:
        """PID 운전 중에는 반대 채널 버튼을 잠그고, STATIC에서는 둘 다 잠근다."""
        if locked is None:
            locked = bool(getattr(self, "_oce_vapor_static_hold", False))
        buttons = getattr(self, "vapor_auto_buttons", {})
        active = bool(getattr(self, "_vapor_auto_enabled", False))
        selected = getattr(self, "_vapor_auto_laser", None)
        for laser, button in buttons.items():
            enabled = active and selected == laser
            button.set_state(enabled)
            button.set_text(f"{'589' if laser == 'laser589' else '1064'} 제어 {'ON' if enabled else 'OFF'}")
            button.set_enabled(not locked and (not active or enabled))

    def _set_oce_vapor_mode_indicator(self, status: int) -> None:
        """발사 중 STATIC만 두 제어를 잠근다. READY는 조절 가능하다."""
        self._sync_vapor_control_buttons(locked=status == 0x03)

    def _release_oce_vapor_static_hold(self) -> None:
        """FOG/FAN 설정값은 그대로 두고 조작 잠금만 푼다."""
        if not getattr(self, "_oce_vapor_static_hold", False):
            return
        self._oce_vapor_static_hold = False
        self._oce_vapor_static_snapshot = None
        for entry in (*self.vapor_fog_current_boxes.values(), self.vapor_fan_speed_entry):
            entry.configure(state="normal", fg=UIConfig.BLACK)
        for name in (*[f"humidifier{no}" for no in (1, 2, 3)],
                     *[f"dehumidifier{no}" for no in (1, 2, 3)]):
            button = self.vapor_buttons[name]
            button._show_on_color_when_disabled = False
            button.set_enabled(True)
        # 발사가 끝나면 측정 레이저는 다시 UI로 조작한다.
        for name in ("laser589", "laser1064", "powermeter589", "powermeter1064"):
            self.vapor_buttons[name].set_enabled(True)
        self._set_oce_vapor_mode_indicator(0x00)
        print("[OCE 수증기] FOG/FAN 출력 고정 해제")

    def _hold_oce_vapor_static(self, status: int) -> None:
        """큐의 PID 쓰기를 멈추고 최신 FOG/FAN 값과 ON 상태를 유지한다(외부 발사 STATIC)."""
        if getattr(self, "_oce_vapor_static_hold", False):
            # READY -> STATIC(또는 반대) 전환은 새 FOG/FAN 스냅샷 없이 올 수 있지만,
            # 운전자는 새 모드를 볼 수 있어야 한다.
            self._set_oce_vapor_mode_indicator(status)
            return
        # 캡처 전에 완료된 비동기 PLC 쓰기 결과를 먼저 반영한다.
        for future, entry_value in zip(
                getattr(self, "_vapor_auto_pending", []),
                getattr(self, "_vapor_auto_pending_values", []) or []):
            if future.done():
                try:
                    future.result()
                except Exception:
                    continue
                entry, value = entry_value
                entry.set_value(f"{value:.1f}")
        if getattr(self, "_vapor_auto_enabled", False):
            if getattr(self, "_vapor_auto_from_oce", False):
                self._oce_vapor_resume_after_static = True
            self.stop_vapor_autocontrol()
        snapshot = {
            "fog_percent": {no: self.vapor_fog_current_boxes[no].get_value()
                            for no in (1, 2, 3)},
            "fan_percent": self.vapor_fan_speed_entry.get_value(),
            "on": {name: bool(self.vapor_buttons[name].state)
                   for name in (*[f"humidifier{no}" for no in (1, 2, 3)],
                                *[f"dehumidifier{no}" for no in (1, 2, 3)])},
        }
        # 레이저 운전 진입 시 이미 켜져 있던 FOG/FAN을 끄면 안 된다.
        # 전환 시 한 번, 이전에 ON이던 장치만 다시 ON 명령하며, OFF 장치를
        # 켜지는 않는다. 먼저 남아 있는 반대쪽 OFF 명령을 지운다.
        # 안전/진단 금지가 우선: PLC를 쓸 수 없거나 비상정지/IBIT 중이면
        # ON 명령을 보내지 않는다.
        if self._vapor_control_ready():
            failed = []
            for name, was_on in snapshot["on"].items():
                if was_on and not self.write_vapor_command(name, True):
                    failed.append(name)
            if failed:
                print(f"[OCE 수증기] FOG/FAN 유지 명령 실패: {failed}")
        else:
            print("[OCE 수증기] PLC/안전 인터록 미준비: ON 재확인 생략")
        self._oce_vapor_static_snapshot = snapshot
        self._oce_vapor_static_hold = True
        # 외부 발사는 측정 레이저만 막는다. 미터 UI 조작은 BIT/CBIT(와
        # 운전자의 명시적 전원 명령)를 위해 사용 가능하게 둔다.
        for name in ("laser589", "laser1064"):
            self.vapor_buttons[name].set_enabled(False)
        for entry in (*self.vapor_fog_current_boxes.values(), self.vapor_fan_speed_entry):
            entry.configure(state="readonly", fg=UIConfig.WHITE)
        for name, was_on in self._oce_vapor_static_snapshot["on"].items():
            button = self.vapor_buttons[name]
            title = "Fog" if name.startswith("humidifier") else "Fan"
            number = name[-1]
            # 회색 비활성 버튼은 실제로 ON이어도 OFF처럼 보였다.
            # 마지막 상태/문구/강조색을 그대로 유지하되, 출력 유지 모드에서는
            # 클릭을 거부한다.
            button._show_on_color_when_disabled = True
            button.set_state(was_on)
            button.set_text(f"{title} {number} {state_text(was_on)}")
            button.set_enabled(False)
        self._set_oce_vapor_mode_indicator(status)
        print(f"[OCE 수증기] 상태=0x{status:02X} FOG/FAN 마지막 출력·ON 상태 고정: "
              f"{self._oce_vapor_static_snapshot}")

    def _sync_oce_vapor_pid(self, status: int, laser: str | None,
                            transmittance: int) -> None:
        """OCE 에어로졸 상태(0 정지, 1 DYNAMIC, 2 READY, 3 STATIC)에 맞춰 투과율 PID를 시작·유지·정지한다."""
        if status == 0x03:
            self._oce_vapor_stop_applied = False
            self._hold_oce_vapor_static(status)
            return
        self._release_oce_vapor_static_hold()
        if status not in (0x01, 0x02):
            self._cancel_vapor_start_and_purge()
            self._oce_pid_target_percent = None
            self._oce_vapor_applied_request = None
            self._oce_vapor_ready_windows = 0
            self._oce_vapor_feedback_ready = False
            self._oce_vapor_feedback_target = None
            self._oce_vapor_resume_after_static = False
            self._oce_vapor_pid_retry_at = 0.0
            if not getattr(self, "_oce_vapor_stop_applied", False):
                now = time.monotonic()
                if now >= getattr(self, "_oce_vapor_stop_retry_at", 0.0):
                    ok = self._stop_vapor_pid_and_outputs()
                    self._oce_vapor_stop_applied = ok
                    if not ok:
                        self._oce_vapor_stop_retry_at = now + 1.0
            return
        self._oce_vapor_stop_applied = False
        if laser not in VAPOR_LASER_DEVICES or not 0 <= transmittance <= 100:
            self._oce_pid_target_percent = None
            self._oce_vapor_applied_request = None
            self._oce_vapor_resume_after_static = False
            if self._vapor_auto_enabled:
                self.stop_vapor_autocontrol()
            return
        target = float(transmittance)
        request = (laser, target)
        same_request = self._oce_vapor_applied_request == request
        if self._vapor_auto_enabled:
            if (self._vapor_auto_from_oce and self._vapor_auto_laser == laser
                    and same_request):
                return
            self.stop_vapor_autocontrol()
            self._oce_vapor_pid_retry_at = 0.0
        if self._oce_pid_target_percent != target:
            self._oce_vapor_ready_windows = 0
            self._oce_vapor_feedback_ready = False
            self._oce_vapor_feedback_target = None
            self._oce_vapor_pid_retry_at = 0.0
        self._oce_pid_target_percent = target
        preserve = self._oce_vapor_resume_after_static and same_request
        if not preserve:
            self._oce_vapor_resume_after_static = False
            self._oce_vapor_applied_request = None
        now = time.monotonic()
        if now < self._oce_vapor_pid_retry_at:
            return
        self._oce_vapor_pid_retry_at = now + 1.0
        meter = "powermeter589" if laser == "laser589" else "powermeter1064"
        if not self._vapor_control_ready():
            issue = "PLC/안전 인터록 미준비"
        elif not self.vapor_buttons[laser].state:
            issue = "요청 파장 레이저 ON 명령 완료 대기"
        elif not self.vapor_buttons[meter].state:
            issue = "요청 파장 파워미터 ON 명령 완료 대기"
        else:
            issue = None
        if issue:
            if issue != self._oce_vapor_pid_last_issue:
                print(f"[OCE 동적 PID] 시작 대기: {issue}")
            self._oce_vapor_pid_last_issue = issue
            if not preserve and self._vapor_control_ready() and any(
                    self.vapor_buttons[f"humidifier{no}"].state for no in (1, 2, 3)):
                self._stop_vapor_pid_and_outputs()
            return
        self._oce_vapor_pid_last_issue = None
        self.toggle_vapor_autocontrol(True, laser=laser, from_oce=True,
                                      preserve_outputs=preserve)
        if self._vapor_auto_enabled:
            self._oce_vapor_applied_request = request
            self._oce_vapor_resume_after_static = False
        elif not preserve and self._vapor_control_ready() and any(
                self.vapor_buttons[f"humidifier{no}"].state for no in (1, 2, 3)):
            self._stop_vapor_pid_and_outputs()

    def start_oce_turbulence(self) -> None:
        """OCE 난류 START: UI에서 선택된 시스템만 시작하고 해당 히터/쿨러 FAN을 순환모드로 만든다.

        히터 튜닝 중이면 보류한다.
        """
        if getattr(self, "_heater_tune_active", False):
            print("OCE 난류 START 보류: 히터 튜닝 진행 중")
            return
        """UI에서 선택된 시스템만 START하고 해당 H/C FAN을 순환모드로 만든다."""
        selected = {
            system for system in SYSTEMS
            if self.system_select_buttons[system - 1].state
        }
        if not selected:
            print("OCE START 보류: 선택된 히터·쿨러 시스템이 없습니다.")
            return

        # 순환 가능한 패턴이 없으면 히터/칠러부터 시작하지 않는다.
        # OCE START는 순환모드와 묶인 명령이므로 두 기능이 함께 준비되어야 한다.
        pattern_key = self.current_pattern_key()
        target = selected if not self.system_running else (selected & self.running_systems)
        missing = [
            system for system in sorted(target)
            if not self.has_runnable_pattern(system, pattern_key)
        ]
        if missing:
            print(
                f"OCE START 보류: {pattern_key}구간 시스템 {missing} "
                "FAN 순환 패턴 유지시간이 모두 0초입니다."
            )
            return

        enabled_modes = []
        if not self.system_running:
            # START 전에 모드를 선택해 기본 FAN 출력이 잠깐 켜지지 않게 한다.
            for system in sorted(selected):
                if not self.circulation_active[system]:
                    self.click_circulation(system)
                    enabled_modes.append(system)
            self.on_button("start", True)
        if not self.system_running:
            for system in enabled_modes:
                self.circulation_active[system] = False
                self.set_circulation_button(system, False)
            print("OCE START 실패: PLC START 명령 실패로 순환을 시작하지 않습니다.")
            return

        # 실제로 구동 중이며 UI에서 선택된 시스템에만 순환을 적용한다.
        for system in sorted(selected & self.running_systems):
            if self.circulation_active[system]:
                continue  # 기존 순환은 이어가며 1단계부터 다시 시작하지 않는다.
            self.click_circulation(system)
            if not self.circulation_active[system]:
                print(f"OCE FAN 순환 실패: 시스템 {system} PLC 명령을 확인하세요.")
                # 순환 불능인데 히터/칠러만 운전하는 상황을 방지한다.
                self.stop_oce_turbulence()
                return

    def stop_oce_turbulence(self) -> None:
        """OCE 난류 STOP: 실제 출력은 정지하되 다음 START용 시스템 선택은 유지한다.

        히터 튜닝 중이면 튜닝을 정지한다.
        """
        if getattr(self, "_heater_tune_active", False):
            self._heater_tune_stop(reason="OCE 난류 STOP")
            return
        """OCE STOP: 실제 출력을 정지하되 다음 START용 시스템 선택은 유지한다.

        선택 버튼을 OFF로 바꾸면 이후 OCE START에서 선택된 시스템이 0개가
        되어 재시작이 영구 보류된다. 저장된 구간별 선택과 UI 선택은 별개로
        변경하지 않으며, STOP은 히터/칠러/FAN 순환만 정지한다.
        """
        for system in SYSTEMS:
            self.cancel_circulation_job(system)
        if self.system_running:
            self.on_button("stop", True)
        # PLC STOP 실패 시에도 선택은 유지하되 system_running이 True로
        # 남으므로 다음 START로 잘못 재진입하지 않는다.

    def snapshot_saved_turbulence_patterns(self) -> None:
        """화면 편집과 분리된, 마지막 DAT 저장/로드 기준을 원자적으로 갱신."""
        selections = self.pattern_data.get("selections", {})
        self._saved_turbulence_patterns = {
            key: {
                "settings": dict(settings),
                "selections": (tuple(selections[key])
                               if selections.get(key) is not None else None),
            }
            for key, settings in self.pattern_data.get("settings", {}).items()
        }

    def get_acm_turbulence_readiness(self) -> dict[str, str | int]:
        """Tk/PLC 직접 접근 없이 저장 패턴과 최근 PLC 온도로 준비완료 판정."""
        key = self.current_pattern_key()
        result = {"turbulence_pattern_key": key, "turbulence_ready_done": 0}
        saved = self._saved_turbulence_patterns.get(key)
        if (not saved or not self.system_running or not self._turbulence_status_received
                or not self.get_acm_plc_communication_state()):
            return result
        selections = saved["selections"]
        if selections is None or len(selections) != len(SYSTEMS):
            return result  # 선택정보가 없는 이전 DAT를 모두 선택으로 가정하지 않는다.
        selected = {system for system, chosen in zip(SYSTEMS, selections) if chosen}
        if (not selected or not selected.issubset(self.running_systems)
                or not all(self.circulation_active.get(system, False) for system in selected)):
            return result  # START 보류/실패 또는 미가동 시스템으로 완료 판정 방지
        settings = saved["settings"]
        current = self._last_plc_values.copy()
        pairs = [(f"system{system}_heating_set", f"heater{system}_current")
                 for system in sorted(selected)]
        # 칠러는 공용이므로 시스템 2만 선택해도 공용 냉각 설정을 확인한다.
        pairs.append(("system1_cooling_set", "chiller_current"))
        try:
            for target_key, current_key in pairs:
                target = float(settings[target_key])
                actual = float(current[current_key])
                # PLC의 0.1℃ 표시값과 저장값의 정확한 일치. 임의 허용오차 없음.
                if not (math.isfinite(target) and math.isfinite(actual) and target == actual):
                    return result
        except (KeyError, TypeError, ValueError, OverflowError):
            return result
        result["turbulence_ready_done"] = 1
        return result

    def get_acm_ui_state(self) -> dict[str, int | float | str]:
        """SICD 스레드에 Tk 위젯 접근 없이 UI 상태를 제공한다."""
        return {
            "wavelength_return": (
                0x00 if self.selected_vapor_laser == "laser1064" else 0x01
            ),
            "transmittance_percent": self._acm_transmittance_percent,
            "vapor_feedback_ready": bool(
                self._vapor_auto_enabled and self._vapor_auto_from_oce
                and self._oce_vapor_feedback_ready
                and self._oce_vapor_feedback_target == self._oce_pid_target_percent
            ),
            "vapor_feedback_laser": self._vapor_auto_laser,
            "vapor_feedback_target": self._oce_pid_target_percent,
            **self.get_acm_turbulence_readiness(),
        }

    def get_acm_plc_communication_state(self) -> bool:
        """OCE 스레드에 추가 PLC 읽기 없이 최근 통신상태를 제공한다."""
        if not ENABLE_PLC:
            return False
        last_status_at = self._last_plc_status_at
        heartbeat = getattr(self, "_plc_heartbeat", None)
        return bool(
            self._plc_runtime_connected
            and last_status_at is not None
            and time.monotonic() - last_status_at <= PLC_STATUS_STALE_SECONDS
            and (heartbeat is None or heartbeat.snapshot().healthy)
        )

    def get_acm_cbit_sensor_state(self) -> dict[str, int]:
        """1초 주기 CBIT 센서 결과(읽기 전용). Tk 접근이나 PLC 입출력 없음."""
        values, measured_at = self._cbit_sensor_snapshot
        if measured_at is None:
            return {key: 0 for key in CBIT_SENSOR_KEYS}
        age = time.monotonic() - measured_at
        status = dict(values)
        # 하트비트나 UI 상태 읽기가 잠깐 끊겼다고 온도계 자체가 고장 난 것은 아니다.
        # 마지막으로 확인된 원시 온도 결과를 최대 10초 동안
        # 유지한다. 상태 읽기가 계속 안 되면 결국 FAIL을 보고한다.
        if age > CBIT_TEMPERATURE_MAX_SAMPLE_AGE_SEC:
            status["turbulence_chamber_temp_sensor_ok"] = 0
            status["aerosol_temp_sensor_ok"] = 0
        if age > PLC_STATUS_STALE_SECONDS:
            status["power_meter_ok"] = 0
        return status

    def check_plc_communication(
        self,
        controller: PLCController | None = None,
    ) -> bool:
        """PBIT 시작 전 D 주소의 통신상태를 확인한다. M주소는 읽지 않는다."""
        plc = controller or self.plc_controller
        checked_word_count = 0

        try:
            # D는 항목별 워드 수에 맞춰 ReadDeviceBlock2 방식으로 읽는다.
            # 반환값은 PLC 정수 데이터 목록이며, DINT는 하위·상위 2워드이다.
            for start_device, word_count in PBIT_PROGRAM_D_DEVICES:
                values = plc.read_device_block2(
                    start_device,
                    word_count,
                )
                if len(values) != word_count:
                    raise PLCError(
                        f"{start_device} 블록 읽기 실패: "
                        f"{word_count}워드 요청, {len(values)}워드 반환"
                    )
                checked_word_count += word_count

        except PLCError as error:
            print(
                "[통신상태] PLC 통신 불량: "
                f"{checked_word_count}워드 확인 후 실패 - {error}"
            )
            return False

        print(
            "[통신상태] PLC 통신 정상: "
            f"D 시작주소 {len(PBIT_PROGRAM_D_DEVICES)}개 "
            f"({checked_word_count}워드), "
            f"총 {checked_word_count}워드 확인 완료"
        )
        return True

    def _load_indicator_images(self, app_directory: Path) -> None:
        """image 폴더의 표시등·메뉴 아이콘 이미지를 읽는다."""
        self.green_indicator_image = tk.PhotoImage(file=app_directory / "image" / "GreenCircle.png")
        self.orange_indicator_image = tk.PhotoImage(file=app_directory / "image" / "OrangeCircle.png")
        self.check_indicator_image = tk.PhotoImage(
            file=app_directory / "image" /  "Check_32x32.png"
        )
        self.wind_menu_image = tk.PhotoImage(
            file=app_directory / "image" / "wind.png"
        ).subsample(2, 2)
        self.water_vapor_menu_image = tk.PhotoImage(
            file=app_directory / "image" / "water vapor.png"
        ).subsample(2, 2)
        self.uncheck_indicator_image = tk.PhotoImage(
            file=app_directory / "image" / "UnCheck_32x32.png"
        )

    def _initialize_pattern_storage(self, app_directory: Path) -> None:
        """30개 구간의 난류패턴 저장 경로와 초기 데이터를 준비한다."""
        self.pattern_file_path = app_directory / TURBULENCE_NAME
        self.pattern_data = self.create_default_pattern_data()
        self.pattern_widget_section = 1
        self.pattern_widget_zone = 1
        self.load_pattern_file()

    # 공통 화면 ---------------------------------------------------------
    def enable_numeric_keypads(self) -> None:
        """모든 설정 입력칸과 하단 설정값에 터치 키패드를 연결한다."""
        for widget in self.iter_descendants(self):
            if not isinstance(widget, ValueEntry):
                continue
            attach_numeric_keypad(
                widget,
                get_value=lambda entry=widget: entry.var.get(),
                set_value=lambda value, entry=widget: self.apply_keypad_value(
                    entry, value
                ),
            )

        for label in self.cooling_setting_labels:
            attach_numeric_keypad(
                label,
                get_value=label.get_text_value,
                set_value=lambda value, label=label: self.set_cooling_setting(label, value),
            )

    @staticmethod
    def iter_descendants(parent: tk.Misc) -> Iterator[tk.Misc]:
        """위젯의 모든 하위 위젯을 재귀적으로 돌려준다."""
        for child in parent.winfo_children():
            yield child
            yield from EquipmentUI.iter_descendants(child)

    def apply_keypad_value(self, entry: ValueEntry, value: str) -> None:
        """키패드 입력값을 적용하고 관련 화면 표시를 즉시 갱신한다."""
        if self.cooling_mode_is_active() and entry in self.textboxes.values():
            messagebox.showwarning("입력 제한", "냉각모드 OFF 후 일반 운전 설정값을 변경하세요.")
            return
        if (getattr(self, "_vapor_dry_active", False)
                and entry is getattr(self, "vapor_fan_speed_entry", None)):
            messagebox.showwarning("Dry Mode", "퍼지 종료 후 FAN 속도를 변경하세요.")
            return
        if (getattr(self, "_oce_vapor_static_hold", False)
                and (entry in getattr(self, "vapor_fog_current_boxes", {}).values()
                     or entry is getattr(self, "vapor_fan_speed_entry", None))):
            messagebox.showwarning("정적제어 중", "정적제어 종료 후 FOG/FAN 출력을 변경하세요.")
            return
        if (getattr(self, "_vapor_auto_enabled", False)
                and (entry in getattr(self, "vapor_fog_current_boxes", {}).values()
                     or entry is getattr(self, "vapor_fan_speed_entry", None))):
            messagebox.showwarning("자동제어 중", "제어 OFF 후 FOG/FAN 설정을 변경하세요.")
            return
        # 키패드 입력도 비선택 파장의 읽기전용 잠금을 우회하지 못한다.
        selected = getattr(self, "selected_vapor_laser", "laser589")
        for mapping_name in ("vapor_transmittance_entries", "vapor_powermeter_reference_entries"):
            for channel, candidate in getattr(self, mapping_name, {}).items():
                if entry is candidate and channel != selected:
                    return
        self._vapor_dirty_entries.add(entry)
        entry.set_value(value)
        if entry is getattr(self, "vapor_interval_entry", None):
            # 터치 키패드는 키보드 입력 검사와 FocusOut을 거치지 않는다.
            self.normalize_vapor_interval_entry()
            return
        if entry is self.textboxes.get("system1_heating_set"):
            self.write_heater_temperature_setpoint(1, value)
        elif entry is self.textboxes.get("system2_heating_set"):
            self.write_heater_temperature_setpoint(2, value)
        elif entry is self.textboxes.get("system1_cooling_set"):
            self.write_cooling_temperature_setpoint(value)
        elif entry in self.vapor_transmittance_entries.values():
            self.update_transmittance_reference()
        elif entry in self.vapor_powermeter_reference_entries.values():
            self.save_vapor_reference_settings()
        elif entry is self.vapor_sample_count_entry:
            self.draw_transmittance_data()
        elif entry is self.vapor_fan_speed_entry:
            self.write_vapor_fan_input_percent(value)
        elif entry is self.vapor_rise_time_entry:
            self.write_vapor_rise_time_setpoint(value)
        elif entry in self.vapor_fog_current_boxes.values():
            fog_no = next(no for no, widget in self.vapor_fog_current_boxes.items() if widget is entry)
            self.write_vapor_fog_input_percent(fog_no, value)
        elif entry is self.vapor_heater_entries.get(1):
            if self.write_vapor_heater_temperature_setpoint(1, value):
                self._vapor_dirty_entries.discard(entry)
        elif entry is self.vapor_heater_entries.get(2):
            if self.write_vapor_heater_temperature_setpoint(2, value):
                self._vapor_dirty_entries.discard(entry)
        else:
            for textbox_name, device in AIRFLOW_SETPOINT_DEVICES.items():
                if entry is self.textboxes.get(textbox_name):
                    self.write_airflow_setpoint(device, value)
                    break

    def update_clock(self) -> None:
        """모든 화면의 시계를 1초마다 갱신한다."""
        now = datetime.now().strftime("%Y/%m/%d %H:%M:%S")
        for label in self.clock_labels:
            label.configure(text=now)
        if self.running:
            self._clock_job = self.after(CLOCK_REFRESH_MS, self.update_clock)

    # 수동 / 중앙제어 --------------------------------------------------

    def initialize_control_mode_overlay(self) -> None:
        """중앙제어 덮개와 하위 위젯의 입력 차단을 준비한다."""
        for sequence in (
            "<ButtonPress>", "<ButtonRelease>", "<MouseWheel>",
            "<KeyPress>", "<KeyRelease>",
        ):
            self.bind_class(self._central_guard_tag, sequence, self._guard_manual_input)
        mode_widgets = {
            button for buttons in self.control_mode_buttons.values()
            for button in buttons.values()
        }
        for page in self.pages.values():
            for widget in self.iter_descendants(page):
                if widget not in mode_widgets:
                    widget.bindtags((self._central_guard_tag, *widget.bindtags()))
        self.bind("<Configure>", self._on_control_window_event, add="+")
        self.bind("<Map>", self._on_control_window_event, add="+")
        self.bind("<Unmap>", self._on_control_window_event, add="+")
        self.sync_control_mode_overlay()

    def _guard_manual_input(self, _event=None):
        """중앙제어 모드에서는 수동 입력을 막는다."""
        if self.control_mode == "central":
            return "break"
        return None

    def set_control_mode(self, mode: str) -> None:
        """제어 모드를 'manual'(수동) 또는 'central'(중앙제어)로 바꾼다. 중앙제어로 가면 수동 수증기 운전을 정리한다."""
        if mode not in ("manual", "central"):
            raise ValueError(f"Unknown control mode: {mode}")
        if self.control_mode == mode:
            return
        if mode == "central":
            manual_active = (self._vapor_sequence_pending or self._vapor_dry_active
                             or (self._vapor_auto_enabled and not self._vapor_auto_from_oce))
            self._cancel_vapor_start_and_purge()
            if manual_active:
                self._stop_vapor_pid_and_outputs()
            self._oce_vapor_applied_request = None
            self._oce_vapor_resume_after_static = False
            self._oce_vapor_stop_applied = False
        self.control_mode = mode
        self._sync_acm_communication()
        for buttons in self.control_mode_buttons.values():
            for name, button in buttons.items():
                button.set_state(name == mode)
        # 숫자 키패드의 모달 상태를 남기지 않는다.
        keypad = getattr(self, "_numeric_keypad", None)
        if mode == "central" and keypad is not None and keypad.winfo_exists():
            keypad.close()
        self.sync_control_mode_overlay()
        self.focus_set()
        if mode == "central":
            self._watch_control_overlay()
        else:
            if self._central_overlay_watch_job is not None:
                self.after_cancel(self._central_overlay_watch_job)
                self._central_overlay_watch_job = None
            self._central_last_foreground = None

    def _on_control_window_event(self, event) -> None:
        """창 이동/크기 변경 시 중앙제어 오버레이 위치 갱신을 예약한다."""
        if event.widget is not self or not self.running:
            return
        if self.control_mode != "central":
            return
        if self._central_overlay_job is None:
            self._central_overlay_job = self.after(30, self._refresh_control_overlay)

    def _refresh_control_overlay(self) -> None:
        """중앙제어 오버레이를 다시 맞춘다."""
        self._central_overlay_job = None
        if self.running:
            self.sync_control_mode_overlay()

    @staticmethod
    def _native_window_handle(window):
        """Tk 내부 위젯 대신 Windows 최상위 래퍼 HWND를 얻는다."""
        import ctypes
        from ctypes import wintypes
        user32 = ctypes.windll.user32
        user32.GetAncestor.argtypes = (wintypes.HWND, wintypes.UINT)
        user32.GetAncestor.restype = wintypes.HWND
        return user32.GetAncestor(window.winfo_id(), 2)

    def _overlay_button_rects(self):
        """전체 덮개에서 원래 모드 버튼 자리 두 곳만 입력을 통과시킨다."""
        buttons = self.control_mode_buttons.get(self.current_page, {})
        x, y = self.winfo_rootx(), self.winfo_rooty()
        return tuple(
            (
                mode,
                button.winfo_rootx() - x,
                button.winfo_rooty() - y,
                button.winfo_width(),
                button.winfo_height(),
            )
            for mode, button in buttons.items()
        )

    def _set_overlay_region(self, width, height, button_rects) -> None:
        """(Windows) 오버레이 창에서 모드 버튼 영역만 구멍을 뚫어 클릭이 통과하게 한다."""
        if sys.platform != "win32":
            return
        import ctypes
        from ctypes import wintypes
        gdi32, user32 = ctypes.windll.gdi32, ctypes.windll.user32
        gdi32.CreateRectRgn.argtypes = (ctypes.c_int,) * 4
        gdi32.CreateRectRgn.restype = wintypes.HANDLE
        gdi32.CombineRgn.argtypes = (wintypes.HANDLE, wintypes.HANDLE, wintypes.HANDLE, ctypes.c_int)
        gdi32.CombineRgn.restype = ctypes.c_int
        gdi32.DeleteObject.argtypes = (wintypes.HANDLE,)
        gdi32.DeleteObject.restype = wintypes.BOOL
        user32.SetWindowRgn.argtypes = (wintypes.HWND, wintypes.HANDLE, wintypes.BOOL)
        user32.SetWindowRgn.restype = ctypes.c_int
        region = gdi32.CreateRectRgn(0, 0, width, height)
        if not region:
            raise OSError("덮개 영역 생성 실패")
        try:
            for _mode, x, y, w, h in button_rects:
                hole = gdi32.CreateRectRgn(x, y, x + w, y + h)
                if not hole:
                    raise OSError("모드 버튼 통과 영역 생성 실패")
                try:
                    if not gdi32.CombineRgn(region, region, hole, 4):  # RGN_DIFF(영역 빼기)
                        raise OSError("모드 버튼 통과 영역 설정 실패")
                finally:
                    gdi32.DeleteObject(hole)
            if not user32.SetWindowRgn(self._native_window_handle(self._central_overlay), region, True):
                raise OSError("덮개 윈도우 영역 적용 실패")
            # 성공 시 영역의 소유권은 Windows로 이전된다.
            region = None
        finally:
            if region:
                gdi32.DeleteObject(region)

    def _overlay_pointer_press(self, event):
        """오버레이 클릭 처리: 모드 버튼 위치면 모드를 바꾸고, 그 외 클릭은 막는다."""
        # 비-Windows 환경 또는 네이티브 영역 설정 실패 시에도 두 모드 버튼만 허용한다.
        for mode, x, y, width, height in self._overlay_button_rects():
            if x <= event.x < x + width and y <= event.y < y + height:
                self.set_control_mode(mode)
                break
        return "break"

    def _raise_control_overlay(self) -> None:
        """중앙제어 오버레이를 메인 창 위로 올린다."""
        overlay = self._central_overlay
        if overlay is None or overlay.state() != "normal":
            return
        if sys.platform == "win32":
            import ctypes
            from ctypes import wintypes
            user32 = ctypes.windll.user32
            user32.SetWindowPos.argtypes = (
                wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int,
                ctypes.c_int, ctypes.c_int, wintypes.UINT,
            )
            user32.SetWindowPos.restype = wintypes.BOOL
            # HWND_TOP, SWP_NOSIZE | SWP_NOMOVE | SWP_NOACTIVATE (크기·위치 유지, 활성화 안 함).
            # 포커스를 빼앗거나 다른 프로그램 위에 항상 표시하지 않는다.
            if not user32.SetWindowPos(self._native_window_handle(overlay), 0, 0, 0, 0, 0, 0x0013):
                overlay.lift(self)
        else:
            overlay.lift(self)

    def _control_overlay_is_behind_main(self) -> bool:
        """전경창이 같아도 제목표시줄 클릭으로 바뀐 실제 창 순서를 확인한다."""
        overlay = self._central_overlay
        if overlay is None or overlay.state() != "normal":
            return True
        if sys.platform != "win32":
            return False
        import ctypes
        from ctypes import wintypes
        get_window = ctypes.windll.user32.GetWindow
        get_window.argtypes = (wintypes.HWND, wintypes.UINT)
        get_window.restype = wintypes.HWND
        main_handle = self._native_window_handle(self)
        window = self._native_window_handle(overlay)
        visited = set()
        while window and window not in visited:
            visited.add(window)
            window = get_window(window, 3)  # GW_HWNDPREV: 현재 창 바로 위의 창
            if window == main_handle:
                return True
        return False

    def _watch_control_overlay(self) -> None:
        """중앙제어 중 오버레이가 계속 메인 창 위에 있도록 주기적으로 확인한다."""
        self._central_overlay_watch_job = None
        if not self.running or self.control_mode != "central":
            return
        if sys.platform == "win32":
            import ctypes
            from ctypes import wintypes
            get_foreground = ctypes.windll.user32.GetForegroundWindow
            get_foreground.restype = wintypes.HWND
            foreground = get_foreground()
            main_handle = self._native_window_handle(self)
        else:
            foreground = id(self) if self.focus_displayof() is not None else None
            main_handle = id(self)
        # 전경창 변경뿐 아니라 메인 창이 덮개 위로 올라간 경우도 복원한다.
        # 이미 덮개가 위에 있으면 SetWindowPos를 반복하지 않는다.
        if (
            foreground == main_handle
            and self.winfo_ismapped()
            and (
                foreground != self._central_last_foreground
                or self._control_overlay_is_behind_main()
            )
        ):
            self.sync_control_mode_overlay()
            self._raise_control_overlay()
        self._central_last_foreground = foreground
        self._central_overlay_watch_job = self.after(150, self._watch_control_overlay)

    def sync_control_mode_overlay(self) -> None:
        """프로그램 내부 전체를 덮고 두 모드 버튼 자리만 제외한다."""
        overlay = self._central_overlay
        if self.control_mode != "central" or not self.winfo_ismapped():
            if overlay is not None and overlay.state() != "withdrawn":
                overlay.withdraw()
            return
        if overlay is None:
            overlay = tk.Toplevel(self)
            overlay.withdraw()
            overlay.overrideredirect(True)
            overlay.transient(self)
            overlay.configure(bg="#102A43", bd=0, highlightthickness=0)
            overlay.attributes("-alpha", 0.30)
            overlay.protocol("WM_DELETE_WINDOW", lambda: None)
            # grab_set을 사용하지 않아 상단 모드 버튼을 계속 누를 수 있다.
            for sequence in (
                "<ButtonPress>", "<ButtonRelease>", "<MouseWheel>",
                "<KeyPress>", "<KeyRelease>",
            ):
                overlay.bind(sequence, lambda _event: "break")
            overlay.bind("<ButtonPress>", self._overlay_pointer_press)
            self._central_overlay = overlay
            self._central_overlay_geometry = None
            self._central_overlay_region = None
        width = self.winfo_width()
        height = max(1, self.winfo_height())
        x = self.winfo_rootx()
        y = self.winfo_rooty()
        geometry = (width, height, x, y)
        if geometry != self._central_overlay_geometry:
            # 위치/크기가 바뀐 경우에만 이동한다. 같은 geometry의 재적용을 피한다.
            overlay.geometry(f"{width}x{height}+{x}+{y}")
            self._central_overlay_geometry = geometry
        was_hidden = overlay.state() in ("withdrawn", "iconic")
        if was_hidden:
            # Windows 최상위 래퍼 HWND가 확정된 뒤에 클릭 통과 영역을 적용한다.
            overlay.deiconify()
            overlay.update_idletasks()
        # 윈도우 핸들을 생성한 뒤 버튼 위치가 바뀔 때만 영역을 갱신한다.
        button_rects = self._overlay_button_rects()
        region_key = (width, height, button_rects)
        if region_key != self._central_overlay_region:
            overlay.update_idletasks()
            try:
                self._set_overlay_region(width, height, button_rects)
            except OSError as error:
                print(f"중앙제어 모드 버튼 영역 설정 실패: {error}")
            self._central_overlay_region = region_key
        if was_hidden:
            self._raise_control_overlay()

    # 히터 1/2의 독립 PID 설정은 UTF-8 CSV 형식으로 저장한다.
    @staticmethod
    def _empty_heater_pid_settings() -> dict[str, dict[str, dict[str, str]]]:
        """모든 구간에 기본 PID 값을 채운 히터 PID 설정 사전을 만든다."""
        # 히터별 기본 튜닝값. 구간마다 따로 수정할 수 있다.
        initial = {1: {"P": "109.2", "I": "114", "D": "19"},
                   2: {"P": "102.6", "I": "100", "D": "17"}}
        return {str(heater): {key: dict(initial[heater]) for key in ZONE_KEYS}
                for heater in SYSTEMS}

    def _initialize_heater_pid_storage(self, folder: Path) -> None:
        """히터 PID 설정 파일을 읽는다(없으면 기본값, 예전 JSON이 있으면 1회 가져오기)."""
        self.heater_pid_file_path = folder / TURBULENCE_NAME
        try:
            self.heater_pid_settings = read_pid_dat(self.heater_pid_file_path, SYSTEMS, ZONE_KEYS)
            # 예전 UI 버전용 1회 가져오기. 새로 쓰는 값은 모두 CSV에만 저장한다.
            legacy = folder / "heater_pid_settings.json"
            if not self.heater_pid_file_path.exists() and legacy.exists():
                old = json.loads(legacy.read_text(encoding="utf-8"))["heaters"]
                for heater in SYSTEMS:
                    for key in ZONE_KEYS:
                        for gain in "PID":
                            value = str(old[str(heater)][key].get(gain, "")).strip()
                            if value:
                                pid_dint_words(gain, value)
                            self.heater_pid_settings[str(heater)][key][gain] = value
                write_pid_dat(self.heater_pid_file_path, self.heater_pid_settings,
                              SYSTEMS, ZONE_KEYS)
                print("[히터 PID] 기존 JSON 설정을 DAT로 1회 이관했습니다.")
            # 구 CSV에는 패턴만 들어 있을 수 있으므로 PID 행을 별도 확인한다.
            if not any(row and row[0] == '히터PID'
                       for row in read_turbulence(self.heater_pid_file_path)):
                self.heater_pid_settings = self._empty_heater_pid_settings()
                write_pid_dat(self.heater_pid_file_path, self.heater_pid_settings,
                              SYSTEMS, ZONE_KEYS)
        except (OSError, ValueError, KeyError, TypeError) as error:
            print(f"[히터 PID] 설정 불러오기 실패: {error}")
            self.heater_pid_settings = self._empty_heater_pid_settings()

    def save_heater_pid_settings(self) -> bool:
        """히터 튜닝 화면의 PID 입력값을 검사하고 파일에 저장한다. 잘못된 값이 있으면 False."""
        entries = getattr(self, "heater_pid_entries", {})
        if not entries:
            return True
        data = self._empty_heater_pid_settings()
        try:
            for (heater, zone, gain), entry in entries.items():
                text = entry.var.get().strip()
                if text:
                    pid_dint_words(gain, text)
                data[str(heater)][zone][gain] = text
            write_pid_dat(self.heater_pid_file_path, data, SYSTEMS, ZONE_KEYS)
        except (OSError, ValueError, OverflowError) as error:
            print(f"[히터 PID] DAT 저장 실패: {error}")
            return False
        self.heater_pid_settings = data
        return True

    def start_heater_pid_tuning(self) -> None:
        """히터 튜닝 시작 버튼."""
        self._heater_tune_start()

    def stop_heater_pid_tuning(self) -> None:
        """히터 튜닝 정지 버튼. 이 프로그램이 시작하지 않은 튜닝도 STOP(M1815/M1835)을 보낼 수 있다."""
        if not self._heater_tune_active and not self._heater_tune_wrote_run:
            # UI를 다시 시작한 뒤처럼 이 프로그램이 시작하지 않은 실제 튜닝 운전도
            # 명시적 STOP은 보낼 수 있게 한다.
            if self.plc_controller.is_connected:
                self.plc_controller.submit(
                    "execute_write_sequence", (("M1815", 1), ("M1835", 1)))
            return
        self._heater_tune_stop(reason="사용자 튜닝 중지")

    def show_page(self, name: str) -> None:
        """화면(페이지)을 전환한다. 히터 튜닝 화면을 떠날 때 PID 값이 잘못됐으면 이동하지 않는다."""
        previous_page = self.current_page
        if (previous_page == "heater_tuning" and name != "heater_tuning"
                and not self.save_heater_pid_settings()):
            messagebox.showerror(
                "히터 튜닝 설정",
                "PID 값은 0 이상의 유효한 숫자로 입력해주세요.\n"
                "잘못된 값이 있어 이전 화면으로 이동하지 못했습니다.",
            )
            return
        if previous_page == "pattern" and name != "pattern":
            self.store_current_pattern(save_file=True)
            self.restart_active_circulations()
        if previous_page == "control" and name != "control":
            self.store_current_zone_settings()

        self.current_page = name
        if name == "pattern":
            self.apply_pattern_to_widgets(
                self.current_section,
                self.current_zone,
            )
            section = getattr(
                self,
                "selected_pattern_section",
                f"{self.current_section}-{self.current_zone}구간",
            )
            self.pattern_title.configure(text=f"{section} 난류 패턴설정")
        self.pages[name].tkraise()
        self.sync_control_mode_overlay()

    # 수증기모듈 제어화면 -----------------------------------------------

    def load_vapor_reference_settings(self) -> bool:
        """DAT 마지막 행의 기준값을 복원하고, 구 JSON 값은 최초 한 번 이관한다."""
        try:
            stored = {"laser589": self.vapor_external_settings.get("reference589", "0"),
                      "laser1064": self.vapor_external_settings.get("reference1064", "0")}
            if stored is None:
                legacy_path = self.pattern_file_path.with_name("vapor_reference_settings.json")
                if legacy_path.exists():
                    stored = json.loads(legacy_path.read_text(encoding="utf-8"))["references"]
                else:
                    stored = {name: entry.get_value() for name, entry in self.vapor_powermeter_reference_entries.items()}
            values = {name: float(stored[name]) for name in VAPOR_LASER_DEVICES}
            if not all(math.isfinite(value) and value >= 0 for value in values.values()):
                raise ValueError("기준값은 0 이상의 유한한 숫자여야 합니다.")
        except (OSError, KeyError, TypeError, ValueError) as error:
            messagebox.showwarning("기준값 불러오기", f"저장된 기준값을 불러오지 못했습니다.\n{error}")
            return False
        for name, value in values.items():
            self.vapor_powermeter_reference_entries[name].set_value(
                str(int(value)) if value.is_integer() else str(value)
            )
        if self.pattern_data.get("vapor_references") is None:
            return self.save_vapor_reference_settings()
        self._vapor_saved_reference_values = values
        return True

    def schedule_vapor_reference_save(self, *_args) -> None:
        """직접 입력/붙여넣기는 마지막 입력 후 저장하여 편집 중 임시값을 피한다."""
        if self._closing:
            return
        if self._vapor_reference_save_job is not None:
            self.after_cancel(self._vapor_reference_save_job)
        # 키보드 자동 저장은 백그라운드 파일 작업을 쓸 수 있다. 화면 이탈/START 때의
        # 명시적 저장은 순서를 지키기 위해 동기로 한다.
        self._vapor_reference_save_job = self.after(
            500, lambda: self.save_vapor_reference_settings(background=True))

    def save_vapor_reference_settings(self, *, background: bool = False) -> bool:
        """파워미터 기준값은 난류 CSV가 아닌 수증기 CSV에만 저장한다."""
        if self._vapor_reference_save_job is not None:
            try: self.after_cancel(self._vapor_reference_save_job)
            except tk.TclError: pass
            self._vapor_reference_save_job = None
        try:
            values = {name: float(self.vapor_powermeter_reference_entries[name].get_value())
                      for name in VAPOR_LASER_DEVICES}
            if not all(math.isfinite(v) and v >= 0 for v in values.values()):
                return False
            save_vapor(self.vapor_settings_file_path, {
                "reference589": values["laser589"],
                "reference1064": values["laser1064"]})
        except (OSError, ValueError, TypeError) as error:
            print(f"[수증기 기준값 저장] {error}")
            return False
        self._vapor_saved_reference_values = values
        self.vapor_external_settings.update({"reference589": str(values["laser589"]),
                                             "reference1064": str(values["laser1064"])})
        return True

    def update_transmittance_reference(self, _event=None) -> None:
        """목표 투과율 기준선과 제어 정보 표시를 갱신한다."""
        self.draw_transmittance_reference()
        if hasattr(self, "vapor_control_info_label"):
            self.refresh_vapor_control_info()

    def calculate_vapor_transmittance(
        self,
        measurement: object,
        laser_name: str | None = None,
    ) -> float:
        """파워미터 측정값/기준값 비율을 투과율(%)로 계산한다."""
        laser_name = laser_name or self.selected_vapor_laser
        if laser_name not in VAPOR_LASER_DEVICES:
            return 0.0
        try:
            measurement_value = float(measurement)
            reference_value = float(
                self.vapor_powermeter_reference_entries[laser_name].get_value()
            )
        except (TypeError, ValueError):
            return 0.0

        if not (math.isfinite(measurement_value) and math.isfinite(reference_value)) or reference_value <= 0.0:
            return 0.0
        return round(
            measurement_value / reference_value * 100.0,
            3,
        )

    def select_vapor_laser(self, name: str) -> None:
        """그래프에서만 해당 파장을 표시/숨긴다. PID/기록에는 영향이 없다."""
        if name not in VAPOR_LASER_DEVICES:
            return
        if name in self.vapor_visible_lasers:
            self.vapor_visible_lasers.remove(name)
        else:
            self.vapor_visible_lasers.add(name)
        self.sync_vapor_laser_display()
        self.draw_transmittance_data()

    def sync_vapor_laser_display(self) -> None:
        """그래프에 표시할 레이저 체크 표시와 선택 레이저용 입력/표시칸 연결을 맞춘다."""
        for laser_name, label in self.vapor_laser_check_labels.items():
            label.configure(image=self.check_indicator_image
                            if laser_name in self.vapor_visible_lasers
                            else self.uncheck_indicator_image)
        # ICD의 대표 파장/정적 투과율 표시를 기존 경로와 같은 파장에 연결한다.
        if self.selected_vapor_laser in self.vapor_transmittance_current_boxes:
            self.vapor_transmittance_entry = self.vapor_transmittance_entries[self.selected_vapor_laser]
            self.vapor_transmittance_current_box = self.vapor_transmittance_current_boxes[self.selected_vapor_laser]
            self.vapor_powermeter_current_box = self.vapor_powermeter_current_boxes[self.selected_vapor_laser]
        # OCE 파장 변경도 새 화면의 선택 표시 및 잠금에 반영한다.
        if hasattr(self, "vapor_control_info_label"):
            self.refresh_vapor_control_info()
        # 선택 파장에 따른 실선/점선 스타일도 즉시 갱신한다.
        if hasattr(self, "vapor_chart") and hasattr(self, "vapor_history"):
            self.draw_transmittance_data()
        # 그래프 표시 선택만 기준선에 영향을 준다.
        if (hasattr(self, "vapor_chart") and hasattr(self, "vapor_transmittance_entries")
                and callable(getattr(self, "draw_transmittance_reference", None))):
            self.draw_transmittance_reference()

    # ---------------------------------------------------------------
    # 수증기 통합 시작/정지·퍼지(건조) 제어 (화면 전용)
    # ---------------------------------------------------------------
    def choose_vapor_control_wavelength(self, laser: str) -> None:
        """제어 파장 한 개만 선택하고 비선택 파장 입력을 잠근다."""
        if laser not in VAPOR_LASER_DEVICES:
            return
        if (self._vapor_auto_enabled or self._vapor_sequence_pending
                or self._vapor_dry_active or self.control_mode != "manual"):
            self.vapor_selected_wavelength_var.set(self.selected_vapor_laser)
            return
        self.selected_vapor_laser = laser
        self.sync_vapor_laser_display()
        self.refresh_vapor_control_info()

    def refresh_vapor_control_info(self) -> None:
        """선택 파장의 목표/기준 표시와 입력 잠금을 동기화한다."""
        laser = getattr(self, "selected_vapor_laser", "laser589")
        selector = getattr(self, "vapor_selected_wavelength_var", None)
        if selector is not None and selector.get() != laser:
            selector.set(laser)
        if not hasattr(self, "vapor_powermeter_reference_entries"):
            return
        for channel in VAPOR_LASER_DEVICES:
            state = "normal" if channel == laser else "readonly"
            for entry in (self.vapor_powermeter_reference_entries.get(channel),
                          self.vapor_transmittance_entries.get(channel)):
                if entry is not None:
                    if str(entry.cget("state")) != state:
                        entry.configure(state=state)
                    entry.configure(fg=UIConfig.BLUE if channel == laser else UIConfig.WHITE)
            mask = getattr(self, "vapor_target_masks", {}).get(channel)
            if mask is not None:
                if channel == laser:
                    mask.lower(self.vapor_transmittance_entries[channel])
                else:
                    mask.lift()
        info = getattr(self, "vapor_control_info_label", None)
        if info is None:
            return
        try:
            reference = self.vapor_powermeter_reference_entries[laser].get_value()
            target = self.vapor_transmittance_entries[laser].get_value()
        except (KeyError, AttributeError):
            return
        name = "589" if laser == "laser589" else "1064"
        info.configure(text=f"# 선택파장 : {name} nm\n# 목표투과율 : {target} %")
        label = getattr(self, "vapor_fog_status_label", None)
        if label is not None:
            status = ("Dry Mode (FOG OFF)" if self._vapor_dry_active else
                      "자동제어 중" if self._vapor_auto_enabled else
                      "수동 출력 ON 표시 / 실제 상태 확인" if any(
                          self.vapor_buttons.get(f"humidifier{n}") is not None and
                          self.vapor_buttons[f"humidifier{n}"].state for n in (1, 2, 3))
                      else "FOG OFF")
            label.configure(text=status)

    def _vapor_set_button_after_write(self, name: str, state: bool) -> bool:
        """PLC 명령 완료 후에만 버튼 상태를 성공으로 표시한다."""
        if not self.write_vapor_command(name, state):
            return False
        captions = {"laser589": "589 레이저", "laser1064": "1064 레이저",
                    "powermeter589": "589 파워미터", "powermeter1064": "1064 파워미터"}
        button = self.vapor_buttons[name]
        button.set_state(state)
        button.set_text(f"{captions.get(name, name)} {state_text(state)}")
        return True

    def start_vapor_sequence(self) -> None:
        """선택 광학계 ON 후 측정 준비가 되면 FAN/FOG 제어와 기록을 시작한다."""
        if self._vapor_dry_active or self._vapor_sequence_pending or self._vapor_auto_enabled:
            messagebox.showwarning("투과율 시작", "이미 제어/퍼지 작업이 진행 중입니다.")
            return
        if self.control_mode != "manual" or not self._vapor_control_ready():
            messagebox.showwarning("투과율 시작", "수동 모드 및 PLC 정상 상태에서 시작하세요.")
            return
        laser = self.selected_vapor_laser
        meter = "powermeter589" if laser == "laser589" else "powermeter1064"
        try:
            target = float(self.vapor_transmittance_entries[laser].get_value())
            ref = float(self.vapor_powermeter_reference_entries[laser].get_value())
            fan = float(self.vapor_fan_speed_entry.get_value())
            if not (math.isfinite(target) and 0 <= target <= 100
                    and math.isfinite(ref) and ref > 0
                    and math.isfinite(fan) and 0 < fan <= 100):
                raise ValueError("기준값(>0), 목표(0~100%), FAN(0 초과~100%)를 확인하세요.")
        except (TypeError, ValueError, OverflowError) as error:
            messagebox.showwarning("투과율 시작", str(error))
            return
        self._vapor_sequence_generation += 1
        generation = self._vapor_sequence_generation
        self._vapor_sequence_pending = True
        self.vapor_sequence_start_button.set_state(True)
        try:
            # 레이저보다 파워미터를 먼저 활성화한다.
            for name in (meter, laser):
                if not self.vapor_buttons[name].state:
                    if not self._vapor_set_button_after_write(name, True):
                        raise PLCError(f"{name} ON 명령 실패")
        except PLCError as error:
            self._vapor_sequence_pending = False
            self.vapor_sequence_start_button.set_state(False)
            messagebox.showerror("투과율 시작", str(error))
            return
        # PM101 직렬 측정값이 유효해질 때까지 UI를 막지 않고 기다린다.
        self.after(400, lambda g=generation, l=laser: self._vapor_wait_for_meter(g, l, 0))
        self.refresh_vapor_control_info()

    def _vapor_wait_for_meter(self, generation: int, laser: str, tries: int) -> None:
        """측정 준비 전 FOG가 켜지는 것을 방지한다(최대 10초)."""
        if (generation != self._vapor_sequence_generation or not self._vapor_sequence_pending
                or self.control_mode != "manual"):
            return
        if not self._vapor_control_ready():
            self._vapor_sequence_pending = False
            messagebox.showwarning("투과율 시작", "PLC 통신 상태가 변경되어 시작을 취소했습니다.")
            return
        try:
            self._vapor_auto_live_percent(laser)
        except (ValueError, TypeError, OverflowError) as error:
            if tries < 19:
                self.after(500, lambda g=generation, l=laser, n=tries+1:
                           self._vapor_wait_for_meter(g, l, n))
                return
            self._vapor_sequence_pending = False
            self.vapor_sequence_start_button.set_state(False)
            messagebox.showwarning("투과율 시작 실패", f"측정값 준비 실패: {error}")
            return
        # 수증기 CSV FOG2 보간표를 매 시작 시 적용 (기존 잔류 출력 재사용 금지).
        try:
            target = float(self.vapor_transmittance_entries[laser].get_value())
            initial = self._load_vapor_initial_duty(target)
            ##### 수정 26.12.12 ###
            # 부스트 시작(v4.0): FOG2(초기값)와 부스터 FOG3을 켠다.
            # FOG1은 기구물에 막혀 분사가 안 되므로 쓰지 않는다(OFF).
            # FOG3은 목표 근처에서 비례로 줄이고, 목표+5%p 이하 예상 또는 5분이면 끈다.
            boost = target < 100 and initial > 0
            # v3.9: FOG3 시작 듀티는 목표투과율에 비례.
            #   필요 감소량(100-목표)이 boost_full_gap_percent(30%p) 이상이면 FOG2 초기값 그대로,
            #   그보다 작으면 하한(12%)~초기값 사이에서 비례로 줄인다(예: 목표 90% → 약 1/3).
            cfg = self.vapor_control.config
            boost_initial = initial * cfg.boost_duty_ratio
            floor = min(cfg.boost_duty_floor_percent, boost_initial)
            scale = min(1.0, max(0.0, (100.0 - target) / cfg.boost_full_gap_percent))
            boost_duty = round(floor + (boost_initial - floor) * scale, 1)
            boost = boost and boost_duty >= 0.1
            for no in (1, 2, 3):
                self.vapor_fog_current_boxes[no].set_value(
                    f"{initial:.3f}" if no == 2 and target < 100 else
                    f"{boost_duty:.1f}" if no == 3 and boost else "0.0")
            self._vapor_boost_request = boost
            ##### 수정 26.12.12 끝 ###
        except (OSError, ValueError, TypeError, OverflowError) as error:
            self._vapor_sequence_pending = False
            self.vapor_sequence_start_button.set_state(False)
            messagebox.showwarning("투과율 시작", f"FOG2 CSV 초기값 오류: {error}")
            return
        self.toggle_vapor_autocontrol(True, laser=laser)
        self.after(200, lambda g=generation, n=0: self._vapor_finish_start(g, n))

    def _vapor_finish_start(self, generation: int, attempts: int) -> None:
        """자동제어 성공 확인 후 기록을 시작한다."""
        if generation != self._vapor_sequence_generation or self.control_mode != "manual":
            return
        if self._vapor_auto_enabled:
            self._vapor_sequence_pending = False
            if self._vapor_recording_paused:
                self.start_vapor_recording()
            ##### 수정 26.12.11 ###
            elif getattr(self, "_vapor_analysis_capture", None) is None:
                # 기록이 이미 진행 중이어도 Start마다 새 분석 로그를 시작한다.
                self.start_vapor_analysis_capture()
            ##### 수정 26.12.11 끝 ###
            self.refresh_vapor_control_info()
            return
        if attempts < 50 and self._vapor_sequence_pending:
            self.after(100, lambda g=generation, n=attempts+1:
                       self._vapor_finish_start(g, n))
        else:
            self._vapor_sequence_pending = False
            self.vapor_sequence_start_button.set_state(False)
            self.refresh_vapor_control_info()

    def _load_vapor_initial_duty(self, target: float) -> float:
        """목표 투과율에 맞는 FOG2 초기 듀티를 수증기 설정 CSV 표에서 보간해 돌려준다."""
        _, self.vapor_fog2_table = load_vapor(self.vapor_settings_file_path)
        return fog2_initial_duty(target, self.vapor_fog2_table)

##### 수정 26.12.11 ###
    def _learn_vapor_initial_duty(self, target: float, duty: float) -> None:
        """안정화된 FOG2 듀티를 목표 투과율별 초기값(setparameter_vapor.csv)에 반영한다."""
        path = self.vapor_settings_file_path
        duty = round(float(duty), 1)
        try:
            _, table = load_vapor(path)
            old = fog2_initial_duty(target, table)
        except (OSError, ValueError) as error:
            print(f"[초기값 학습] 기존 테이블 읽기 실패: {error}")
            return
        analysis = getattr(self, "append_vapor_analysis_event", None)
        if abs(duty - old) > 10.0:
            # 기준값/레이저 이상 등으로 인한 잘못된 학습 방지
            print(f"[초기값 학습] 목표 {target:g}%: 변화량이 커서 건너뜀 ({old:g} -> {duty:g})")
            if callable(analysis):
                analysis("초기값학습", control={"목표투과율(%)": target, "FOG2_요청(%)": duty,
                                              "제어사유": f"변화량 과다로 미반영 ({old:g}->{duty:g})"})
            return
        if abs(duty - old) < 0.05:
            return
        new_table = [(t, d) for t, d in table if abs(t - target) > 0.05]
        new_table.append((float(target), duty))

        def write_file():
            save_vapor(path, table=new_table)

        def success(*_args):
            self.vapor_fog2_table = validate_fog2_table(new_table)
            print(f"[초기값 학습] 목표 {target:g}%: FOG2 초기값 {old:g}% -> {duty:g}% 저장")

        def failed(error):
            print(f"[초기값 학습] 저장 실패: {error}")

        if callable(analysis):
            analysis("초기값학습", control={"목표투과율(%)": target, "FOG2_요청(%)": duty,
                                          "제어사유": f"초기값 갱신 {old:g}->{duty:g}"})
        background = getattr(self, "_background_files", None)
        if background is not None:
            background.submit(write_file, success, failed)
        else:
            try:
                write_file()
                success()
            except (OSError, ValueError) as error:
                failed(error)
##### 수정 26.12.11 끝 ###

    def _cancel_vapor_start_and_purge(self) -> None:
        """대기 중인 수증기 시작 시퀀스나 퍼지(건조) 운전을 취소한다."""
        if self._vapor_sequence_pending or self._vapor_dry_active:
            self._vapor_sequence_generation += 1
            self._vapor_sequence_pending = False
            self._vapor_cancel_dry_timer()
            self._set_vapor_auto_status()

    def _vapor_cancel_dry_timer(self) -> None:
        """이전 퍼지 종료 타이머를 무효화한다."""
        job, self._vapor_dry_job = self._vapor_dry_job, None
        if hasattr(self, "vapor_dry_button"):
            self.vapor_dry_button.set_text("Purge")
        if hasattr(self, "vapor_fan_speed_entry"):
            self.vapor_fan_speed_entry.configure(state="normal", fg=UIConfig.BLACK)
        if job is not None:
            try:
                self.after_cancel(job)
            except tk.TclError:
                pass
        self._vapor_dry_active = False
        if hasattr(self, "vapor_dry_button"):
            self.vapor_dry_button.set_state(False)

    def _vapor_stop_fog_fans(self) -> list[str]:
        """FOG/FAN 전체 OFF. 광학계와 기록은 건드리지 않는다."""
        failed = []
        for prefix in ("humidifier", "dehumidifier"):
            for no in (1, 2, 3):
                name = f"{prefix}{no}"
                if self.write_vapor_command(name, False):
                    button = self.vapor_buttons[name]
                    button.set_state(False)
                    button.set_text(f"{'Fog' if prefix == 'humidifier' else 'Fan'} {no} OFF")
                    if prefix == "humidifier":
                        self.vapor_fog_current_boxes[no].set_value("0.0")
                else:
                    failed.append(name)
        return failed

    def stop_vapor_sequence(self) -> None:
        """FOG 자동제어 및 팬만 정지; 레이저/파워미터/기록은 계속 유지한다."""
        self._vapor_sequence_generation += 1
        self._vapor_sequence_pending = False
        self.vapor_sequence_start_button.set_state(False)
        self._vapor_cancel_dry_timer()
        self.stop_vapor_autocontrol()
        if not self._vapor_control_ready():
            ##### 수정 26.12.11 ###
            self.save_vapor_analysis_on_stop("정지")  # Stop 시 분석 로그 저장
            ##### 수정 26.12.11 끝 ###
            messagebox.showwarning("수증기 정지", "PLC 상태 불량: 실제 출력 OFF를 확인하세요.")
            return
        failed = self._vapor_stop_fog_fans()
        self.refresh_vapor_control_info()
        ##### 수정 26.12.11 ###
        # Start~Stop 구간 분석 로그 저장 (FOG/FAN OFF 상태까지 포함한 뒤 저장)
        self.save_vapor_analysis_on_stop("정지")
        ##### 수정 26.12.11 끝 ###
        if failed:
            messagebox.showerror("수증기 정지", f"OFF 명령 실패: {', '.join(failed)}")

    def start_vapor_dry_mode(self) -> None:
        """FOG OFF, 측정 레이저 OFF, 파워미터 ON, 120초 FAN 퍼지."""
        if self.control_mode != "manual" or not self._vapor_control_ready():
            messagebox.showwarning("Dry Mode", "수동 모드 및 PLC 정상 상태에서 시작하세요.")
            return
        if self._vapor_dry_active:
            return
        self._vapor_sequence_generation += 1
        self._vapor_sequence_pending = False
        self.vapor_sequence_start_button.set_state(False)
        self.stop_vapor_autocontrol()
        self._vapor_cancel_dry_timer()
        failed = self._vapor_stop_fog_fans()
        if failed:
            messagebox.showerror("Dry Mode", f"FOG/FAN OFF 실패: {failed}")
            return
        # 측정용 레이저는 모두 OFF, 파워미터 두 채널은 ON 상태를 유지한다.
        for name in ("laser589", "laser1064"):
            if not self._vapor_set_button_after_write(name, False):
                messagebox.showerror("Dry Mode", f"{name} OFF 실패: 퍼지를 시작하지 않습니다.")
                return
        for name in ("powermeter589", "powermeter1064"):
            if not self.vapor_buttons[name].state and not self._vapor_set_button_after_write(name, True):
                messagebox.showerror("Dry Mode", f"{name} ON 실패: 퍼지를 시작하지 않습니다.")
                return
        try:
            percent = float(self.vapor_fan_speed_entry.get_value())
            if not math.isfinite(percent) or not 0 < percent <= 100:
                raise ValueError
            self.plc_controller.set_device("D3138", round(percent * VAPOR_PERCENT_PLC_SCALE))
        except (ValueError, TypeError, OverflowError, PLCError):
            messagebox.showerror("Dry Mode", "FAN 속도 설정값을 확인하세요.")
            return
        started = []
        for no in (1, 2, 3):
            name = f"dehumidifier{no}"
            if not self.write_vapor_command(name, True):
                # 일부 FAN만 켜진 채 타이머를 시작하지 않는다.
                self._vapor_stop_fog_fans()
                messagebox.showerror("Dry Mode", "FAN 시작 실패: 전체 OFF 요청을 보냈습니다.")
                return
            button = self.vapor_buttons[name]
            button.set_state(True)
            button.set_text(f"Fan {no} ON")
            started.append(name)
        self._vapor_dry_active = True
        # 퍼지 중 FAN 출력 변경은 금지. 종료 또는 Stop에서 잠금 해제.
        self.vapor_fan_speed_entry.configure(state="readonly", fg=UIConfig.WHITE)
        self._vapor_dry_job = self.after(120000, self.finish_vapor_dry_mode)
        self.vapor_dry_button.set_state(True)
        self.vapor_dry_button.set_text("Purge 진행")
        self.refresh_vapor_control_info()

    def finish_vapor_dry_mode(self) -> None:
        """120초 종료 시 FAN만 정지하며 파워미터는 그대로 켜 둔다."""
        if not self._vapor_dry_active or self.control_mode != "manual":
            return
        self._vapor_cancel_dry_timer()
        failed = self._vapor_stop_fog_fans()
        self.vapor_dry_button.set_text("Purge")
        self.refresh_vapor_control_info()
        if failed:
            messagebox.showerror("Dry Mode 종료", f"FAN/FOG OFF 실패: {failed}")

    def click_vapor_device(
        self,
        name: str,
        label: str,
        state: bool,
        button: GradientButton,
        *, state_separator: str = " ",
    ) -> None:
        """수증기 장치(FOG/FAN/레이저/파워미터/열선) ON/OFF 버튼 처리. 퍼지·100% 모드·외부 발사 중에는 제한한다."""
        # 2분 퍼지 운전 중 FAN/FOG 수동 조작은 금지한다.
        if (getattr(self, "_vapor_dry_active", False)
                and name.startswith(("humidifier", "dehumidifier"))):
            button.set_state(not state)
            return
        if (getattr(self, "_oce_vapor_static_hold", False)
                and name.startswith(("humidifier", "dehumidifier"))):
            button.set_state(not state)
            return
        # 투과율 100% FAN 전용 모드에서는 운전자가 개별 ON 버튼으로
        # FOG를 다시 켜면 안 된다.
        if (name.startswith("humidifier") and state
                and getattr(self, "_vapor_auto_enabled", False)):
            try:
                clear_target = self._vapor_auto_target_percent() == 100.0
            except (ValueError, TypeError, OverflowError):
                clear_target = False
            if clear_target or getattr(self, "_vapor_auto_clear_for_100", False):
                button.set_state(False)
                button.set_text(f"{label}{state_separator}{state_text(False)}")
                print("[투과율 100%] FOG 수동 ON 차단: FAN-only 운전 중")
                return
        # UI 광학 전원은 선택된 피드백 채널과 별개다.
        # 어느 PID가 돌든 두 측정 레이저/미터가 모두 켜져 있을 수 있다.
        # 외부 발사는 측정 레이저 ON만 막고, PM101은 BIT/CBIT와
        # 운전자 수동 전원 명령을 위해 사용 가능하게 둔다.
        if (getattr(self, "_oce_vapor_static_hold", False)
                and name in ("laser589", "laser1064")
                and state):
            button.set_state(False)
            button.set_text(f"{label}{state_separator}{state_text(False)}")
            messagebox.showwarning("측정 광학계", "외부 레이저 발진 중에는 측정용 레이저를 켤 수 없습니다.")
            return
        if self._vapor_auto_enabled and name.startswith("humidifier"):
            # UI 버튼 상태는 콜백 전에 바뀐다. PLC 명령을 보내기 전에
            # 이전 FOG 구성으로 예약된 PID 쓰기를 먼저 무효화한다.
            self._vapor_auto_generation += 1
        if name in VAPOR_COMMAND_DEVICES:
            if not self.write_vapor_command(name, state):
                previous_state = not state
                button.set_state(previous_state)
                button.set_text(
                    f"{label}{state_separator}{state_text(previous_state)}"
                )
                self.sync_vapor_runtime_state()
                return

        button.set_text(f"{label}{state_separator}{state_text(state)}")
        if self._vapor_auto_enabled and name.startswith("humidifier"):
            # 개별 FOG ON/OFF로 PID를 종료하지 않는다.
            self.vapor_control.reset()
            self._vapor_auto_active_outputs = None
            self._vapor_auto_samples = []
            self._vapor_auto_last_step_at = None
            self._vapor_auto_last_feedback_check_at = None
            self._vapor_auto_due_at = time.monotonic() + self.vapor_control.config.interval_sec
            if not any(self.vapor_buttons[f"humidifier{no}"].state for no in (1, 2, 3)):
                self.stop_vapor_autocontrol("FOG 1~3이 모두 OFF여서 자동제어를 종료했습니다.")
        if (self._vapor_auto_enabled and not state
                and name in (self._vapor_auto_laser,
                             "powermeter589" if self._vapor_auto_laser == "laser589"
                             else "powermeter1064")):
            self.stop_vapor_autocontrol("자동제어 중 제어 레이저 또는 파워미터가 OFF 되었습니다.")
        self.sync_vapor_runtime_state()
        print(f"{name} {state_text(state)}")

    def write_vapor_command(self, name: str, state: bool) -> bool:
        """수증기 장비 버튼에 대응하는 모든 원격 M 주소에 1을 쓴다."""
        if (getattr(self, "_oce_vapor_static_hold", False)
                and name.startswith(("humidifier", "dehumidifier"))):
            return False
        try:
            command_devices = VAPOR_COMMAND_DEVICES[name][state]
        except KeyError:
            print(
                "vapor command address error: "
                f"name={name}, state={state}"
            )
            return False

        devices = (
            (command_devices,)
            if isinstance(command_devices, str)
            else command_devices
        )
        try:
            # FOG/FAN의 이전 OFF 명령이 남으면 ON 요청과 충돌할 수 있다.
            # 같은 방식으로 파워미터도 반대 방향 명령을 먼저 해제한다.
            if (name.startswith(("humidifier", "dehumidifier"))
                    or name in ("powermeter589", "powermeter1064")):
                opposite_device = VAPOR_COMMAND_DEVICES[name][not state]
                self.plc_controller.set_device(opposite_device, 0)
            for device in devices:
                self.plc_controller.set_device(device, 1)
        except PLCError as error:
            messagebox.showerror("PLC 쓰기 오류", str(error))
            return False

        # PLC M주소는 물리 전원 명령, PM101 SCPI는 측정값과 진단 읽기.
        # COM이 지정되지 않은 채널은 기존 PLC D3060/3062 읽기를 유지한다.
        if name in ("powermeter589", "powermeter1064"):
            meter = "laser589" if name.endswith("589") else "laser1064"
            serial_manager = getattr(self, "pm101_manager", None)
            if serial_manager is not None and serial_manager.is_configured(meter):
                serial_manager.set_enabled(meter, state)
        print(
            "수증기 모듈 명령: "
            f"{name} {state_text(state)} -> {', '.join(devices)}"
        )
        return True

    # 수증기 투과율 자동제어: 시작 시 FOG/FAN ON, PID는 FOG 양만 제어 ---------
    def _vapor_control_ready(self) -> bool:
        """PLC 설정을 바꿔도 되는 상태인지 확인한다. 상태가 오래됐거나 실패·진단 중이면 False."""
        now = time.monotonic()
        plc = getattr(self, "plc_controller", None)
        if not (ENABLE_PLC and self.running and not getattr(self, "_closing", False)
                and self._plc_runtime_connected and self._vapor_settings_loaded
                and not self._plc_connection_failed and plc is not None
                and plc.is_connected and self._last_plc_status_at is not None
                and now - self._last_plc_status_at <= PLC_STATUS_STALE_SECONDS
                and not self._oce_emergency_stop_active):
            return False
        for name in ("_emergency_command_inhibit", "_ibit_command_inhibit",
                     "_pbit_test_running", "_ibit_test_running", "_external_stop_pending",
                     "_powerdown_command_inhibit"):
            event = getattr(plc, name, None)
            if event is not None and event.is_set():
                return False
        if getattr(self, "_status_worker_stop", None) is not None and self._status_worker_stop.is_set():
            return False
        return True

    def _vapor_auto_set_readonly(self, readonly: bool) -> None:
        """자동제어 중에는 FOG/FAN 입력칸을 읽기 전용으로 만든다."""
        # FOG 듀티는 자동으로 바뀌고, FAN은 운전자가 입력한 속도를 유지한다.
        # 숫자 키패드 쓰기는 apply_keypad_value에서 따로 막는다.
        state = "readonly" if readonly else "normal"
        for entry in (*self.vapor_fog_current_boxes.values(), self.vapor_fan_speed_entry):
            entry.configure(state=state, fg=UIConfig.WHITE if readonly else UIConfig.BLACK)

    def _set_vapor_auto_status(self, text: str = "") -> None:
        """수증기 Start 버튼 표시와 제어 정보를 자동제어 상태에 맞춘다."""
        # 자동제어 종료 시 Start 표시와 FOG 상태를 동기화한다.
        if hasattr(self, "vapor_sequence_start_button"):
            self.vapor_sequence_start_button.set_state(
                self._vapor_auto_enabled or self._vapor_sequence_pending)
        self.refresh_vapor_control_info()

    def _vapor_auto_live_percent(self, laser: str) -> float:
        """OCE가 고정한 UI 값이 아니라 PM101에서 직접 받은 최신 mW 샘플로 투과율(%)을 계산한다.

        D3060/D3062 대체값은 보정되지 않은 원시값이므로, COM 포트가 없는 채널의
        원시값을 mW로 취급해 자동 피드백에 쓰면 안 된다.
        """
        manager = getattr(self, "pm101_manager", None)
        if manager is None or not manager.is_configured(laser):
            raise ValueError("선택한 파장의 PM101 COM 포트를 먼저 설정하세요.")
        sample = manager.snapshot(laser)  # PM101Manager: 최대 2초 지난 값까지 유효
        if not sample.get("enabled") or sample.get("mw") is None:
            raise ValueError("PM101 측정값이 2초 이내 갱신되지 않았습니다.")
        reference = float(self.vapor_powermeter_reference_entries[laser].get_value())
        measurement = float(sample["mw"])
        if not math.isfinite(reference) or reference <= 0:
            raise ValueError("파워미터 기준값을 0보다 크게 설정하세요.")
        if not math.isfinite(measurement) or measurement <= 0:
            raise ValueError("파워미터 실제 측정값을 확인하세요.")
        percent = self.calculate_vapor_transmittance(measurement, laser)
        if not 0 < percent <= 200:
            raise ValueError("실측 투과율 값이 유효하지 않습니다.")
        return percent

    def _vapor_on_lasers(self) -> tuple[str, ...]:
        """그래프 체크와 무관하게 실제 ON 명령 상태인 레이저를 돌려준다."""
        buttons = getattr(self, "vapor_buttons", {})
        return tuple(name for name in VAPOR_LASER_DEVICES
                     if name in buttons and buttons[name].state)

    def _enable_feedback_fans(self, *, oce_initial: bool = False,
                              fog_off: bool = False) -> bool:
        """선택된 FOG와 FAN 3대를 켠다. 목표 100%면 FAN만 켠다.

        UI 시작은 100% 투명 모드를 빼고 운전자 입력값을 그대로 쓴다.
        STATIC → DYNAMIC 복귀는 실제 출력 선택을 유지한다.
        """
        outputs = getattr(self, "vapor_buttons", {})
        self._vapor_auto_start_error = None
        try:
            fog_duties = {}
            fog_plc = {}
            sicd_duties = None
            if oce_initial:
                initial = 0.0 if fog_off else self._load_vapor_initial_duty(self._oce_pid_target_percent)
                sicd_duties = {1: 0.0, 2: initial, 3: 0.0}
            for no in (1, 2, 3):
                value = (0.0 if fog_off else
                         sicd_duties[no] if oce_initial else
                         float(self.vapor_fog_current_boxes[no].get_value()))
                if not math.isfinite(value) or not 0.0 <= value <= 100.0:
                    raise ValueError(f"FOG {no} 설정값은 0~100%여야 합니다.")
                scaled = round(value * VAPOR_PERCENT_PLC_SCALE)
                if value > 0 and scaled == 0:
                    raise ValueError(f"FOG {no} 설정값은 최소 0.1% 이상이어야 합니다.")
                fog_duties[no] = value
                fog_plc[no] = scaled
            if not fog_off and not any(fog_plc.values()):
                raise ValueError("FOG 1~3 설정값이 모두 0%입니다. 제어할 FOG에 값을 입력하세요.")
            fan_percent = (60.0 if oce_initial
                           else float(self.vapor_fan_speed_entry.get_value()))
            if not math.isfinite(fan_percent) or not 0.0 < fan_percent <= 100.0:
                raise ValueError("FOG 공급을 위한 FAN 세기는 0%보다 크고 100% 이하여야 합니다.")
        except (OSError, ValueError, TypeError, OverflowError) as error:
            self._vapor_auto_start_error = str(error)
            print(f"[투과율 제어] 입력값 오류: {error}")
            return False

        newly_enabled_fans = []
        try:
            # 저장된 듀티 설정값을 다시 쓰는 동안 FOG는 OFF로 둔다.
            # 예전 PLC 듀티로 잠깐 분무하거나 듀티 0인 FOG를 켜는 일이 없게 한다.
            for no in (1, 2, 3):
                name = f"humidifier{no}"
                if not self.write_vapor_command(name, False):
                    raise PLCError(f"FOG {no} OFF 명령 실패")
                outputs[name].set_state(False)
                outputs[name].set_text(f"Fog {no} OFF")

            for no in (1, 2, 3):
                self.plc_controller.write_int32(
                    f"D{3200 + (no - 1) * 2}", fog_plc[no])

            # D3138 속도 설정값 하나가 수증기 공급 FAN 3대를 모두 제어한다.
            self.plc_controller.set_device(
                "D3138", round(fan_percent * VAPOR_PERCENT_PLC_SCALE))
            for no in (1, 2, 3):
                name = f"dehumidifier{no}"
                was_on = bool(outputs[name].state)
                if not self.write_vapor_command(name, True):
                    raise PLCError(f"FAN {no} ON 명령 실패")
                outputs[name].set_state(True)
                outputs[name].set_text(f"Fan {no} ON")
                if not was_on:
                    newly_enabled_fans.append(name)

            for no in (1, 2, 3):
                if fog_plc[no] <= 0:
                    continue
                name = f"humidifier{no}"
                if not self.write_vapor_command(name, True):
                    raise PLCError(f"FOG {no} ON 명령 실패")
                outputs[name].set_state(True)
                outputs[name].set_text(f"Fog {no} ON")
            # SICD 시작은 실제 PLC 출력을 바꾸므로, 성공한 프리셋을
            # UI에도 반영한다. 수동 시작은 운전자가 입력한 값을
            # 덮어쓰지 않는다.
            if oce_initial or fog_off:
                for no in (1, 2, 3):
                    self.vapor_fog_current_boxes[no].set_value(f"{fog_duties[no]:.1f}")
                self.vapor_fan_speed_entry.set_value(f"{fan_percent:.1f}")
            for entry in (*self.vapor_fog_current_boxes.values(), self.vapor_fan_speed_entry):
                self._vapor_dirty_entries.discard(entry)
        except (PLCError, ValueError, TypeError, OverflowError) as error:
            for no in (1, 2, 3):
                name = f"humidifier{no}"
                if self.write_vapor_command(name, False):
                    outputs[name].set_state(False)
                    outputs[name].set_text(f"Fog {no} OFF")
            for name in reversed(newly_enabled_fans):
                if self.write_vapor_command(name, False):
                    outputs[name].set_state(False)
                    outputs[name].set_text(f"Fan {name[-1]} OFF")
            self._vapor_auto_start_error = f"FOG/FAN 초기 설정 실패: {error}"
            print(f"[투과율 제어] 초기 출력 설정 실패: {error}")
            return False
        selected = [no for no in (1, 2, 3) if fog_plc[no] > 0]
        print(f"[투과율 제어] 입력 FOG={fog_duties}%, 활성 FOG={selected}, "
              f"FAN1/2/3={fan_percent:g}% ON")
        return True

    def _vapor_auto_target_percent(self) -> float:
        """자동제어 목표 투과율: OCE DYNAMIC/READY 중이면 SICD 목표, 아니면 UI 입력값. 0~100%."""
        target = (float(self._oce_pid_target_percent)
                  if getattr(self, "_oce_aerosol_supply_state", 0) in (0x01, 0x02)
                  and getattr(self, "_oce_pid_target_percent", None) is not None
                  else float(self.vapor_transmittance_entries[self._vapor_auto_laser].get_value()))
        if not math.isfinite(target) or not 0.0 <= target <= 100.0:
            raise ValueError("설정 투과율은 0~100%여야 합니다.")
        return target

    def _reset_vapor_feedback_window(self) -> None:
        """이전 목표의 10초 샘플이나 단계 이력을 재사용하지 않도록 피드백 구간을 초기화한다."""
        self.vapor_control.reset()
        self._vapor_auto_samples = []
        self._vapor_auto_last_step_at = None
        self._vapor_auto_last_feedback_check_at = None
        self._vapor_auto_active_outputs = None
        self._vapor_auto_due_at = time.monotonic() + self.vapor_control.config.interval_sec
        self._oce_vapor_ready_windows = 0
        self._oce_vapor_feedback_ready = False
        self._oce_vapor_feedback_target = None

    def _enter_vapor_100_mode(self) -> bool:
        """100% 모드 진입: FOG1~3을 실제로 OFF하고 듀티 0. FAN ON과 속도는 유지한다."""
        failed = []
        for no in (1, 2, 3):
            name = f"humidifier{no}"
            # 버튼이 이미 OFF로 보여도 명시적으로 OFF를 보낸다.
            if self.write_vapor_command(name, False):
                button = self.vapor_buttons[name]
                button.set_state(False)
                button.set_text(f"Fog {no} OFF")
            else:
                failed.append(name)
        if failed:
            self.stop_vapor_autocontrol(f"목표 100% FOG OFF 명령 실패: {failed}")
            return False
        try:
            for no in (1, 2, 3):
                self.plc_controller.write_int32(f"D{3200 + (no - 1) * 2}", 0)
        except PLCError as error:
            self.stop_vapor_autocontrol(f"목표 100% FOG 설정값 0% 쓰기 실패: {error}")
            return False
        for no in (1, 2, 3):
            entry = self.vapor_fog_current_boxes[no]
            entry.set_value("0.0")
            self._vapor_dirty_entries.discard(entry)
        self._vapor_auto_clear_for_100 = True
        self._vapor_auto_clear_pending = False
        self._vapor_auto_armed.set()
        self._reset_vapor_feedback_window()
        self.sync_vapor_runtime_state()
        print("[투과율 100%] FOG1~3 OFF / 설정 0%, FAN1~3 기존 운전 유지")
        return True

    def _exit_vapor_100_mode(self) -> bool:
        """100% 모드 해제: FOG2=10%, FOG1/3 OFF로 일반 제어 재개. FAN은 그대로."""
        self._vapor_auto_armed.clear()
        self._vapor_auto_generation += 1
        failed = []
        for no in (1, 2, 3):
            name = f"humidifier{no}"
            if self.write_vapor_command(name, False):
                button = self.vapor_buttons[name]
                button.set_state(False)
                button.set_text(f"Fog {no} OFF")
            else:
                failed.append(name)
        if failed:
            self.stop_vapor_autocontrol(f"100% 모드 복귀 중 FOG OFF 명령 실패: {failed}")
            return False
        try:
            for no in (1, 2, 3):
                self.plc_controller.write_int32(
                    f"D{3200 + (no - 1) * 2}", 100 if no == 2 else 0)
        except PLCError as error:
            self.stop_vapor_autocontrol(f"FOG2 초기값 10% 쓰기 실패: {error}")
            return False
        if not self.write_vapor_command("humidifier2", True):
            self.stop_vapor_autocontrol("FOG2 재가동 명령 실패")
            return False
        button = self.vapor_buttons["humidifier2"]
        button.set_state(True)
        button.set_text("Fog 2 ON")
        for no in (1, 2, 3):
            entry = self.vapor_fog_current_boxes[no]
            entry.set_value("10.0" if no == 2 else "0.0")
            self._vapor_dirty_entries.discard(entry)
        self._vapor_auto_clear_for_100 = False
        self._vapor_auto_clear_pending = False
        self._vapor_auto_armed.set()
        self._reset_vapor_feedback_window()
        self.sync_vapor_runtime_state()
        print("[투과율 100% 해제] FOG2 10% ON, FOG1/3 OFF, FAN 기존 운전 유지")
        return True

    def _stop_vapor_pid_and_outputs(self) -> bool:
        """명시적 AUTO OFF / OCE STOP: PID를 멈춘 뒤 FOG/FAN 1~3을 끈다.

        STATIC은 마지막 ON 상태와 출력 설정을 유지해야 하므로 대신 stop_vapor_autocontrol()을 직접 쓴다.
        """
        self.stop_vapor_autocontrol()
        # 안전: 레이저 운전 출력 유지 상태는 절대 덮어쓰지 않는다.
        if getattr(self, '_oce_vapor_static_hold', False):
            return False
        failed = []
        for prefix, title in (("humidifier", "Fog"), ("dehumidifier", "Fan")):
            for no in (1, 2, 3):
                name = f"{prefix}{no}"
                # UI 버튼이 이미 OFF여도 PLC에 명시적으로 OFF를 보낸다.
                # 이전 명령이 유실되거나 중단됐을 수 있다.
                if self.write_vapor_command(name, False):
                    button = self.vapor_buttons[name]
                    button.set_state(False)
                    button.set_text(f"{title} {no} OFF")
                else:
                    failed.append(name)
        self.sync_vapor_runtime_state()
        if failed:
            print(f"[수증기 동작중지] FOG/FAN OFF 일부 실패: {failed}")
        else:
            print("[수증기 동작중지] PID OFF, FOG 1~3 / FAN 1~3 OFF")
        return not failed

    def toggle_vapor_autocontrol(
            self, enabled: bool, *, laser: str | None = None,
            from_oce: bool = False, preserve_outputs: bool = False) -> None:
        """투과율 자동제어 시작/정지. 선택한 589/1064 채널만 시작하며 광학 장치 전원을 자동으로 켜지 않는다."""
        if not enabled:
            # 제어 중이 아닌 파장의 OFF 콜백은 무시한다.
            if laser is not None and self._vapor_auto_enabled and laser != self._vapor_auto_laser:
                self._sync_vapor_control_buttons()
                return
            self._stop_vapor_pid_and_outputs()
            return
        if self._vapor_auto_enabled:
            self._sync_vapor_control_buttons()
            return
        ##### 수정 26.12.12 ###
        # 부스트 요청은 화면 Start 한 번에만 쓰고 바로 지운다.
        boost_request = bool(getattr(self, "_vapor_boost_request", False))
        self._vapor_boost_request = False
        ##### 수정 26.12.12 끝 ###
        if getattr(self, "_oce_vapor_static_hold", False):
            self._sync_vapor_control_buttons()
            return

        def reject(message: str) -> None:
            self._sync_vapor_control_buttons()
            if from_oce:
                print(f"[OCE 동적 PID] 시작 대기: {message}")
            else:
                messagebox.showwarning("투과율 제어 시작 불가", message)

        if laser is None:
            # 파장 인자가 없는 예전 호출부: 두 측정 레이저가 모두 켜져 있어도
            # 선택된 제어 채널을 쓴다.
            laser = getattr(self, "selected_vapor_laser", None)
        if laser not in VAPOR_LASER_DEVICES:
            reject("제어할 파장(589 또는 1064)을 확인하세요.")
            return
        if not self._vapor_control_ready():
            reject("PLC 통신/상태가 정상이고 자체점검이 끝난 후 시작하세요.")
            return
        channel = "589" if laser == "laser589" else "1064"
        meter = "powermeter589" if laser == "laser589" else "powermeter1064"
        # FOG/FAN을 건드리기 전에 검사한다. 이 버튼들은 UI가 보낸 ON 명령의
        # 성공 여부를 나타낼 뿐, PLC M 입력의 실제 피드백이 아니다.
        if not self.vapor_buttons[laser].state:
            reject(f"{channel} 레이저가 OFF 상태입니다. 레이저를 먼저 켜세요.")
            return
        if not self.vapor_buttons[meter].state:
            reject(f"{channel} 파워미터가 OFF 상태입니다. 파워미터를 먼저 켜세요.")
            return
        try:
            self._vapor_auto_live_percent(laser)
            target = float(self.vapor_transmittance_entries[laser].get_value())
            if not math.isfinite(target) or not 0 <= target <= 100:
                raise ValueError("설정 투과율은 0~100%여야 합니다.")
        except (TypeError, ValueError, OverflowError) as error:
            reject(str(error))
            return

        # 목표 100%면 FOG를 잠깐도 켜지 않고 FAN만 돌린다.
        # STATIC 복귀는 기존 출력 상태(모든 FOG OFF 포함)를 유지한다.
        fog_off = target == 100.0
        any_fog_on = any(self.vapor_buttons[f"humidifier{no}"].state
                         for no in (1, 2, 3))
        if preserve_outputs:
            expected = all(self.vapor_buttons[f"dehumidifier{no}"].state
                           for no in (1, 2, 3))
            if not expected:
                reject("재개할 FAN ON 상태가 없습니다. 장비 상태를 확인하세요.")
                return
        elif not self._enable_feedback_fans(
                oce_initial=bool(from_oce), fog_off=fog_off):
            reject(getattr(self, "_vapor_auto_start_error", None)
                   or "FOG/FAN 초기 설정 또는 ON/OFF 명령에 실패했습니다. PLC 상태를 확인하세요.")
            return
        self.selected_vapor_laser = laser
        self.sync_vapor_laser_display()
        self.vapor_control.reset()
        self._vapor_auto_enabled = True
        self._vapor_auto_session += 1
        self._vapor_auto_from_oce = bool(from_oce)
        self._vapor_auto_armed.set()
        self._vapor_auto_laser = laser
        self._vapor_auto_generation += 1
        # 100% 시작은 FAN 전용이다. FOG가 이미 꺼진 STATIC 복귀도
        # (목표가 바뀌었더라도) 투명 모드 상태로 취급해야 한다.
        self._vapor_auto_clear_for_100 = (not any_fog_on if preserve_outputs else fog_off)
        self._vapor_auto_clear_pending = False
        self._vapor_auto_last_step_at = None
        self._vapor_auto_last_feedback_check_at = None
        self._vapor_auto_samples = []
        self._oce_vapor_ready_windows = 0
        self._oce_vapor_feedback_ready = False
        self._oce_vapor_feedback_target = None
        # 첫 조절 전에 완전한 10초 피드백 구간을 새로 시작한다.
        self._vapor_auto_due_at = time.monotonic() + self.vapor_control.config.interval_sec
        self._vapor_auto_active_outputs = None
        ##### 수정 26.12.12 ###
        # 화면 Start이고 FOG2·3만 켜졌을 때만 부스트로 시작한다(v4.0: FOG3 단독 부스트, FOG1은 막혀서 사용 안 함).
        # OCE 시작, STATIC 복귀, 목표 100%, 운전자가 직접 켠 FOG는 기존 방식 그대로.
        fog_on = tuple(no for no in (1, 2, 3) if self.vapor_buttons[f"humidifier{no}"].state)
        boost = (boost_request and not from_oce and not preserve_outputs and not fog_off
                 and fog_on == (2, 3))
        self._vapor_boost_phase = "boost" if boost else None
        self._vapor_boost_started_at = time.monotonic() if boost else None
        self._vapor_boost_ended_at = None
        self._vapor_boost_last_mean = None
        self._vapor_boost_means = []
        try:
            # 부스트 시작 듀티 = Start에서 목표에 비례해 정한 FOG3 값(_vapor_wait_for_meter).
            self._vapor_boost_duty0 = (float(self.vapor_fog_current_boxes[3].get_value())
                                       if boost else 0.0)
        except (TypeError, ValueError):
            self._vapor_boost_phase = None
            self._vapor_boost_duty0 = 0.0
        ##### 수정 26.12.12 끝 ###
        self._vapor_auto_set_readonly(True)
        self._sync_vapor_control_buttons()
        self._set_vapor_auto_status("제어 중")
        self._poll_vapor_autocontrol()
        print(f"[투과율 자동제어] 시작: {laser}")

    def stop_vapor_autocontrol(self, reason: str = "") -> None:
        """자동 쓰기만 멈춘다. 수동 모드를 위해 마지막 출력은 그대로 둔다."""
        was_enabled = self._vapor_auto_enabled
        was_from_oce = getattr(self, "_vapor_auto_from_oce", False)
        self._vapor_auto_enabled = False
        self._vapor_auto_session += 1
        self._vapor_auto_from_oce = False
        self._vapor_auto_armed.clear()
        self._vapor_auto_generation += 1  # 큐에 들어가 있는 PLC 쓰기 무효화
        job = self._vapor_auto_job
        self._vapor_auto_job = None
        if job is not None:
            try:
                self.after_cancel(job)
            except tk.TclError:
                pass
        self._vapor_auto_pending = []
        self._vapor_auto_pending_values = None
        self._vapor_auto_pending_generation = None
        self._vapor_auto_samples = []
        self._oce_vapor_ready_windows = 0
        self._oce_vapor_feedback_ready = False
        self._oce_vapor_feedback_target = None
        self._vapor_auto_laser = None
        self._vapor_auto_active_outputs = None
        self._vapor_auto_clear_for_100 = False
        self._vapor_auto_clear_pending = False
        ##### 수정 26.12.12 ###
        self._vapor_boost_request = False
        self._vapor_boost_phase = None
        self._vapor_boost_started_at = None
        self._vapor_boost_ended_at = None
        ##### 수정 26.12.12 끝 ###
        if self.vapor_control is not None:
            self.vapor_control.reset()
        if hasattr(self, "vapor_fog_current_boxes"):
            self._vapor_auto_set_readonly(False)
        self._sync_vapor_control_buttons()
        self._set_vapor_auto_status("투과율 제어")
        if reason and was_enabled:
            analysis = getattr(self, "append_vapor_analysis_event", None)
            if callable(analysis):
                analysis("자동제어중지", control={"제어사유": reason})
            print(f"[투과율 자동제어] 중지: {reason}")
            if not was_from_oce:
                messagebox.showwarning("투과율 자동제어 중지", reason)
        elif was_enabled:
            print("[투과율 자동제어] 수동제어 복귀")

    def _poll_vapor_autocontrol(self, session: int | None = None) -> None:
        """수증기 자동제어 주기 처리(250ms마다 재예약).

        PM101 투과율을 1초 간격으로 모아 10초 평균을 만들고, vapor_control로 다음 FOG 듀티를 계산해
        PLC에 쓴다. OCE READY 판정, 100% 모드 전환, 초기값 학습(26.12.11)도 여기서 처리한다.
        """
        if session is not None and session != self._vapor_auto_session:
            return
        self._vapor_auto_job = None
        if not self._vapor_auto_enabled:
            return
        if not self._vapor_control_ready():
            self.stop_vapor_autocontrol("PLC 상태 갱신 지연/통신 오류 또는 점검·정지 상태입니다.")
            return
        # 관련 없는 측정 레이저는 언제든 켜지거나 꺼질 수 있다.
        # PID에는 선택 채널의 레이저와 미터만 필요하다.
        if not self.vapor_buttons[self._vapor_auto_laser].state:
            self.stop_vapor_autocontrol("자동제어 중 선택한 레이저가 OFF 되었습니다.")
            return
        meter = "powermeter589" if self._vapor_auto_laser == "laser589" else "powermeter1064"
        if not self.vapor_buttons[meter].state:
            self.stop_vapor_autocontrol("자동제어 중 선택한 파워미터가 OFF 되었습니다.")
            return
        try:
            target_now = self._vapor_auto_target_percent()
        except (ValueError, TypeError, OverflowError) as error:
            self.stop_vapor_autocontrol(str(error))
            return
        if target_now == 100.0 and not self._vapor_auto_clear_for_100:
            # OFF 명령 전에 큐의 단계 쓰기를 무효화한다. 진행 중인 PLC 쓰기가
            # FOG 듀티를 다시 켜지 않도록 끝날 때까지 기다린다.
            if not self._vapor_auto_clear_pending:
                self._vapor_auto_armed.clear()
                self._vapor_auto_generation += 1
                self._vapor_auto_clear_pending = True
            if any(not future.done() for future in self._vapor_auto_pending):
                self._vapor_auto_job = self.after(250, lambda session=self._vapor_auto_session: self._poll_vapor_autocontrol(session))
                return
            self._vapor_auto_pending = []
            self._vapor_auto_pending_values = None
            self._vapor_auto_pending_generation = None
            if not self._enter_vapor_100_mode():
                return
        elif target_now != 100.0 and self._vapor_auto_clear_pending:
            # OFF 전환이 적용되기 전에 100이 아닌 새 목표가 들어왔다.
            self._vapor_auto_clear_pending = False
            self._vapor_auto_armed.set()
            self._reset_vapor_feedback_window()
        if target_now != 100.0 and self._vapor_auto_clear_for_100:
            if not self._exit_vapor_100_mode():
                return
        fog_ids = tuple(no for no in (1, 2, 3)
                        if self.vapor_buttons[f"humidifier{no}"].state)
        ##### 수정 26.12.12 ###
        # 부스트 중 운전자가 FOG를 직접 끄거나 100% 모드로 바뀌면 부스트를 끝내고 일반 제어로 간다.
        if (getattr(self, "_vapor_boost_phase", None) == "boost"
                and (self._vapor_auto_clear_for_100 or fog_ids != (2, 3))):
            self._vapor_boost_phase = None
            print("[투과율 부스트] FOG 출력 변경으로 부스트 해제, 일반 제어로 전환")
        elif (getattr(self, "_vapor_boost_phase", None) == "settle"
                and (self._vapor_auto_clear_for_100 or fog_ids != (2,))):
            self._vapor_boost_phase = None
        ##### 수정 26.12.12 끝 ###
        if not fog_ids and not self._vapor_auto_clear_for_100:
            self.stop_vapor_autocontrol("ON 상태인 FOG가 없습니다.")
            return
        outputs = fog_ids
        if outputs != self._vapor_auto_active_outputs:
            self.vapor_control.reset()
            self._vapor_auto_active_outputs = outputs
        # PLC 명령 스레드가 처리하는 속도보다 빨리 쓰기를 쌓지 않는다.
        if self._vapor_auto_pending:
            if not all(future.done() for future in self._vapor_auto_pending):
                self._vapor_auto_job = self.after(250, lambda session=self._vapor_auto_session: self._poll_vapor_autocontrol(session))
                return
            try:
                for future in self._vapor_auto_pending:
                    future.result()
            except Exception as error:
                analysis = getattr(self, "append_vapor_analysis_event", None)
                if callable(analysis):
                    analysis("PLC결과", control={"PLC쓰기상태": "실패", "제어사유": str(error)})
                self.stop_vapor_autocontrol(f"PLC 설정값 쓰기 실패: {error}")
                return
            analysis = getattr(self, "append_vapor_analysis_event", None)
            if callable(analysis):
                analysis("PLC결과", control={"PLC쓰기상태": "요청작업완료"})
            if (getattr(self, "_vapor_auto_pending_generation", self._vapor_auto_generation)
                    == self._vapor_auto_generation):
                for entry, value in (self._vapor_auto_pending_values or []):
                    entry.set_value(f"{value:.1f}")
                    self._vapor_dirty_entries.add(entry)
            self._vapor_auto_pending = []
            self._vapor_auto_pending_values = None
            self._vapor_auto_pending_generation = None
        now = time.monotonic()
        # PLC FOG 듀티 주기(5초) 2번에 걸쳐 1초마다 샘플링한다.
        # 구간 끝에서 한 번만 측정하면 PWM 위상을 따라가게 되어, 평균 투과율이
        # 목표에 가까워도 헌팅(진동)이 생긴다.
        last_check = getattr(self, "_vapor_auto_last_feedback_check_at", None)
        if (last_check is None or now - last_check >= 1.0
                or now >= self._vapor_auto_due_at):
            try:
                sample = self._vapor_auto_live_percent(self._vapor_auto_laser)
                self._vapor_auto_last_feedback_check_at = now
                if not hasattr(self, "_vapor_auto_samples"):
                    self._vapor_auto_samples = []
                self._vapor_auto_samples.append((now, sample))
                # 주기 GUI 콜백이 늦게 실행돼도 메모리 사용량을 제한한다.
                window = self.vapor_control.config.interval_sec
                self._vapor_auto_samples = [
                    (t, v) for t, v in self._vapor_auto_samples
                    if 0.0 <= now - t < window
                ]
            except (ValueError, TypeError, OverflowError, PLCError) as error:
                self.stop_vapor_autocontrol(str(error))
                return
            ##### 수정 26.12.12 ###
            # 부스트 종료는 10초 구간을 기다리지 않고 1초 샘플마다 판단한다(v3.8).
            if getattr(self, "_vapor_boost_phase", None) == "boost":
                self._vapor_boost_fast_check(now, target_now)
                if not self._vapor_auto_enabled:
                    return
            ##### 수정 26.12.12 끝 ###
        if now >= self._vapor_auto_due_at:
            try:
                target = target_now
                samples = [value for _stamp, value in self._vapor_auto_samples]
                # 10초 구간의 거의 전체를 덮는 샘플이 필요하다. 몇 초만의 평균은
                # 5초 FOG PWM을 쫓아가게 될 수 있다.
                if (len(samples) < 7 or not self._vapor_auto_samples
                        or self._vapor_auto_samples[0][0] > now - self.vapor_control.config.interval_sec + 2.0):
                    raise ValueError(f"{self.vapor_control.config.interval_sec:g}초 제어 구간의 PM101 측정 데이터가 부족합니다.")
                measured = sum(samples) / len(samples)
                fog_percent = {no: float(self.vapor_fog_current_boxes[no].get_value())
                               for no in fog_ids}
                dt = (self.vapor_control.config.interval_sec
                      if self._vapor_auto_last_step_at is None
                      else now - self._vapor_auto_last_step_at)
                if self._vapor_auto_clear_for_100:
                    # 100%는 의도적인 모든 FOG OFF 모드이지, 측정값이 100%를 넘을 때
                    # 듀티를 올리라는 PID 요청이 아니다.
                    new_fog, error = {}, measured - target
                    self.vapor_control._step_state = "100% FOG OFF 유지"
                    self.vapor_control._step_reason = "목표 100%: FOG1~3 OFF / FAN 유지"
                    self.vapor_control._step_rate = 0.0
                    self.vapor_control._step_requested = 0.0
                    self.vapor_control._step_change = 0.0
                    self.vapor_control._observe_remaining_sec = 0.0
                ##### 수정 26.12.12 ###
                elif self._vapor_boost_step(target, measured, fog_percent, now) is not None:
                    new_fog, error = self._vapor_boost_last_result
                    if not self._vapor_auto_enabled:
                        return
                ##### 수정 26.12.12 끝 ###
                else:
                    new_fog, error = self.vapor_control.calculate(
                        target=target, measured=measured, fog_percent=fog_percent,
                        elapsed_sec=dt, laser=self._vapor_auto_laser,
                    )
                ##### 수정 26.12.11 ###
                # 안정화되면(목표 범위 내 연속, 듀티 변경 없음) 초기값 테이블을 갱신한다.
                learned = self.vapor_control.pop_learned_initial()
                if learned is not None and not self._vapor_auto_clear_for_100:
                    self._learn_vapor_initial_duty(*learned)
                ##### 수정 26.12.11 끝 ###
                # 목표 범위 안 10초 구간이 2번 연속이면 READY. READY가 되면
                # 이후 오차가 +/-5%p를 넘어도 현재 OCE 명령 동안은 유지한다.
                # 피드백 제어는 계속한다. OCE STOP, 발사, 새 목표/파장이
                # 상태 전환을 명령한다.
                # 반올림된 UI 값이 아니라 실제 PM101 샘플이다.
                if (getattr(self, "_vapor_auto_from_oce", False)
                        and getattr(self, "_oce_pid_target_percent", None) == target):
                    if self._oce_vapor_feedback_target != target:
                        self._oce_vapor_ready_windows = 0
                    if abs(error) <= OCE_VAPOR_READY_TOLERANCE_PERCENT:
                        self._oce_vapor_ready_windows += 1
                    else:
                        self._oce_vapor_ready_windows = 0
                    self._oce_vapor_feedback_target = target
                    if self._oce_vapor_ready_windows >= 2:
                        self._oce_vapor_feedback_ready = True
                    # 나중 제어 구간이 허용 범위를 넘었다는 이유만으로 READY 플래그를
                    # 지우지 않는다. OCE가 모드·파장·목표를 바꿀 때까지
                    # 고정(latch)된 상태다.
                else:
                    self._oce_vapor_ready_windows = 0
                    self._oce_vapor_feedback_ready = False
                    self._oce_vapor_feedback_target = None
                changes = []
                for no, value in new_fog.items():
                    if abs(value - fog_percent[no]) >= 0.05:
                        changes.append((f"D{3200 + (no - 1) * 2}",
                                        round(value * VAPOR_PERCENT_PLC_SCALE),
                                        self.vapor_fog_current_boxes[no], value, no))
                # 가드는 PLC 소유 스레드가 실행 시점에 다시 검사하므로,
                # 큐의 쓰기가 OFF/비상정지/종료 뒤에 실행될 수 없다.
                generation = self._vapor_auto_generation
                pending = []
                for address, plc_value, entry, value, fog_no in changes:
                    # 실행 시점에 해당 FOG의 ON 상태를 다시 확인한다. 대기 중인 자동 갱신이
                    # 나중에 꺼진 FOG에 쓰지 않게 한다.
                    def allowed(generation=generation):
                        # COM 작업 스레드에서 호출된다. 여기서는 Tk 호출 금지.
                        return (self._vapor_auto_armed.is_set()
                                and generation == self._vapor_auto_generation)
                    pending.append(self.plc_controller.submit(
                        "write_int32", address, plc_value, guard=allowed,
                    ))
                self._vapor_auto_pending = pending
                self._vapor_auto_pending_generation = generation
                self._vapor_auto_pending_values = [
                    (entry, value) for _, _, entry, value, _ in changes
                ]
                self._vapor_auto_last_step_at = now
                analysis = getattr(self, "append_vapor_analysis_event", None)
                if callable(analysis):
                    analysis("제어판단", control={
                        "제어파장": self._vapor_auto_laser,
                        "목표투과율(%)": target,
                        "제어10초평균(%)": round(measured, 4),
                        "오차(%p)": round(error, 4),
                        "변화속도(%p/s)": round(self.vapor_control._step_rate, 6),
                        "FOG1_요청(%)": new_fog.get(1),
                        "FOG2_요청(%)": new_fog.get(2),
                        "FOG3_요청(%)": new_fog.get(3),
                        "FOG합계_요청(%)": round(sum(new_fog.values()), 3),
                        "단계요청(%p)": self.vapor_control._step_requested,
                        "계산변경량(%p)": self.vapor_control._step_change,
                        "관찰잔여(sec)": round(self.vapor_control._observe_remaining_sec, 3),
                        "제어상태": self.vapor_control._step_state,
                        "제어사유": self.vapor_control._step_reason,
                        "PLC쓰기상태": ("요청" if changes else "변경없음"),
                    })
                self._vapor_auto_due_at = now + self.vapor_control.config.interval_sec
                self._vapor_auto_samples = []
                if self.vapor_control._step_state == "단계 조절":
                    state = "출력 단계 조절 중"
                elif self.vapor_control._step_state in ("반응 관찰 중", "추세 관찰 중"):
                    state = self.vapor_control._step_state
                elif self.vapor_control._step_state == "목표 범위 유지":
                    state = "목표 범위 유지"
                else:
                    state = self.vapor_control._step_state
                print(f"[투과율 단계제어] {self._vapor_auto_laser} 목표={target:.1f}% "
                      f"{self.vapor_control.config.interval_sec:g}초 평균={measured:.1f}% ({len(samples)}개) "
                      f"편차={error:+.1f}%p 상태={state} "
                      f"변화속도={self.vapor_control._step_rate:+.3f}%p/s "
                      f"단계요청={self.vapor_control._step_requested:+.1f}%p "
                      f"실제변경={self.vapor_control._step_change:+.1f}%p "
                      f"관찰잔여={self.vapor_control._observe_remaining_sec:.0f}초 "
                      f"사유={self.vapor_control._step_reason} "
                      f"FOG합={sum(new_fog.values()):.1f}% "
                      f"FOG출력={[(no, new_fog.get(no, 0.0)) for no in fog_ids]} "
                      f"변경={[(address, value) for address, _, _, value, _ in changes] or '없음'}")
            except (ValueError, TypeError, OverflowError, PLCError) as error:
                self.stop_vapor_autocontrol(str(error))
                return
        if self._vapor_auto_enabled:
            self._vapor_auto_job = self.after(250, lambda session=self._vapor_auto_session: self._poll_vapor_autocontrol(session))

    ##### 수정 26.12.12 ###
    def _vapor_hold_step(self, state: str, reason: str) -> None:
        """단계제어를 쉬는 구간(부스트/도달 대기)의 상태를 분석 로그용으로 채운다."""
        control = self.vapor_control
        control._step_state = state
        control._step_reason = reason
        control._step_rate = 0.0
        control._step_requested = 0.0
        control._step_change = 0.0
        control._observe_remaining_sec = 0.0

    def _vapor_boost_predicted_error(self, now: float, target: float) -> tuple:
        """최근 1초 샘플로 (현재 오차, 예측 오차, 하강속도)를 구한다.

        PWM(5초 주기) 때문에 1초 값이 +/-3%p 정도 흔들리므로(12/12 로그),
        최근 5개 평균과 그 앞 5개 평균의 차이로 하강속도를 구한다(v3.9).
        예측 오차 = 최근 5개 평균 오차 + 하강속도(내려갈 때만) x boost_predict_sec.
        """
        cfg = self.vapor_control.config
        samples = getattr(self, "_vapor_auto_samples", [])
        if len(samples) < 5:
            return None, None, 0.0
        recent = samples[-5:]
        mean_recent = sum(v for _, v in recent) / 5
        error = mean_recent - target
        rate = 0.0
        if len(samples) >= 10:
            before = samples[-10:-5]
            mean_before = sum(v for _, v in before) / 5
            span = (recent[-1][0] + recent[0][0] - before[-1][0] - before[0][0]) / 2
            if span > 0:
                rate = min(0.0, (mean_recent - mean_before) / span)
        return error, error + rate * cfg.boost_predict_sec, rate

    def _vapor_boost_fast_check(self, now: float, target: float) -> None:
        """부스트 중 1초마다: 예측 투과율이 목표+여유값 이하이면 바로 FOG3을 끈다."""
        cfg = self.vapor_control.config
        error, predicted, rate = self._vapor_boost_predicted_error(now, target)
        if predicted is None or predicted > cfg.boost_off_margin_percent:
            return
        started = self._vapor_boost_started_at
        elapsed = 0.0 if started is None else now - started
        if not self._end_vapor_boost():
            return
        self._vapor_boost_phase = "settle"
        self._vapor_boost_ended_at = now
        self._vapor_boost_last_mean = None
        reason = (f"예측 투과율 목표+{cfg.boost_off_margin_percent:g}%p 이하: FOG3 OFF "
                  f"(5초평균 오차 {error:+.1f}%p, 속도 {rate:+.2f}%p/s, {elapsed:.0f}초)")
        print(f"[투과율 부스트] {reason}")
        analysis = getattr(self, "append_vapor_analysis_event", None)
        if callable(analysis):
            analysis("부스트종료", control={"제어상태": "부스트 종료", "제어사유": reason,
                                         "목표투과율(%)": target})

    def _vapor_boost_step(self, target: float, measured: float,
                          fog_percent: dict, now: float):
        """FOG3 비례 부스트 시작 처리(v3.9). 부스트/안정 대기 구간이면 (new_fog, error)를 돌려준다.

        1) 부스트: FOG2 = 초기값 고정, FOG3 = 시작 듀티(목표에 비례, toggle에서 계산).
           FOG3은 쓰지 않는다. 단계제어 안 함.
           목표 근처(예측오차가 여유값 + boost_prop_band_percent 이내)에 오면 FOG3을
           하한(12%)까지 비례로 줄인다. 멀리 있을 때는 시작 듀티를 그대로 유지한다.
             비율 = (예측오차 - 5%p) / 10%p   (0~1)
             FOG3 = 하한 + (시작듀티 - 하한) x 비율
           종료: 1초 샘플(5개 평균)의 예측 투과율이 목표+5%p 이하(_vapor_boost_fast_check),
           정체(90초 이후 30초 하강 2%p 미만) 또는 boost_max_sec(5분) 경과(→ 바로 일반 제어).
           (v3.8의 10초·1%p 정체 판정은 안개 도달 지연·PWM 흔들림에서 너무 일찍 꺼져 완화)
        2) 안정 대기(settle): FOG3 OFF 뒤 최대 boost_settle_sec(60초) 동안 FOG2를 초기값으로 둔다.
           목표 아래로 내려가도(오버슈트) FOG2를 줄이지 않는다.
           단, 20초가 지나도 목표+여유값보다 높고 더 이상 내려가지 않으면 바로 일반 제어로 넘긴다.
        일반 제어 구간이면 None을 돌려준다.
        """
        phase = getattr(self, "_vapor_boost_phase", None)
        if phase is None:
            return None
        cfg = self.vapor_control.config
        error = measured - target
        margin = cfg.boost_off_margin_percent
        last_mean = getattr(self, "_vapor_boost_last_mean", None)
        self._vapor_boost_last_mean = measured
        if phase == "boost":
            started = self._vapor_boost_started_at
            elapsed = 0.0 if started is None else now - started
            _now_error, predicted, _rate = self._vapor_boost_predicted_error(now, target)
            if predicted is None:
                predicted = error
            predicted = min(predicted, error)
            ratio = min(1.0, max(0.0, (predicted - margin) / cfg.boost_prop_band_percent))
            duty0 = self._vapor_boost_duty0
            floor = min(cfg.boost_duty_floor_percent, duty0)
            duty = round(floor + (duty0 - floor) * ratio, 1)
            # 정체(v3.9): 90초 이후 30초 동안 2%p도 안 내려가면 초기값이 부족한 것이다.
            # (v3.8은 10초·1%p로 판정해 안개 도달 지연·PWM 흔들림에서 너무 일찍 꺼졌다)
            means = getattr(self, "_vapor_boost_means", [])
            means.append(measured)
            self._vapor_boost_means = means[-4:]
            window = cfg.boost_stall_window_sec
            n = int(round(window / cfg.interval_sec))
            stalled = (elapsed >= cfg.boost_stall_min_sec and len(self._vapor_boost_means) > n
                       and self._vapor_boost_means[-1 - n] - measured < cfg.boost_stall_drop_percent)
            if stalled or elapsed >= cfg.boost_max_sec:
                if not self._end_vapor_boost():
                    self._vapor_boost_last_result = ({}, error)
                    return self._vapor_boost_last_result
                self._vapor_boost_ended_at = now
                # 정체되거나 5분 안에 못 내려왔으면 초기값이 부족한 것이므로 바로 일반 제어로 보정한다.
                self._vapor_boost_phase = None
                self._vapor_hold_step(
                    "부스트 종료",
                    (f"투과율 정체({window:g}초 하강 {cfg.boost_stall_drop_percent:g}%p 미만)" if stalled
                     else f"최대 부스트 {cfg.boost_max_sec:g}초 경과")
                    + ": FOG3 OFF, 일반 제어 전환")
                print(f"[투과율 부스트] {self.vapor_control._step_reason}")
                new_fog = {no: (0.0 if no == 3 else v) for no, v in fog_percent.items()}
                self._vapor_boost_last_result = (new_fog, error)
                return self._vapor_boost_last_result
            new_fog = dict(fog_percent)
            new_fog[3] = duty
            self._vapor_hold_step(
                "부스트",
                f"FOG3 부스트 {duty:.1f}% (비율 {ratio * 100:.0f}%, 예측오차 {predicted:+.1f}%p, "
                f"{elapsed:.0f}/{cfg.boost_max_sec:g}초)")
            self._vapor_boost_last_result = (new_fog, error)
            return self._vapor_boost_last_result
        # phase == "settle"
        ended = self._vapor_boost_ended_at
        waited = 0.0 if ended is None else now - ended
        stuck_high = (waited >= 20.0 and error > margin and last_mean is not None
                      and last_mean - measured < cfg.boost_settle_exit_drop_percent)
        if waited < cfg.boost_settle_sec and not stuck_high:
            self._vapor_hold_step(
                "부스트 후 안정 대기",
                f"FOG2 초기값 유지, 남은 안개 도착 대기 ({waited:.0f}/{cfg.boost_settle_sec:g}초)")
            self._vapor_boost_last_result = (
                {no: (0.0 if no == 3 else v) for no, v in fog_percent.items()}, error)
            return self._vapor_boost_last_result
        if stuck_high:
            print(f"[투과율 부스트] 목표+{margin:g}%p 위에서 정체: 안정 대기 종료, 일반 제어 전환")
        self._vapor_boost_phase = None
        return None

    def _end_vapor_boost(self) -> bool:
        """부스트 종료: FOG3(및 막혀서 사용 안 하는 FOG1)을 OFF하고 듀티 0을 쓴다. FOG2와 FAN은 그대로 둔다."""
        failed = []
        for no in (1, 3):
            name = f"humidifier{no}"
            if self.write_vapor_command(name, False):
                button = self.vapor_buttons[name]
                button.set_state(False)
                button.set_text(f"Fog {no} OFF")
            else:
                failed.append(name)
        if failed:
            self.stop_vapor_autocontrol(f"부스트 종료 FOG OFF 명령 실패: {failed}")
            return False
        try:
            for no in (1, 3):
                self.plc_controller.write_int32(f"D{3200 + (no - 1) * 2}", 0)
        except PLCError as error:
            self.stop_vapor_autocontrol(f"부스트 종료 FOG 설정값 0% 쓰기 실패: {error}")
            return False
        for no in (1, 3):
            entry = self.vapor_fog_current_boxes[no]
            entry.set_value("0.0")
            self._vapor_dirty_entries.discard(entry)
        self.sync_vapor_runtime_state()
        return True
    ##### 수정 26.12.12 끝 ###

    def write_vapor_fog_input_percent(self, fog_no: int, value: str | float) -> bool:
        """FOG 1~3 설정값을 10배 스케일 DINT로 쓴다."""
        if getattr(self, "_oce_vapor_static_hold", False):
            return False
        if self._vapor_auto_enabled:
            messagebox.showwarning("자동제어 중", "자동제어 OFF 후 FOG 설정을 변경하세요.")
            return False
        try:
            percent = float(value)
            if not 0 <= percent <= 100:
                raise ValueError("FOG 입력값은 0~100%로 입력하세요.")
            self.plc_controller.write_int32(f"D{3200 + (fog_no - 1) * 2}",
                                            round(percent * VAPOR_PERCENT_PLC_SCALE))
        except (PLCError, ValueError, OverflowError) as error:
            messagebox.showerror("PLC 쓰기 오류", str(error))
            return False
        return True

    def write_vapor_fan_input_percent(
        self,
        value: str | float,
    ) -> bool:
        """수증기 FAN 1 입력 %를 D3138에 10배 스케일로 쓴다."""
        if getattr(self, "_oce_vapor_static_hold", False):
            return False
        if self._vapor_auto_enabled:
            messagebox.showwarning("자동제어 중", "자동제어 OFF 후 FAN 설정을 변경하세요.")
            return False
        try:
            percent = float(value)
            if not 0.0 <= percent <= 100.0:
                raise ValueError(
                    "수증기 FAN 입력값은 0~100%로 입력하세요."
                )
            plc_value = round(percent * VAPOR_PERCENT_PLC_SCALE)
            self.plc_controller.set_device("D3138", plc_value)
        except (PLCError, ValueError, OverflowError) as error:
            messagebox.showerror("PLC 쓰기 오류", str(error))
            return False

        print(
            f"수증기 FAN 1 입력 설정: D3138="
            f"{percent:g}% -> PLC WORD {plc_value}"
        )
        return True

    def write_vapor_rise_time_setpoint(self, value: str | float) -> bool:
        """열선 승온시간(초)을 10배 스케일의 D3056 한 워드로 설정한다."""
        try:
            seconds = float(value)
            if not math.isfinite(seconds):
                raise ValueError("승온시간은 유효한 숫자로 입력하세요.")
            # PLC 1워드에 쓰기 전에 정확히 0.1초 단위인지 확인한다.
            scaled = seconds * VAPOR_RISE_TIME_PLC_SCALE
            if abs(scaled - round(scaled)) > 1e-8:
                raise ValueError("승온시간은 0.1초 단위로 입력하세요.")
            max_seconds = 32767 / VAPOR_RISE_TIME_PLC_SCALE
            if not 0.1 <= seconds <= max_seconds:
                raise ValueError(f"승온시간은 0.1~{max_seconds:.1f}초 범위로 입력하세요.")
            plc_word = int(round(scaled))
            self.plc_controller.set_device(VAPOR_RISE_TIME_DEVICE, plc_word)
        except (PLCError, ValueError, OverflowError) as error:
            messagebox.showerror("승온시간 설정 오류", str(error))
            return False
        self.vapor_rise_time_entry.set_value(f"{plc_word / VAPOR_RISE_TIME_PLC_SCALE:.1f}")
        self._vapor_dirty_entries.discard(self.vapor_rise_time_entry)
        print(f"수증기 열선 승온시간: {seconds}초 -> {VAPOR_RISE_TIME_DEVICE} 원시값 {plc_word}")
        return True

    def commit_vapor_rise_time_entry(self, _event=None) -> None:
        """수동 입력 시 포커스 이탈에서 D3056에 반영한다."""
        entry = self.vapor_rise_time_entry
        if entry in self._vapor_dirty_entries:
            self.write_vapor_rise_time_setpoint(entry.get_value())

    def commit_vapor_heater_entry(self, event=None) -> None:
        """열선 SV 키보드 입력 확정 시 D3048/D3052에 최종값을 기록한다."""
        widget = getattr(event, 'widget', None)
        for no, entry in self.vapor_heater_entries.items():
            if widget is entry and entry in self._vapor_dirty_entries:
                if self.write_vapor_heater_temperature_setpoint(no, entry.get_value()):
                    self._vapor_dirty_entries.discard(entry)
                break

    def write_vapor_heater_temperature_setpoint(
        self,
        heater_no: int,
        value: str | float,
    ) -> bool:
        """수증기 열선 온도 설정값을 10배 스케일 1워드로 쓴다."""
        try:
            device = VAPOR_HEATER_SETPOINT_DEVICES[heater_no]
            plc_value = self.write_temperature(device, value)
        except (
            KeyError,
            PLCError,
            ValueError,
            OverflowError,
        ) as error:
            messagebox.showerror("PLC 쓰기 오류", str(error))
            return False

        print(
            f"수증기 열선 {heater_no} 온도 설정: "
            f"{device}={float(value):g}℃ -> PLC WORD {plc_value}"
        )
        return True

    # 자동 분석 기록: 그래프 USB 저장과 별개. 기록 정지마다 한 파일 생성.
    def _vapor_analysis_snapshot(self) -> dict[str, object]:
        """분석 로그 한 행에 넣을 현재 화면 값(목표, FOG/FAN 설정·ON 상태, 제어 상태 등)을 모은다."""
        def number(widget):
            try:
                value = float(widget.get_value())
                return round(value, 5) if math.isfinite(value) else ""
            except (AttributeError, TypeError, ValueError, OverflowError):
                return ""

        def button_state(name):
            button = getattr(self, "vapor_buttons", {}).get(name)
            return int(bool(button.state)) if button is not None else ""

        boxes = getattr(self, "vapor_fog_current_boxes", {})
        fog = {n: number(boxes.get(n)) for n in (1, 2, 3)}
        selected = (getattr(self, "_vapor_auto_laser", None)
                    if getattr(self, "_vapor_auto_enabled", False)
                    else getattr(self, "selected_vapor_laser", ""))
        target = ""
        if (getattr(self, "_vapor_auto_enabled", False)
                and getattr(self, "_oce_aerosol_supply_state", 0) in (0x01, 0x02)
                and getattr(self, "_oce_pid_target_percent", None) is not None):
            try:
                target = float(self._oce_pid_target_percent)
            except (ValueError, TypeError, OverflowError):
                pass
        if target == "":
            target = number(getattr(self, "vapor_transmittance_entries", {}).get(selected))
        result = {
            "제어파장": selected,
            "제어ON": int(bool(getattr(self, "_vapor_auto_enabled", False))),
            "목표투과율(%)": target,
            "FOG합계_설정표시(%)": (round(sum(fog.values()), 5)
                                  if all(isinstance(v, float) for v in fog.values()) else ""),
            "FAN1_입력설정(%)": number(getattr(self, "vapor_fan_speed_entry", None)),
            "FAN1_실측RPM": getattr(self, "_last_plc_values", {}).get("vapor_fan1_rpm_current", ""),
        }
        for no in (1, 2, 3):
            result[f"FOG{no}_설정표시(%)"] = fog[no]
            result[f"FOG{no}_ON"] = button_state(f"humidifier{no}")
            result[f"FAN{no}_ON"] = button_state(f"dehumidifier{no}")
        return result

    def start_vapor_analysis_capture(self) -> None:
        """새 분석 기록(VaporAnalysisCapture)을 시작한다."""
        # 기록 시작마다 독립된 새 분석 기록을 만든다.
        self._vapor_analysis_capture = VaporAnalysisCapture()
        self.append_vapor_analysis_event("기록시작")

    def append_vapor_analysis_event(self, kind: str, sample=None, *, control=None) -> None:
        """분석 기록에 이벤트 행을 추가한다. sample은 측정값, control은 제어 판단 값."""
        capture = getattr(self, "_vapor_analysis_capture", None)
        if capture is None:
            return
        values = self._vapor_analysis_snapshot()
        if sample is not None:
            values.update({
                "589측정(mW)": sample.raw589,
                "589기준(mW)": sample.reference589,
                "589투과율(%)": sample.percent589,
                "1064측정(mW)": sample.raw1064,
                "1064기준(mW)": sample.reference1064,
                "1064투과율(%)": sample.percent1064,
            })
        if control:
            values.update(control)
        capture.append(kind, self.current_vapor_elapsed(), values=values)

    ##### 수정 26.12.11 ###
    def save_vapor_analysis_on_stop(self, kind: str = "기록정지") -> None:
        """분석 기록을 마무리하고 CSV로 백그라운드 저장한다(26.12.11: 파일 이름 vaporlog_… 형식)."""
    ##### 수정 26.12.11 끝 ###
        capture = getattr(self, "_vapor_analysis_capture", None)
        self._vapor_analysis_capture = None
        if capture is None:
            return
        ##### 수정 26.12.11 ###
        capture.append(kind, self.current_vapor_elapsed(),
        ##### 수정 26.12.11 끝 ###
                       values=self._vapor_analysis_snapshot())
        if capture.samples == 0 and capture.controls == 0:
            # 곧바로 Start/Stop한 기록은 진단 데이터로 쓸모가 없다.
            return
        rows = capture.snapshot()
        ##### 수정 26.12.11 ###
        stem = build_log_stem(rows)
        ##### 수정 26.12.11 끝 ###

        def save():
            try:
                ##### 수정 26.12.11 ###
                return VaporAnalysisCapture.save(rows, stem=stem)
                ##### 수정 26.12.11 끝 ###
            except OSError:
                # EXE가 보호된 설치 폴더에 있어 저장이 안 되면, 실험 데이터를 잃지 않도록
                # 사용자 문서 폴더에 대신 저장한다.
                backup = (Path.home() / "Documents" / "AtmosphereSimulator"
                          / "analysis_logs")
                ##### 수정 26.12.11 ###
                return VaporAnalysisCapture.save(rows, backup, stem=stem)
                ##### 수정 26.12.11 끝 ###

        def success(path):
            print(f"[투과율 분석 기록] {len(rows)}행 자동 저장: {path}")

        def failed(error):
            print(f"[투과율 분석 기록] 저장 실패: {error}")
            messagebox.showerror("분석 기록 저장 오류", f"분석 CSV를 저장하지 못했습니다.\n{error}")

        background = getattr(self, "_background_files", None)
        if background is not None:
            # 공용 백그라운드 작업의 콜백은 반환값을 받지 못하므로,
            # 만들어진 경로를 보관해 메인 스레드 성공 콜백에서 쓴다.
            result = {}
            def write_file():
                result["path"] = save()
            background.submit(write_file, lambda: success(result.get("path")), failed)
        else:
            try:
                success(save())
            except (OSError, ValueError) as error:
                failed(error)

    def start_vapor_recording(self, *, _request_generation: int | None = None) -> None:
        """589/1064 두 채널 기록을 시작하고 체크한 파장을 그래프에 표시한다."""
        generation = getattr(self, "_vapor_recording_generation", 0)
        if _request_generation is not None and _request_generation != generation:
            return
        if not self._plc_runtime_connected or not self.plc_controller.is_connected:
            messagebox.showerror("PLC 쓰기 오류", "PLC가 연결되어 있지 않습니다.")
            return
        if self.vapor_measurement_interval_ms() is None:
            messagebox.showwarning("기록 시작", "데이터주기(sec)를 0보다 큰 값으로 입력하세요.")
            return
        # 연결 객체가 남아 있어도 실제 PLC 응답이 없는 경우 기록을 막는다.
        try:
            for device in VAPOR_LASER_MEASUREMENT_DEVICES.values():
                self.plc_controller.read_int32(device)
        except PLCError as error:
            messagebox.showerror("PLC 쓰기 오류", str(error))
            return
        if (generation != getattr(self, "_vapor_recording_generation", 0)
                or getattr(self, "_closing", False) or not self._plc_runtime_connected):
            return
        self._vapor_recording_paused = False
        self.vapor_record_start_button.set_state(True)    # T: 녹색
        self.vapor_record_stop_button.set_state(False)    # F: 아이보리
        self.vapor_record_start_button.set_enabled(False) # 기록 중 중복 시작 방지 
        self.vapor_record_stop_button.set_enabled(True)   # 기록정지 허용 
        start_analysis = getattr(self, "start_vapor_analysis_capture", None)
        if callable(start_analysis):
            start_analysis()
        self.sync_vapor_measurement_state()

    def stop_vapor_recording(self) -> None:
        """데이터와 누적시간을 보존하고 그래프 기록/가동시간을 정지한다."""
        self._vapor_recording_generation = getattr(self, "_vapor_recording_generation", 0) + 1
        runtime = getattr(self, "_async_actions", None)
        if runtime is not None:
            runtime.cancel_recording_starts()
        self._vapor_recording_paused = True
        self.sync_vapor_runtime_state()
        self.vapor_record_start_button.set_state(False)   # F: 아이보리
        self.vapor_record_stop_button.set_state(False)    # 정지 후에도 아이보리
        self.vapor_record_start_button.set_enabled(True) # 재시작 허용 
        self.vapor_record_stop_button.set_enabled(True)   # T : 클릭허용
        self.cancel_vapor_measurement_job()
        save_analysis = getattr(self, "save_vapor_analysis_on_stop", None)
        if callable(save_analysis):
            save_analysis()

    def vapor_measurement_enabled(self) -> bool:
        """그래프 기록은 기록 시작/정지 버튼 상태로만 결정한다."""
        return self._plc_runtime_connected and not self._vapor_recording_paused

    def normalize_vapor_interval_entry(self, _event=None) -> None:
        """입력을 확정할 때 데이터주기 최소값 0.1초를 화면에도 반영한다."""
        try:
            interval = float(self.vapor_interval_entry.get_value())
        except (TypeError, ValueError, OverflowError):
            interval = 0.0
        if not math.isfinite(interval) or interval < 0.1:
            self.vapor_interval_entry.set_value("0.1")
        self.restart_vapor_measurement_schedule()

    def vapor_measurement_interval_ms(self) -> int | None:
        """데이터주기(sec)를 Tkinter 타이머용 ms로 변환한다."""
        try:
            interval_sec = float(
                self.vapor_interval_entry.get_value()
            )
        except (TypeError, ValueError):
            return None
        if not math.isfinite(interval_sec) or interval_sec <= 0.0:
            return None
        return max(100, round(interval_sec * 1000.0))

    def vapor_sample_limit(self) -> int:
        """X축 표시 범위의 샘플 수. 전체 기록은 이 값으로 제한하지 않는다."""
        try:
            return max(
                2,
                min(1000000, math.ceil(float(self.vapor_sample_count_entry.get_value()) * 1.10)),
            )
        except (AttributeError, TypeError, ValueError, OverflowError):
            return 1000

    def vapor_view_duration(self) -> float:
        """그래프에 보여줄 시간 폭(초) = 표시 샘플 수 x 측정 간격."""
        try:
            interval = float(self.vapor_interval_entry.get_value())
            if not math.isfinite(interval) or interval <= 0:
                raise ValueError
            interval = max(0.1, interval)
        except (AttributeError, TypeError, ValueError):
            interval = 0.1
        try:
            duration = self.vapor_sample_limit() * interval
            return max(0.001, duration) if math.isfinite(duration) else 100.0
        except OverflowError:
            return 100.0

    def vapor_view_window(self) -> tuple[float, float, float]:
        """현재 그래프 시간 창 (시작, 끝, 전체 길이)."""
        start = None if self._vapor_follow_latest else self._vapor_view_start
        window = self.vapor_history.window(self.vapor_view_duration(), start)
        self._vapor_view_start = window[0]
        return window

    def scroll_vapor_chart(self, action: str, value: str, unit: str = "") -> None:
        """그래프 스크롤바 이동 처리."""
        start, end, extent = self.vapor_view_window()
        duration = end - start
        if action == "moveto":
            start = float(value) * extent
        elif action == "scroll":
            start += int(value) * duration * (0.9 if unit == "pages" else 0.1)
        else:
            return
        self._vapor_view_start = max(0.0, min(start, extent - duration))
        self._vapor_follow_latest = self._vapor_view_start >= extent - duration - 1e-8
        self.draw_transmittance_data()

    def cancel_vapor_measurement_job(self) -> None:
        """예약된 다음 측정을 취소한다."""
        if self._vapor_measurement_job is None:
            return
        try:
            self.after_cancel(self._vapor_measurement_job)
        except tk.TclError:
            pass
        self._vapor_measurement_job = None

    def schedule_next_vapor_measurement(self) -> None:
        """측정 간격 뒤 다음 수증기 측정을 예약한다."""
        interval_ms = self.vapor_measurement_interval_ms()
        if interval_ms is None or not self.vapor_measurement_enabled():
            self._vapor_measurement_job = None
            return
        self._vapor_measurement_job = self.after(
            interval_ms,
            self.record_vapor_measurement,
        )

    def sync_vapor_measurement_state(self) -> None:
        """기록 시작/정지·레이저 선택에 맞춰 그래프와 가동시간을 동기화한다."""
        self.sync_vapor_runtime_state()
        if not self.vapor_measurement_enabled():
            self.cancel_vapor_measurement_job()
            return
        if self._vapor_measurement_job is None:
            self.schedule_next_vapor_measurement()

    def restart_vapor_measurement_schedule(self, _event=None) -> None:
        """데이터주기 변경 시 기존 타이머를 새 주기로 다시 시작한다."""
        self.cancel_vapor_measurement_job()
        self.sync_vapor_measurement_state()

    def record_vapor_measurement(self) -> None:
        """589/1064를 같은 경과시간으로 계속 기록한다. 화면 범위는 기록량과 무관."""
        self._vapor_measurement_job = None
        if not self.vapor_measurement_enabled():
            return

        values = []
        for laser in VAPOR_LASER_DEVICES:
            measurement = self._last_plc_values.get(f"vapor_{laser}_measurement", 0)
            percent = self.calculate_vapor_transmittance(measurement, laser)
            if laser == self.selected_vapor_laser:
                percent = self.effective_vapor_transmittance(percent)
            values.extend((measurement, percent))
        # 각 투과율 기록에 실제로 쓴 기준값을 함께 보관한다.
        # 기록 중에 기준값이 바뀔 수 있으므로, 내보낼 때의 설정값만으로는
        # 같은 CSV의 예전 투과율을 설명할 수 없다.
        references = {}
        for laser in VAPOR_LASER_DEVICES:
            try:
                value = float(self.vapor_powermeter_reference_entries[laser].get_value())
                references[laser] = value if math.isfinite(value) and value >= 0 else None
            except (ValueError, TypeError, OverflowError):
                references[laser] = None
        self.vapor_history.append(
            self.current_vapor_elapsed(), *values,
            reference589=references["laser589"],
            reference1064=references["laser1064"],
        )
        self.append_vapor_analysis_event("측정", self.vapor_history.samples[-1])
        # 과거 그래프로 스크롤해 둔 상태에서는 선택 구간이 바뀌지 않는다.
        # 100ms 측정마다 같은 옛 샘플로 이동·다시 그리기를 반복하지 않고
        # 스크롤바는 최대 1초에 한 번만 갱신한다.
        redraw = getattr(self, "_vapor_follow_latest", True)
        if not redraw:
            now = time.monotonic()
            if now - getattr(self, "_vapor_old_view_redraw_at", -1e20) >= 1.0:
                redraw = True
                self._vapor_old_view_redraw_at = now
        if redraw:
            refresh = getattr(self, "_graph_refresh", None)
            if refresh is None:
                self.draw_transmittance_data()
            else:
                refresh.request()
        self.schedule_next_vapor_measurement()

    def sync_vapor_runtime_state(self) -> None:
        """기록이 시작되면 카운트하고 기록 정지 시 누적시간을 보존한다."""
        now = time.monotonic()
        if self.vapor_measurement_enabled():
            if self._vapor_started_at is None:
                self._vapor_started_at = now
        elif self._vapor_started_at is not None:
            self._vapor_elapsed_seconds += now - self._vapor_started_at
            self._vapor_started_at = None
        self.update_vapor_runtime_label()

    def current_vapor_elapsed(self) -> float:
        """수증기 기록 경과시간(초)."""
        elapsed = self._vapor_elapsed_seconds
        if self._vapor_started_at is not None:
            elapsed += time.monotonic() - self._vapor_started_at
        return elapsed

    def update_vapor_runtime_label(self) -> None:
        """경과시간 라벨을 '분 m 초 s'로 갱신한다."""
        if not hasattr(self, "vapor_runtime_label"):
            return
        total_seconds = int(self.current_vapor_elapsed())
        minutes, seconds = divmod(total_seconds, 60)
        self.vapor_runtime_label.configure(text=f"{minutes} m {seconds:02d} s")

    def update_vapor_runtime_display(self) -> None:
        """경과시간 표시를 주기적으로 갱신한다."""
        self.update_vapor_runtime_label()
        if self.running:
            self._vapor_runtime_job = self.after(
                VAPOR_RUNTIME_REFRESH_MS,
                self.update_vapor_runtime_display,
            )

    def get_vapor_settings(self) -> dict[str, object]:
        """수증기 모듈의 사용자가 입력한 설정값을 반환한다."""
        return {
            "sample_count": self.vapor_sample_count_entry.get_value(),
            "sample_interval_sec": self.vapor_interval_entry.get_value(),
            "transmittance_percent": self.vapor_transmittance_entry.get_value(),
            "transmittance_percent_589": self.vapor_transmittance_entries["laser589"].get_value(),
            "transmittance_percent_1064": self.vapor_transmittance_entries["laser1064"].get_value(),
            "powermeter_reference_mv": (self.vapor_powermeter_reference_entries[self.selected_vapor_laser].get_value()
                                        if self.selected_vapor_laser in VAPOR_LASER_DEVICES else 0.000),
            "powermeter_reference_589_mv": self.vapor_powermeter_reference_entries["laser589"].get_value(),
            "powermeter_reference_1064_mv": self.vapor_powermeter_reference_entries["laser1064"].get_value(),
            "manual_measurement": False,  # 수동 체크박스 삭제; 구 설정 호환용
            "measurement_laser": self.selected_vapor_laser[5:],
            "heater1_temperature_c": self.vapor_heater_entries[1].get_value(),
            "heater2_temperature_c": self.vapor_heater_entries[2].get_value(),
            "fan_speed_percent": self.vapor_fan_speed_entry.get_value(),
        }

    def click_vapor_usb_save(self) -> None:
        """USB 저장 버튼을 누르고 있는 동안 베이지색으로 표시한다."""
        self.vapor_usb_button.set_state(False)
        self.save_usb_data()

    def finish_vapor_usb_feedback(self) -> None:
        """USB 저장 버튼 눌림 표시를 되돌린다."""
        self.vapor_usb_button.set_state(False)  # F: 아이보리 유지

    def click_vapor_clear_data(self) -> None:
        """누르는 동안 흰색으로 표시하고 데이터를 삭제한다."""
        self.vapor_clear_button.set_state(False)
        self.clear_vapor_data()

    def finish_vapor_clear_feedback(self) -> None:
        """지우기 버튼 눌림 표시를 되돌린다."""
        self.vapor_clear_button.set_state(False)  # F: 아이보리 유지

    def save_usb_data(self) -> None:
        """저장 버튼을 눌렀을 때만 모든 589/1064 기록을 CSV로 저장한다."""
        if not self.vapor_history.samples:
            messagebox.showwarning(
                "데이터 저장",
                "저장할 그래프 데이터가 없습니다.",
            )
            return

        file_path = filedialog.asksaveasfilename(
            title="그래프 데이터 저장",
            defaultextension=".csv",
            filetypes=(("CSV 파일", "*.csv"),),
            initialfile=(
                "vapor_data_"
                f"{datetime.now():%Y%m%d_%H%M%S}.csv"
            ),
        )
        if not file_path:
            return

        settings = self.get_vapor_settings()
        # 메모리의 전체 이력을 지금 캡처하고, 사용자가 저장 위치를 고른 뒤에만 쓴다.
        # 측정은 그와 별개로 계속된다.
        samples = self.vapor_history.export_samples()
        def write_file():
            with open(
                file_path,
                "w",
                newline="",
                encoding="utf-8-sig",
            ) as csv_file:
                writer = csv.writer(csv_file)
                # 측정 CSV 형식에 맞춤: 메타데이터 1줄 뒤에
                # 정렬된 7개 열, 샘플마다 두 기준값 포함.
                writer.writerow([
                    "데이터 주기(sec)", f"{float(settings['sample_interval_sec']):.15g}",
                    "", "", "", "", "",
                ])
                writer.writerow([
                    "경과시간(sec)",
                    "측정 당시 589 기준값(mW)",
                    "589 파워미터 측정값(mW)",
                    "589 투과율(%)",
                    "측정 당시 1064 기준값(mW)",
                    "1064 파워미터 측정값(mW)",
                    "1064 투과율(%)",
                ])
                # 소수 파워 측정값과 각 샘플 캡처 당시 실제 기준값을 유지한다.
                # 경과시간과 퍼센트는 소수 셋째 자리로,
                # 제공된 예시 CSV와 맞춘다.
                def csv_3dp(value):
                    return f"{value:.3f}".rstrip("0").rstrip(".")
                writer.writerows((
                    csv_3dp(s.elapsed),
                    "" if s.reference589 is None else f"{s.reference589:.15g}",
                    f"{s.raw589:.15g}",
                    csv_3dp(s.percent589),
                    "" if s.reference1064 is None else f"{s.reference1064:.15g}",
                    f"{s.raw1064:.15g}",
                    csv_3dp(s.percent1064),
                ) for s in samples)
        def failed(error):
            messagebox.showerror("데이터 저장 오류", f"CSV 파일을 저장하지 못했습니다.\n{error}")
        def saved():
            messagebox.showinfo("데이터 저장", "CSV 파일 저장이 완료되었습니다.")
        files = getattr(self, "_background_files", None)
        if files is not None:
            files.submit(write_file, saved, failed)
            return
        try:
            write_file()
        except OSError as error:
            failed(error)
            return
        saved()

    def clear_vapor_data(self) -> None:
        """그래프 측정 이력을 지운다(분석 로그에는 '기록초기화' 이벤트만 남김)."""
        self.vapor_history.clear()
        # 그래프를 지워도 이전 진단 샘플은 버리지 않는다.
        if getattr(self, "_vapor_analysis_capture", None) is not None:
            analysis = getattr(self, "append_vapor_analysis_event", None)
            if callable(analysis):
                analysis("기록초기화")
        self._vapor_follow_latest = True
        self._vapor_view_start = 0.0
        self.draw_transmittance_data()
        self._vapor_elapsed_seconds = 0.0
        self._vapor_started_at = (
            time.monotonic() if self.vapor_measurement_enabled() else None
        )
        self.update_vapor_runtime_label()

    # 난류모듈 제어화면 -------------------------------------------------

    def can_switch_to_zone(self, section: int, zone: int) -> bool:
        """가동/냉각 중 시스템 선택이 달라지는 구간 전환을 차단한다."""
        if getattr(self, "_heater_tune_active", False):
            messagebox.showwarning("구간 변경 제한", "히터 튜닝 중에는 구간을 변경할 수 없습니다.")
            return False
        selected = self.pattern_data["selections"].get(f"{section}-{zone}")
        if selected is None:
            return True  # 선택 항목이 없는 구버전 DAT는 현재 선택을 유지.
        if (self.system_running or self.cooling_mode_is_active()) and any(
            button.state != saved
            for button, saved in zip(self.system_select_buttons, selected)
        ):
            messagebox.showwarning(
                "구간 변경 제한",
                "가동 또는 냉각 중에는 시스템 1·2 선택값이 다른 구간으로 "
                "변경할 수 없습니다. STOP 후 구간을 변경하세요.",
            )
            return False
        return True

    def select_section(self, section: int, state: bool) -> None:
        """난류 섹션(1~3) 선택. 같은 섹션을 다시 누르면 1구간 PID를 다시 적용한다."""
        if not state:
            # 이미 선택된 섹션을 다시 눌러도 PLC 연결 후
            # 그 구간 PID를 적용할 수 있어야 한다.
            self.section_buttons[section - 1].set_state(True)
            if self.current_section == section and self.current_zone == 1:
                self._heater_pid_apply_for_control_selection(section, 1)
            return
        if not self.can_switch_to_zone(section, 1):
            for index, button in enumerate(self.section_buttons, start=1):
                button.set_state(index == self.current_section)
            return

        self.store_current_zone_settings()
        self.current_section = section
        self.current_zone = 1
        self.selected_pattern_section = f"{section}-1구간"
        for idx, candidate in enumerate(range(1, SECTION_COUNT + 1)):
            self.section_buttons[idx].set_state(candidate == section)

        # 261130: 구간 이름 변경
        # for zone, button in enumerate(self.zone_buttons, start=1):
        #     button.set_text(f"{section}-{zone}구간")
        #     button.set_state(zone == 1)

        for zone, button in enumerate(self.zone_buttons, start=1):
            button.set_text(f"{ {1: 1064, 2: 589, 3: 532}[section]}-{zone}")
            button.set_state(zone == 1)

        self.apply_recalled_system_selection()
        self.apply_zone_settings(section, 1)
        self._heater_pid_apply_for_control_selection(section, 1)
        self.restart_active_circulations()

    def click_zone(self, zone: int, state: bool) -> None:
        """난류 구간(1~10) 선택. 같은 구간을 다시 누르면 PID 적용 명령으로 처리한다."""
        if not state:
            # 처음 1-1 선택은 이미 켜져 있다. 다시 누르는 것은 선택 해제가 아니라
            # 명시적인 PID 적용 명령이다.
            self.zone_buttons[zone - 1].set_state(True)
            if self.current_zone == zone:
                self._heater_pid_apply_for_control_selection(self.current_section, zone)
            return
        if not self.can_switch_to_zone(self.current_section, zone):
            for index, button in enumerate(self.zone_buttons, start=1):
                button.set_state(index == self.current_zone)
            return
        self.store_current_zone_settings()
        self.current_zone = zone
        for index, button in enumerate(self.zone_buttons, start=1):
            button.set_state(index == zone)
        self.apply_recalled_system_selection()
        self.apply_zone_settings(self.current_section, zone)
        self._heater_pid_apply_for_control_selection(self.current_section, zone)
        self.restart_active_circulations()
        print(f"구간 {self.current_section}-{zone} ON")

    def click_system_select(self, system: int, state: bool) -> None:
        """난류 시스템(1/2) 선택 토글. 튜닝·냉각모드 중에는 바꿀 수 없다."""
        if getattr(self, "_heater_tune_active", False):
            button = self.system_select_buttons[system - 1]
            button.set_state(not state)
            button.set_text(state_text(not state))
            return
        button = self.system_select_buttons[system - 1]

        if self.cooling_mode_is_active():
            button.set_state(not state)
            button.set_text(state_text(not state))
            return

        if self.system_running:
            if not self.set_system_heater(system, state):
                previous_state = not state
                button.set_state(previous_state)
                button.set_text(state_text(previous_state))
                self.update_operation_indicators()
                return
            if state:
                self.running_systems.add(system)
                if not self.start_system_fans(system):
                    self.stop_system()
                    return
            else:
                if not self.stop_system_fans(system):
                    button.set_state(True)
                    button.set_text(state_text(True))
                    return
                self.running_systems.discard(system)
            self.sync_system_running_state()

        button.set_text(f"{state_text(state)}")
        # 사용자 선택은 구간별 편집 값이며 Save/종료 때 DAT로 저장된다.
        self._system_selection_is_transient = False
        self.update_operation_indicators()
        print(f"system {system} select {state_text(state)}")

    def sync_system_running_state(self) -> None:
        """START/STOP 가동 상태에 맞춰 두 버튼 표시를 갱신한다."""
        if self.start_button is not None:
            self.start_button.set_state(self.system_running)
        if self.stop_button is not None:
            self.stop_button.set_state(not self.system_running)

    def update_operation_indicators(self) -> None:
        """Heating/Cooling은 PLC의 실제 RUN 상태로 표시한다."""
        for (system, field), indicator in self.operation_indicators.items():
            if field == "heating":
                active = bool(
                    self._last_plc_values.get(
                        f"heater{system}_running",
                        False,
                    )
                )
            elif field == "cooling":
                active = bool(
                    self._last_plc_values.get(
                        "chiller_running",
                        False,
                    )
                )
            else:
                selected = self.system_select_buttons[system - 1].state
                active = self.system_running and selected
            image = (
                self.green_indicator_image
                if active
                else self.orange_indicator_image
            )
            if getattr(indicator, "_last_run_image", None) != image:
                indicator.configure(image=image)
                indicator._last_run_image = image

    def set_circulation_button(self, system: int, active: bool) -> None:
        """순환 버튼의 색상과 문구를 현재 모드에 맞게 표시한다."""
        button = self.circulation_buttons[system]
        button.mode = "red" if active else "green"
        button.set_text("순환" if active else "기본")
        button.set_state(True)

    def on_button(
        self,
        name: str,
        state: bool,
        button: GradientButton | None = None,
    ) -> None:
        """모든 장비 버튼 명령을 이름에 따라 한 곳에서 분기한다."""
        if name.startswith("hfan"):
            system, fan_no = map(int, name.replace("hfan", "").split("_"))
            self.click_fan(system, fan_no, True, state, button)

        elif name.startswith("cfan"):
            system, fan_no = map(int, name.replace("cfan", "").split("_"))
            self.click_fan(system, fan_no, False, state, button)

        elif name.startswith("system"):
            system = int(name.replace("system", ""))
            self.click_system_select(system, state)

        elif name == "start":
            self.start_system()

        elif name == "stop":
            self.stop_system()

        else:
            raise ValueError(f"알 수 없는 버튼 이름: {name}")

    def click_fan(
        self,
        system: int,
        fan_no: int,
        is_heater: bool,
        state: bool,
        button: GradientButton | None = None,
    ) -> None:
        """난류 FAN 버튼 처리: 기본 FAN 선택을 바꾸고, 운전 중이면 PLC에 명령한다."""
        key = (system, is_heater, fan_no)
        if self.cooling_mode_is_active():
            self.set_fan_state(system, is_heater, fan_no, True)
            return
        if self.circulation_active.get(system, False):
            self.restore_current_circulation_display(system)
            return

        previous_state = self.basic_fan_states[key]
        # 정지/미선택 상태에서는 선택값만 편집한다. 실제 출력은 START 후 적용.
        if self.system_fans_can_run(system) and not self.write_fan_command(
            system, is_heater, fan_no, state
        ):
            self.set_fan_state(system, is_heater, fan_no, previous_state)
            return
        self.basic_fan_states[key] = state
        self.set_fan_state(system, is_heater, fan_no, state)

    def cooling_mode_is_active(self) -> bool:
        """냉각모드가 진행 중인지."""
        return bool(self._cooling_previous_airflows is not None or self._cooling_mode_job is not None or (
            self.cooling_mode_button is not None and self.cooling_mode_button.state
        ))

    def system_fans_can_run(self, system: int) -> bool:
        """해당 시스템 FAN을 돌려도 되는지(운전 중, 선택됨, 냉각모드·비상정지 아님)."""
        return bool(
            self.system_running and system in self.running_systems
            and self.system_select_buttons[system - 1].state
            and not self.cooling_mode_is_active()
            and not getattr(self, "_oce_emergency_stop_active", False)
        )

    def show_basic_fan_selection(self, system: int) -> None:
        """해당 시스템 FAN 버튼을 기본 선택 상태로 표시한다."""
        for is_heater, fan_no in FAN_LAYOUT:
            self.set_fan_state(system, is_heater, fan_no,
                               self.basic_fan_states[(system, is_heater, fan_no)])

    def start_system_fans(self, system: int) -> bool:
        """해당 시스템 FAN 운전: 순환모드면 순환 시작, 아니면 기본 선택대로 ON/OFF 명령."""
        if not self.system_fans_can_run(system):
            return False
        if self.circulation_active[system]:
            self.start_circulation_cycle(system)
            return self.circulation_jobs[system] is not None
        for is_heater, fan_no in FAN_LAYOUT:
            state = self.basic_fan_states[(system, is_heater, fan_no)]
            if not self.write_fan_command(system, is_heater, fan_no, state):
                return False
        self.show_basic_fan_selection(system)
        return True

    def stop_system_fans(self, system: int) -> bool:
        """해당 시스템 FAN을 모두 OFF한다(순환모드 표시는 유지)."""
        self.cancel_circulation_job(system)
        # STOP은 모드 변경이 아니다. 순환모드/마지막 단계 표시를 유지한다.
        if not self.circulation_active[system]:
            self.circulation_pattern_keys[system] = None
            self.circulation_current_stage[system] = None
        self.circulation_saved_states[system] = {}
        ok = True
        for is_heater, fan_no in FAN_LAYOUT:
            if not self.write_fan_command(system, is_heater, fan_no, False):
                ok = False
        if not self.circulation_active[system]:
            self.show_basic_fan_selection(system)
        return ok

    def write_fan_command(
        self,
        system: int,
        is_heater: bool,
        fan_no: int,
        state: bool,
    ) -> bool:
        """팬 종류·번호·ON/OFF에 맞는 PLC 명령 주소에 1을 쓴다."""
        try:
            device = FAN_COMMAND_DEVICES[(system, is_heater, fan_no)][state]
        except KeyError:
            print(
                "fan command address error: "
                f"system={system}, heater={is_heater}, fan={fan_no}"
            )
            return False

        try:
            self.plc_controller.set_device(device, 1)
        except PLCError as error:
            messagebox.showerror("PLC 쓰기 오류", str(error))
            return False
        return True

    def toggle_turbulence_circulation(self, enabled: bool) -> None:
        """난류모듈 밸브1 IN/OUT 통합 제어."""

        button = self.turbulence_circulation_button

        # 수동모드 및 PLC 운전 가능 상태 확인
        if self.control_mode != "manual" or not self._vapor_control_ready():
            button.set_state(not enabled)
            return

        # 밸브1 IN/OUT 명령 전송
        results = [
            self.write_valve_command(1, direction, enabled)
            for direction in ("in", "out")
        ]

        # 명령 실패 시 두 밸브에 OFF 요청
        if not all(results):
            for direction in ("in", "out"):
                self.write_valve_command(1, direction, False)

            button.set_state(False)
            button.set_text("냉각수 순환 확인 필요")

            messagebox.showerror(
                "냉각수 순환",
                "밸브1 명령 실패: 실제 밸브 상태를 확인하세요."
            )
            return

        # 기존 개별 밸브 버튼 상태 동기화
        for direction in ("in", "out"):
            b = self.valve_buttons.get((1, direction))

            if b is not None:
                b.set_state(enabled)
                b.set_text(
                    valve_button_text(1, direction, enabled)
                )

        # 통합 버튼 상태 및 문구 갱신
        button.set_state(enabled)
        button.set_text(
            f"냉각수 순환 {'ON' if enabled else 'OFF'}"
        )

    def toggle_vapor_circulation(self, enabled: bool) -> None:
        """수증기모듈 밸브2 IN/OUT 통합 제어."""

        button = self.vapor_circulation_button

        # 수동모드 및 PLC 운전 가능 상태 확인
        if self.control_mode != "manual" or not self._vapor_control_ready():
            button.set_state(not enabled)
            return

        # 밸브2 IN/OUT 명령 전송
        results = [
            self.write_valve_command(2, direction, enabled)
            for direction in ("in", "out")
        ]

        # 명령 실패 시 두 밸브에 OFF 요청
        if not all(results):
            for direction in ("in", "out"):
                self.write_valve_command(2, direction, False)

            button.set_state(False)
            button.set_text("냉각수 순환 확인 필요")

            messagebox.showerror(
                "냉각수 순환",
                "밸브2 명령 실패: 실제 밸브 상태를 확인하세요."
            )
            return

        # 기존 개별 밸브 버튼 상태 동기화
        for direction in ("in", "out"):
            b = self.valve_buttons.get((2, direction))

            if b is not None:
                b.set_state(enabled)
                b.set_text(
                    valve_button_text(2, direction, enabled)
                )

        # 통합 버튼 상태 및 문구 갱신
        button.set_state(enabled)
        button.set_text(
            f"냉각수 순환 {'ON' if enabled else 'OFF'}"
        )

    def click_valve(
        self,
        valve_no: int,
        direction: str,
        state: bool,
        button: GradientButton,
    ) -> None:
        """밸브 버튼 상태에 맞는 ON/OFF 원격 명령을 전송한다."""
        if not self.write_valve_command(valve_no, direction, state):
            previous_state = not state
            button.set_state(previous_state)
            button.set_text(
                valve_button_text(
                    valve_no,
                    direction,
                    previous_state,
                )
            )
            return

        button.set_text(
            valve_button_text(valve_no, direction, state)
        )
        circulation_button = getattr(self, {
            1: "turbulence_circulation_button",
            2: "vapor_circulation_button",
        }.get(valve_no, ""), None)
        if circulation_button is not None:
            both = all(
                getattr(self.valve_buttons.get((valve_no, flow)), "state", False)
                for flow in ("in", "out")
            )
            circulation_button.set_state(both)
            circulation_button.set_text(f"냉각수 순환 {'ON' if both else 'OFF'}")

    def write_valve_command(
        self,
        valve_no: int,
        direction: str,
        state: bool,
    ) -> bool:
        """밸브 1/2의 IN(SUPPLY)·OUT(RETURN) 명령 주소에 1을 쓴다."""
        key = (valve_no, direction.lower())
        try:
            device = VALVE_COMMAND_DEVICES[key][state]
        except KeyError:
            print(
                "valve command address error: "
                f"valve={valve_no}, direction={direction}, "
                f"state={state}"
            )
            return False

        try:
            self.plc_controller.set_device(device, 1)
        except PLCError as error:
            messagebox.showerror("PLC 쓰기 오류", str(error))
            return False

        print(
            f"밸브 {key[0]} {key[1].upper()} "
            f"{state_text(state)} -> {device}"
        )
        return True

    def set_system_heater(self, system: int, state: bool) -> bool:
        """선택 시스템의 히터 RUN/STOP 주소에 1을 쓴다."""
        try:
            device = HEATER_COMMAND_DEVICES[system][state]
        except KeyError:
            print(
                "heater command address error: "
                f"system={system}, state={state}"
            )
            return False

        try:
            self.plc_controller.set_device(device, 1)
        except PLCError as error:
            messagebox.showerror("PLC 쓰기 오류", str(error))
            return False

        print(
            f"Heater system={system}, "
            f"state={state_text(state)}, device={device}"
        )
        return True

    def set_system_operation(self, state: bool) -> bool:
        """공용 칠러 RUN=M1745, STOP=M1755에 1을 쓴다."""
        device = SYSTEM_OPERATION_COMMAND_DEVICES[state]
        try:
            self.plc_controller.set_device(device, 1)
        except PLCError as error:
            messagebox.showerror("PLC 쓰기 오류", str(error))
            return False
        print(f"공용 칠러 {'RUN' if state else 'STOP'} -> {device}=1")
        return True

    def click_circulation(self, system: int) -> None:
        """현재 선택 구간의 1~6단계 난류패턴 순환을 켜거나 끈다."""
        if self.cooling_mode_is_active():
            self.set_circulation_button(system, self.circulation_active[system])
            return
        active = not self.circulation_active[system]

        if active:
            pattern_key = self.current_pattern_key()
            if not self.has_runnable_pattern(system, pattern_key):
                self.set_circulation_button(system, False)
                return

            self.circulation_active[system] = True
            self.set_circulation_button(system, True)
            if self.system_fans_can_run(system):
                self.start_circulation_cycle(system)
        else:
            self.circulation_active[system] = False
            self.set_circulation_button(system, False)
            self.stop_circulation_cycle(system)

    def current_pattern_key(self) -> str:
        """현재 제어화면에서 선택된 세부 구간의 저장 키를 반환한다."""
        return f"{self.current_section}-{self.current_zone}"

    def get_system_pattern(
        self,
        system: int,
        pattern_key: str | None = None,
    ) -> list[dict[str, object]]:
        """선택 구간에서 지정 시스템의 6단계 패턴을 반환한다."""
        key = pattern_key or self.current_pattern_key()
        return self.pattern_data["zones"][key][system - 1]

    def has_runnable_pattern(self, system: int, pattern_key: str) -> bool:
        """6단계 중 유지시간이 0보다 큰 단계가 있는지 확인한다."""
        return any(
            float(stage["time_sec"]) > 0
            for stage in self.get_system_pattern(system, pattern_key)
        )

    def start_circulation_cycle(
        self,
        system: int,
        *,
        preserve_saved_states: bool = False,
    ) -> None:
        """현재 선택 구간의 1단계부터 패턴 순환을 시작한다."""
        self.cancel_circulation_job(system)

        if not self.system_fans_can_run(system):
            return

        if not preserve_saved_states:
            saved: dict[tuple[bool, int], bool] = {}
            for is_heater in (True, False):
                for fan_no in range(1, 5):
                    saved[(is_heater, fan_no)] = self.basic_fan_states[(system, is_heater, fan_no)]
            self.circulation_saved_states[system] = saved

        pattern_key = self.current_pattern_key()
        self.circulation_pattern_keys[system] = pattern_key
        self.circulation_current_stage[system] = None
        self.run_circulation_stage(system, 0)

    def run_circulation_stage(self, system: int, start_stage: int) -> None:
        """0초 단계는 건너뛰고 지정 시간 동안 해당 팬 패턴을 표시한다."""
        self.circulation_jobs[system] = None
        if getattr(self, "_oce_emergency_stop_active", False):
            self.circulation_active[system] = False
            self.set_circulation_button(system, False)
            return
        if not self.circulation_active[system]:
            return
        if not self.system_fans_can_run(system):
            return

        pattern_key = self.circulation_pattern_keys[system]
        if pattern_key is None:
            return
        stages = self.get_system_pattern(system, pattern_key)

        stage_index: int | None = None
        duration_sec = 0.0
        for offset in range(PATTERN_STAGE_COUNT):
            candidate = (start_stage + offset) % PATTERN_STAGE_COUNT
            candidate_time = float(stages[candidate]["time_sec"])
            if candidate_time > 0:
                stage_index = candidate
                duration_sec = candidate_time
                break

        if stage_index is None:
            self.circulation_active[system] = False
            self.set_circulation_button(system, False)
            self.stop_circulation_cycle(system)
            return

        if not self.apply_circulation_stage(
            system,
            stages[stage_index],
        ):
            self.abort_circulation_cycle(system)
            return

        self.circulation_current_stage[system] = stage_index
        print(
            f"순환 PLC 적용: 구간={pattern_key}, system={system}, "
            f"단계={stage_index + 1}, 시간={duration_sec} sec"
        )
        next_stage = (stage_index + 1) % PATTERN_STAGE_COUNT
        delay_ms = max(1, int(round(duration_sec * 1000)))
        self.circulation_jobs[system] = self.after(
            delay_ms,
            lambda s=system, n=next_stage: self.run_circulation_stage(s, n),
        )

    def apply_circulation_stage(
        self,
        system: int,
        stage_data: dict[str, object],
    ) -> bool:
        """한 단계의 팬 8개 상태를 PLC에 쓰고 제어화면에도 적용한다."""
        fan_states = stage_data["fans"]
        for index, (is_heater, fan_no) in enumerate(FAN_LAYOUT):
            state = bool(fan_states[index])
            if not self.write_fan_command(
                system,
                is_heater,
                fan_no,
                state,
            ):
                return False
            self.set_fan_state(
                system,
                is_heater,
                fan_no,
                state,
            )
        return True

    def restore_current_circulation_display(self, system: int) -> None:
        """현재 순환 단계 표시를 복원한다. 정지 중에는 출력 명령을 보내지 않는다."""
        pattern_key = self.circulation_pattern_keys.get(system)
        stage_index = self.circulation_current_stage.get(system)
        if pattern_key is None or stage_index is None:
            self.show_basic_fan_selection(system)
            return
        stage = self.get_system_pattern(system, pattern_key)[stage_index]
        if not self.system_fans_can_run(system):
            for (is_heater, fan_no), state in zip(FAN_LAYOUT, stage["fans"]):
                self.set_fan_state(system, is_heater, fan_no, bool(state))
            return
        if not self.apply_circulation_stage(system, stage):
            self.abort_circulation_cycle(system)

    def restart_active_circulations(self) -> None:
        """구간 선택이나 패턴 변경 시 가동 중인 순환을 새 패턴으로 재시작한다."""
        for system in SYSTEMS:
            if not self.circulation_active.get(system, False):
                continue
            pattern_key = self.current_pattern_key()
            if self.has_runnable_pattern(system, pattern_key):
                self.start_circulation_cycle(
                    system,
                    preserve_saved_states=True,
                )
            else:
                self.circulation_active[system] = False
                self.set_circulation_button(system, False)
                self.stop_circulation_cycle(system)

    def stop_circulation_cycle(self, system: int) -> None:
        """순환을 취소하고 기본 FAN 선택값을 복원한다. 출력은 가동 중에만 쓴다."""
        self.cancel_circulation_job(system)
        if self.system_fans_can_run(system):
            if not self.start_system_fans(system):
                self.stop_system()
        self.show_basic_fan_selection(system)
        self.circulation_saved_states[system] = {}
        self.circulation_pattern_keys[system] = None
        self.circulation_current_stage[system] = None

    def abort_circulation_cycle(self, system: int) -> None:
        """PLC 명령 실패 시 다음 단계 예약을 중단한다."""
        self.cancel_circulation_job(system)
        self.circulation_active[system] = False
        self.set_circulation_button(system, False)
        self.circulation_saved_states[system] = {}
        self.circulation_pattern_keys[system] = None
        self.circulation_current_stage[system] = None

    def cancel_circulation_job(self, system: int) -> None:
        """해당 시스템의 FAN 순환 타이머를 취소한다."""
        job = self.circulation_jobs.get(system)
        if job is not None:
            try:
                self.after_cancel(job)
            except tk.TclError:
                pass
            self.circulation_jobs[system] = None

    def set_fan_state(
        self,
        system: int,
        is_heater: bool,
        fan_no: int,
        state: bool,
    ) -> None:
        """FAN 버튼 표시 상태와 문구를 바꾼다(PLC 쓰기 없음)."""
        button = self.fan_buttons[(system, is_heater, fan_no)]
        button.set_state(state)
        fan_type = fan_type_name(is_heater)
        button.set_text(fan_button_text(system, fan_no, is_heater, state))
        print(
            f"{fan_type} system={system}, fan={fan_no}, "
            f"state={state_text(state)}"
        )

    def click_cooling_mode(self, state: bool) -> None:
        """냉각 설정을 적용하고 H/C FAN 16개를 설정 시간 동안 가동한다."""
        if state:
            self.start_cooling_mode()
        else:
            self.stop_cooling_mode()

    def set_cooling_mode_button(self, state: bool) -> None:
        """냉각모드 버튼의 상태와 문구를 함께 갱신한다."""
        if self.cooling_mode_button is None:
            return
        self.cooling_mode_button.set_state(state)
        self.cooling_mode_button.set_text(
            f"냉각모드  {state_text(state)}"
        )

    def get_cooling_mode_values(self) -> tuple[float, float, float] | None:
        """냉각온도(℃), C.wind(%), 가동시간(min)을 읽어 검증한다."""
        if len(self.cooling_setting_labels) != 3:
            messagebox.showwarning(
                "입력 확인",
                "냉각모드 설정값을 확인하세요.",
            )
            return None

        try:
            temperature, cwind_percent, duration_min = (
                float(label.get_value())
                for label in self.cooling_setting_labels
            )
        except (TypeError, ValueError):
            messagebox.showwarning(
                "입력 확인",
                "냉각온도, C.wind, 가동시간을 숫자로 입력하세요.",
            )
            return None

        if not all(math.isfinite(value) for value in (temperature, cwind_percent, duration_min)):
            messagebox.showwarning("입력 확인", "유한한 숫자를 입력하세요.")
            return None
        if not 0.0 <= cwind_percent <= 100.0:
            messagebox.showwarning(
                "입력 확인",
                "C.wind 설정값은 0~100%로 입력하세요.",
            )
            return None
        if duration_min < 0.0:
            messagebox.showwarning(
                "입력 확인",
                "냉각모드 가동시간은 0분 이상으로 입력하세요.",
            )
            return None

        return temperature, cwind_percent, duration_min

    def apply_cooling_settings(self) -> None:
        """냉각모드 설정값 라벨에 저장된 값을 표시한다."""
        for label, value in zip(self.cooling_setting_labels, self.pattern_data["cooling_settings"]):
            label.set_value(str(value))

    def set_cooling_setting(self, label: NumericValueLabel, value: str) -> None:
        """냉각모드 설정값 하나를 바꾸고 검사 후 파일에 저장한다. 잘못되면 되돌린다."""
        previous = label.get_value()
        label.set_value(value)
        values = self.get_cooling_mode_values()
        if values is None:
            label.set_value(previous)
            return
        self.pattern_data["cooling_settings"] = list(values)
        if not self.save_pattern_file():
            messagebox.showerror("저장 오류", "냉각모드 최종 설정값을 저장하지 못했습니다.")

    @staticmethod
    def cooling_fan_keys() -> tuple[tuple[int, bool, int], ...]:
        """냉각모드에서 제어할 H.FAN/C.FAN 총 16개 키."""
        return tuple(
            (system, is_heater, fan_no)
            for system in SYSTEMS
            for is_heater in (True, False)
            for fan_no in range(1, 5)
        )

    def write_all_cooling_fan_commands(self, state: bool) -> bool:
        """H.FAN 8개와 C.FAN 8개의 기존 ON/OFF 명령을 전송한다."""
        errors = []
        for system, is_heater, fan_no in self.cooling_fan_keys():
            try:
                device = FAN_COMMAND_DEVICES[(system, is_heater, fan_no)][state]
                self.plc_controller.set_device(device, 1)
                self.set_fan_state(system, is_heater, fan_no, state)
            except (KeyError, PLCError) as error:
                errors.append(str(error))
                if state:
                    break  # ON 실패 후 추가 기동은 중단. OFF는 나머지도 모두 시도.
        if errors:
            messagebox.showerror("PLC 쓰기 오류", "\n".join(errors))
            return False
        return True

    def stop_cooling_outputs(self) -> bool:
        """FAN OFF, 칠러 RUN STOP 및 기존 풍량 복원 (전원 명령 미사용)."""
        fans_ok = self.write_all_cooling_fan_commands(False)
        run_ok = self.set_system_operation(False)
        airflows_ok = self.restore_pre_cooling_airflows()
        for system in SYSTEMS:
            self.show_basic_fan_selection(system)
        return fans_ok and run_ok and airflows_ok

    def capture_pre_cooling_airflows(self) -> bool:
        """냉각모드 진입 전 FAN 풍량 설정값을 저장해 둔다."""
        if self._cooling_previous_airflows is not None:
            return True
        try:
            values = {key: float(self.textboxes[key].get_value()) for key in AIRFLOW_SETPOINT_DEVICES}
            if not all(math.isfinite(value) and 0 <= value <= 100 for value in values.values()):
                raise ValueError("기존 FAN 풍량은 0~100%의 숫자여야 합니다.")
        except (KeyError, TypeError, ValueError) as error:
            messagebox.showerror("입력 확인", str(error))
            return False
        self._cooling_previous_airflows = values
        return True

    def restore_pre_cooling_airflows(self) -> bool:
        """냉각모드 종료 시 저장해 둔 FAN 풍량을 PLC에 다시 쓴다."""
        if self._cooling_previous_airflows is None:
            return True
        ok = True
        for key, value in self._cooling_previous_airflows.items():
            try:
                self.plc_controller.write_int32(AIRFLOW_SETPOINT_DEVICES[key],
                                                round(value * AIRFLOW_PLC_SCALE))
            except PLCError as error:
                ok = False
                messagebox.showerror("FAN 풍량 복원 오류", str(error))
        if ok:
            self._cooling_previous_airflows = None
        return ok

    def write_cooling_mode_setpoints(
        self,
        temperature: float,
        cwind_percent: float,
    ) -> bool:
        """냉각온도와 공통 풍량을 적용한다. 입력 C.wind를 H/C FAN 모두에 쓴다."""
        try:
            self.write_temperature("D3140", temperature)
            cwind_plc_value = round(
                cwind_percent * AIRFLOW_PLC_SCALE
            )
            for system in SYSTEMS:
                for wind in ("hwind", "cwind"):
                    for fan_no in range(1, 5):
                        device = AIRFLOW_SETPOINT_DEVICES[
                            f"system{system}_{wind}{fan_no}_set"
                        ]
                        self.plc_controller.write_int32(
                            device,
                            cwind_plc_value,
                        )
        except (
            KeyError,
            PLCError,
            ValueError,
            OverflowError,
        ) as error:
            messagebox.showerror("PLC 쓰기 오류", str(error))
            return False

        print(f"냉각모드 온도 설정: D3140={temperature:g}℃")
        print(
            f"냉각모드 H.wind/C.wind 설정: 16개 FAN="
            f"{cwind_percent:g}% -> PLC DINT {cwind_plc_value}"
        )
        return True

    def start_cooling_mode(self) -> None:
        """냉각 설정값 적용 후 칠러와 H.FAN/C.FAN을 가동한다."""
        if getattr(self, "_oce_emergency_stop_active", False):
            self.set_cooling_mode_button(False)
            return
        values = self.get_cooling_mode_values()
        if values is None:
            self.set_cooling_mode_button(False)
            return

        temperature, cwind_percent, duration_min = values
        self.pattern_data["cooling_settings"] = list(values)
        if not self.save_pattern_file():
            self.set_cooling_mode_button(False)
            messagebox.showerror("저장 오류", "냉각모드 최종 설정값을 저장하지 못했습니다.")
            return
        # 순환 예약/일반 START를 먼저 정지하여 냉각 출력을 덮어쓰지 않게 한다.
        if self._cooling_mode_job is not None:
            self.stop_cooling_mode()
            if self.cooling_mode_is_active():
                return
        self.set_cooling_mode_button(False)
        self.stop_system()
        if self.system_running:
            return
        heaters_stopped = [self.set_system_heater(system, False) for system in SYSTEMS]
        if not all(heaters_stopped):
            return
        if not self.capture_pre_cooling_airflows():
            return
        if not self.write_cooling_mode_setpoints(temperature, cwind_percent):
            self.set_cooling_mode_button(not self.stop_cooling_outputs())
            return

        if not self.set_system_operation(True):
            self.set_cooling_mode_button(not self.stop_cooling_outputs())
            return

        if not self.write_all_cooling_fan_commands(True):
            self.set_cooling_mode_button(not self.stop_cooling_outputs())
            return

        if self._cooling_mode_job is not None:
            try:
                self.after_cancel(self._cooling_mode_job)
            except tk.TclError:
                pass

        self.set_cooling_mode_button(True)
        delay_ms = max(0, int(round(duration_min * 60_000)))
        self._cooling_mode_job = self.after(delay_ms, self.finish_cooling_mode)
        self.show_notice_popup(
            "냉각모드 가동 중", UIConfig.GREEN, duration_ms=1600
        )

    def stop_cooling_mode(self) -> None:
        """수동 OFF 시 타이머를 취소하고 팬/칠러를 정지한다."""
        if self._cooling_mode_job is not None:
            try:
                self.after_cancel(self._cooling_mode_job)
            except tk.TclError:
                pass
            self._cooling_mode_job = None

        self.set_cooling_mode_button(not self.stop_cooling_outputs())

    def finish_cooling_mode(self) -> None:
        """설정시간이 끝나면 팬/칠러를 정지한다."""
        self._cooling_mode_job = None
        self.set_cooling_mode_button(not self.stop_cooling_outputs())

    def save_control(self) -> None:
        """현재 구간 설정을 저장한다(Save 버튼)."""
        self.store_current_zone_settings()
        if not self.save_pattern_file():
            messagebox.showerror(
                "Save 오류",
                "설정값 파일을 저장하지 못했습니다.",
            )
            return
        if self.save_button is not None:
            self.save_button.set_state(True)
            self.after(
                BUTTON_FEEDBACK_MS,
                lambda: self.save_button.set_state(False),
            )
        self.show_notice_popup(
            "Save Complete", UIConfig.GREEN, duration_ms=1500
        )
        print("zone setting values:", self.get_zone_setting_values())

    def recall_control(self) -> None:
        """저장된 설정을 다시 불러와 적용한다(Recall 버튼). 냉각모드 중에는 불가."""
        if self.cooling_mode_is_active():
            messagebox.showwarning("Recall 제한", "냉각모드 OFF 후 RECALL을 실행하세요.")
            return
        if not self.load_pattern_file():
            messagebox.showerror(
                "Recall 오류",
                "저장된 설정값을 불러오지 못했습니다.",
            )
            return

        # 가동 중 선택상태 변경은 의도치 않은 히터 ON/OFF를 만들 수 있다.
        # 선택상태가 다르면 설정값 PLC 기록도 실행하지 않고 안내한다.
        if not self.apply_recalled_system_selection():
            return
        self.apply_zone_settings(self.current_section, self.current_zone)
        self.apply_cooling_settings()
        if not self.write_recalled_setpoints_to_plc():
            return

        if self.recall_button is not None:
            self.recall_button.set_state(True)
            self.after(
                BUTTON_FEEDBACK_MS,
                lambda: self.recall_button.set_state(False),
            )
        self.show_notice_popup(
            "Recall Complete", "#ffe23b", duration_ms=1500
        )

    def get_zone_setting_values(self) -> dict[str, float]:
        """현재 구간에 저장할 온도·팬 풍량 설정값 19개를 반환한다."""
        values: dict[str, float] = {}
        for key in CONTROL_SETTING_KEYS:
            try:
                values[key] = float(self.textboxes[key].get_value())
            except (KeyError, TypeError, ValueError):
                values[key] = 0.0
        return values

    @staticmethod
    def create_default_zone_settings() -> dict[str, float]:
        """한 구간의 제어 설정값 19개를 모두 0으로 만든다."""
        return {key: 0.0 for key in CONTROL_SETTING_KEYS}

    def normalize_zone_settings(self, value: object) -> dict[str, float]:
        """파일에서 읽은 구간별 설정값을 숫자 19개로 보정한다."""
        normalized = self.create_default_zone_settings()
        if not isinstance(value, dict):
            return normalized

        for key in CONTROL_SETTING_KEYS:
            try:
                normalized[key] = float(value.get(key, 0.0))
            except (TypeError, ValueError):
                normalized[key] = 0.0
        return normalized

    def store_current_zone_settings(self) -> None:
        """화면의 설정값 19개와 시스템 1/2 선택상태를 현재 구간에 보관한다."""
        if not all(key in self.textboxes for key in CONTROL_SETTING_KEYS):
            return
        key = self.current_pattern_key()
        self.pattern_data["settings"][key] = self.get_zone_setting_values()
        self.pattern_data["basic_fans"][key] = [
            self.basic_fan_states[fan_key] for fan_key in BASIC_FAN_KEYS
        ]
        if (not getattr(self, "_system_selection_is_transient", False)
                and len(getattr(self, "system_select_buttons", [])) == len(SYSTEMS)):
            self.pattern_data["selections"][key] = [
                bool(button.state) for button in self.system_select_buttons
            ]

    def apply_recalled_system_selection(self) -> bool:
        """현재 구간에 저장된 시스템 선택을 UI에 복원한다(PLC 운전 명령 없음)."""
        selected = self.pattern_data["selections"].get(self.current_pattern_key())
        if selected is None:
            # 기존 19개 설정값 DAT에는 선택정보가 없다. 기존 UI 상태를 유지한다.
            return True

        if self.system_running and any(
            button.state != saved
            for button, saved in zip(self.system_select_buttons, selected)
        ):
            messagebox.showwarning(
                "Recall 제한",
                "시스템 가동 중에는 저장된 시스템 1·2 선택 상태를 "
                "변경하지 않습니다. STOP 후 RECALL을 실행하세요.",
            )
            return False

        for button, saved in zip(self.system_select_buttons, selected):
            button.set_state(saved)
            button.set_text(state_text(saved))
        self._system_selection_is_transient = False
        self.update_operation_indicators()
        return True

    def apply_zone_settings(self, section: int, zone: int) -> None:
        """선택한 구간의 설정값 19개를 제어화면 입력칸에 표시한다."""
        if not all(key in self.textboxes for key in CONTROL_SETTING_KEYS):
            return
        values = self.pattern_data["settings"][f"{section}-{zone}"]
        for key in CONTROL_SETTING_KEYS:
            value = float(values.get(key, 0.0))
            display_value = (
                str(int(value))
                if value.is_integer()
                else str(value)
            )
            self.textboxes[key].set_value(display_value)
        saved_fans = self.pattern_data["basic_fans"][f"{section}-{zone}"]
        self.basic_fan_states = dict(zip(BASIC_FAN_KEYS, saved_fans))
        for system in SYSTEMS:
            if self.cooling_mode_is_active() or self.circulation_jobs[system] is not None:
                continue
            self.show_basic_fan_selection(system)
            if self.system_fans_can_run(system) and not self.circulation_active[system]:
                if not self.start_system_fans(system):
                    self.stop_system()
                    return

    # 난류 패턴설정 화면 ------------------------------------------------
    @staticmethod
    def create_default_zone_pattern() -> list[list[dict[str, object]]]:
        """한 구간의 #1/#2 시스템, 6단계 기본 패턴을 만든다."""
        return [
            [
                {
                    "time_sec": 0.0,
                    "fans": list(DEFAULT_FAN_STATES),
                }
                for _ in range(PATTERN_STAGE_COUNT)
            ]
            for _ in SYSTEMS
        ]

    @classmethod
    def create_default_pattern_data(cls) -> dict[str, object]:
        """30개 구간의 난류패턴과 설정값 570개의 기본 데이터를 만든다."""
        return {
            "version": 7,
            "zones": {
                key: cls.create_default_zone_pattern()
                for key in ZONE_KEYS
            },
            "settings": {
                key: cls.create_default_zone_settings()
                for key in ZONE_KEYS
            },
            # None: 구버전 DAT에 선택정보가 없음을 의미(기존 UI 선택 유지).
            "selections": {key: None for key in ZONE_KEYS},
            "basic_fans": {key: [False] * len(BASIC_FAN_KEYS) for key in ZONE_KEYS},
            "cooling_settings": [0.0, 0.0, 0.0],
            "vapor_references": None,  # None: 기준값 행이 없는 구 DAT (JSON 이관 대상)
        }

    def load_pattern_file(self) -> bool:
        """프로그램 시작 시 표 형식 DAT 파일에서 30개 구간 패턴을 불러온다."""
        try:
            if self.pattern_file_path.exists():
                text = csv_read_pattern(self.pattern_file_path)
                self.pattern_data = self.parse_pattern_table(text)
                self.snapshot_saved_turbulence_patterns()
                print(f"pattern load: {self.pattern_file_path}")
                return True
            else:
                self.save_pattern_file()
                return False
        except (OSError, TypeError, ValueError) as error:
            print(f"pattern load error: {error}")
            self.pattern_data = self.create_default_pattern_data()
            return False

    def parse_pattern_table(self, text: str) -> dict[str, object]:
        """DAT 내용을 해석한다."""
        data = self.create_default_pattern_data()
        current_zone: str | None = None
        record_count = 0
        for line_number, raw_line in enumerate(text.splitlines(), start=1):
            line = raw_line.strip()
            if not line or line.startswith(";"):
                continue

            # 포트 설정은 같은 DAT의 첫 [구간] 위에 저장된다.
            if line.partition(",")[0].strip() in (
                "PM101_589", "PM101_1064", "PM101_BAUDRATE", "PM101_POLL_SECONDS"
            ):
                continue

            if line.startswith("파워미터기준값,"):
                fields = line.split(",")
                if len(fields) != 3:
                    raise ValueError(f"{line_number}행 파워미터 기준값 수 오류")
                values = [float(value) for value in fields[1:]]
                if not all(math.isfinite(value) and value >= 0 for value in values):
                    raise ValueError(f"{line_number}행 파워미터 기준값 범위 오류")
                data["vapor_references"] = dict(zip(VAPOR_LASER_DEVICES, values))
                continue

            if line.startswith("냉각설정,"):
                fields = line.split(",")
                if len(fields) != 4:
                    raise ValueError(f"{line_number}행 냉각 설정값 수 오류")
                values = [float(value) for value in fields[1:]]
                if (not all(math.isfinite(value) for value in values)
                        or not 0 <= values[1] <= 100 or values[2] < 0):
                    raise ValueError(f"{line_number}행 냉각 설정값 범위 오류")
                data["cooling_settings"] = values
                continue

            if line.startswith("[") and line.endswith("]"):
                zone_name = line[1:-1].strip()
                if zone_name.endswith("구간"):
                    zone_name = zone_name[:-2].strip()
                if zone_name not in data["zones"]:
                    raise ValueError(f"{line_number}행 구간 이름 오류: {zone_name}")
                current_zone = zone_name
                continue

            if line.startswith("시스템,"):
                continue
            if line.startswith("제어설정,"):
                continue
            if current_zone is None:
                raise ValueError(f"{line_number}행 앞에 구간 제목이 없습니다.")

            fields = [field.strip() for field in line.split(",")]
            if fields[0] == "시스템선택":
                # 신규 DAT: 구간별 시스템 선택을 명시적인 별도 항목으로 저장.
                if len(fields) != len(SYSTEMS) + 1:
                    raise ValueError(f"{line_number}행 시스템 선택 항목 수 오류")
                try:
                    data["selections"][current_zone] = [
                        FAN_STATE_VALUES[value.upper()] for value in fields[1:]
                    ]
                except KeyError as error:
                    raise ValueError(
                        f"{line_number}행 시스템 선택은 ON 또는 OFF여야 합니다."
                    ) from error
                continue
            if fields[0] == "기본팬":
                if len(fields) != len(BASIC_FAN_KEYS) + 1:
                    raise ValueError(f"{line_number}행 기본 FAN 상태 수 오류")
                try:
                    data["basic_fans"][current_zone] = [FAN_STATE_VALUES[value.upper()] for value in fields[1:]]
                except KeyError as error:
                    raise ValueError(f"{line_number}행 기본 FAN 상태는 ON/OFF여야 합니다.") from error
                continue
            if fields[0] == "설정값":
                # 구버전 DAT의 19개 숫자 + 시스템 선택 2개도 계속 읽는다.
                numeric_end = len(CONTROL_SETTING_KEYS) + 1
                if len(fields) not in (numeric_end, numeric_end + len(SYSTEMS)):
                    raise ValueError(
                        f"{line_number}행 제어 설정값 수가 올바르지 않습니다."
                    )
                try:
                    values = [float(value) for value in fields[1:numeric_end]]
                except ValueError as error:
                    raise ValueError(
                        f"{line_number}행 제어 설정값은 숫자로 입력하세요."
                    ) from error
                data["settings"][current_zone] = self.normalize_zone_settings(
                    dict(zip(CONTROL_SETTING_KEYS, values))
                )
                if len(fields) > numeric_end:
                    try:
                        data["selections"][current_zone] = [
                            FAN_STATE_VALUES[value.upper()]
                            for value in fields[numeric_end:]
                        ]
                    except KeyError as error:
                        raise ValueError(
                            f"{line_number}행 시스템 선택은 ON 또는 OFF여야 합니다."
                        ) from error
                continue

            if len(fields) != 11:
                raise ValueError(f"{line_number}행 항목 수가 올바르지 않습니다.")

            system = int(fields[0].lstrip("#"))
            stage = int(fields[1])
            time_sec = float(fields[2])
            if (
                system not in SYSTEMS
                or stage not in range(1, PATTERN_STAGE_COUNT + 1)
                or time_sec < 0
            ):
                raise ValueError(f"{line_number}행 시스템·단계·시간 값 오류")

            try:
                fans = [FAN_STATE_VALUES[value.upper()] for value in fields[3:]]
            except KeyError as error:
                raise ValueError(
                    f"{line_number}행 팬 상태는 ON 또는 OFF로 입력하세요."
                ) from error

            data["zones"][current_zone][system - 1][stage - 1] = {
                "time_sec": time_sec,
                "fans": fans,
            }
            record_count += 1

        if record_count == 0:
            raise ValueError("저장된 난류패턴 데이터가 없습니다.")
        return data

    def save_pattern_file(self) -> bool:
        """DAT 파일로 저장한다."""
        temporary_path = self.pattern_file_path.with_suffix(".tmp")
        try:
            lines = []  # PM101 설정은 수증기 전용 CSV로 분리
            lines.append(",".join(["냉각설정", *(str(value) for value in self.pattern_data["cooling_settings"])]) )
            zones = self.pattern_data["zones"]
            settings = self.pattern_data["settings"]
            selections = self.pattern_data["selections"]
            for zone_name in ZONE_KEYS:
                lines.append(f"[{zone_name}구간]")
                lines.append(CONTROL_SETTING_HEADER)
                lines.append(",".join([
                    "설정값",
                    *(
                        str(float(settings[zone_name].get(key, 0.0)))
                        for key in CONTROL_SETTING_KEYS
                    ),
                ]))
                # 구간별 1/2 시스템 선택을 독립 항목으로 저장한다.
                lines.append(",".join([
                    "시스템선택",
                    *(
                        state_text(bool(selected))
                        for selected in (selections[zone_name] or [False, False])
                    ),
                ]))
                lines.append(PATTERN_TABLE_HEADER)
                lines.append(",".join(["기본팬", *(
                    state_text(state) for state in self.pattern_data["basic_fans"][zone_name]
                )]))
                for system in range(len(SYSTEMS)):
                    for stage in range(PATTERN_STAGE_COUNT):
                        stage_data = zones[zone_name][system][stage]
                        time_sec = str(float(stage_data["time_sec"]))
                        fan_states = [
                            state_text(bool(state))
                            for state in stage_data["fans"]
                        ]
                        lines.append(
                            ",".join([
                                f"{system + 1}",
                                str(stage + 1),
                                time_sec,
                                *fan_states,
                            ])
                        )
                lines.append("")

            content = "\n".join(lines) + "\n"
            csv_write_pattern(self.pattern_file_path, content)
            self.snapshot_saved_turbulence_patterns()
            print(f"pattern save: {self.pattern_file_path}")
            return True
        except (OSError, KeyError, TypeError, ValueError) as error:
            print(f"pattern save error: {error}")
            return False

    def store_current_pattern(self, save_file: bool = False) -> None:
        """화면의 팬 상태와 유지시간을 현재 세부 구간 데이터에 반영한다."""
        if not self.pattern_buttons or not self.pattern_times:
            return

        systems = []
        for system in range(len(SYSTEMS)):
            stages = []
            for stage in range(PATTERN_STAGE_COUNT):
                try:
                    time_sec = float(self.pattern_times[system][stage].get_value())
                    if time_sec < 0:
                        raise ValueError
                except (TypeError, ValueError):
                    time_sec = 0.0
                    self.pattern_times[system][stage].set_value("0.0")
                stages.append({
                    "time_sec": time_sec,
                    "fans": [
                        button.state
                        for button in self.pattern_buttons[system][stage]
                    ],
                })
            systems.append(stages)

        pattern_key = (
            f"{self.pattern_widget_section}-{self.pattern_widget_zone}"
        )
        self.pattern_data["zones"][pattern_key] = systems
        if save_file:
            self.save_pattern_file()

    def apply_pattern_to_widgets(self, section: int, zone: int) -> None:
        """선택 구간의 저장 패턴과 유지시간을 화면 위젯에 표시한다."""
        if not self.pattern_buttons or not self.pattern_times:
            return

        zone_pattern = self.pattern_data["zones"][f"{section}-{zone}"]
        for system in range(len(SYSTEMS)):
            for stage in range(PATTERN_STAGE_COUNT):
                stage_data = zone_pattern[system][stage]
                self.pattern_times[system][stage].set_value(stage_data["time_sec"])
                for index, button in enumerate(self.pattern_buttons[system][stage]):
                    state = bool(stage_data["fans"][index])
                    is_heater, fan_no = FAN_LAYOUT[index]
                    button.set_state(state)
                    button.set_text(
                        fan_button_text(
                            system + 1,
                            fan_no,
                            is_heater,
                            state,
                        )
                    )
        self.pattern_widget_section = section
        self.pattern_widget_zone = zone

    def click_pattern_fan(
        self,
        button: GradientButton,
        system: int,
        fan_no: int,
        heater: bool,
        state: bool,
    ) -> None:
        """패턴 편집 화면의 FAN 버튼 문구를 바꾼다."""
        button.set_text(
            fan_button_text(system, fan_no, heater, state)
        )

    # PLC 상태 읽기 -----------------------------------------------------
    def start_plc_heartbeat(self) -> None:
        """메인 PLC Open이 성공한 뒤에만 M100/M200 하트비트를 시작한다."""
        if not ENABLE_PLC or getattr(self, "_closing", False):
            return
        # 별도 하트비트 COM 스레드는 메인 PLC보다 먼저 연결하거나,
        # 초기 PBIT/연결확인/Open 실패 중에 연결하면 안 된다.
        if not getattr(self, "_plc_ever_connected", False):
            return
        plc = getattr(self, "plc_controller", None)
        if plc is None or not getattr(plc, "is_connected", False):
            return
        if self._plc_heartbeat is None:
            self._plc_heartbeat = PLCHeartbeat(PLC_LOGICAL_STATION_NUMBER)
            # 운영 환경은 한 번만 시도한다. 단순 시험용 객체도 받는다.
            if hasattr(self._plc_heartbeat, "retry_on_failure"):
                self._plc_heartbeat.retry_on_failure = False
            self._plc_heartbeat.start()

    def start_status_polling(self) -> None:
        """독립 COM 연결로 읽고 UI는 완료된 스냅샷만 반영한다."""
        if self._status_worker is not None and self._status_worker.is_alive():
            return
        self.start_plc_heartbeat()
        self._status_worker_stop.clear()
        self._turbulence_status_received = False
        self._plc_runtime_connected = True
        self._last_plc_status_at = time.monotonic()
        self._last_plc_status_error = ""
        self._status_worker = threading.Thread(target=self._read_status_worker,
                                               name="PLC-Status", daemon=True)
        self._status_worker.start()
        self.poll_device_status()

    def _read_status_worker(self) -> None:
        """PLC 상태 읽기 작업 스레드(자체 COM 연결).

        100/200/500ms 그룹별로 상태를 읽어 캐시에 넣고 UI로 보내며, 1초마다 CBIT 센서 판정을 갱신한다.
        PBIT/IBIT 중에는 CBIT 판정을 하지 않는다. 연결 실패 시 자동 재연결하지 않는다.
        """
        pythoncom.CoInitialize()
        plc = None
        settings = None
        last_error = None
        periods = {"fast": STATUS_REFRESH_MS / 1000.0,
                   "medium": STATUS_MEDIUM_REFRESH_MS / 1000.0,
                   "slow": STATUS_SLOW_REFRESH_MS / 1000.0}
        due_at = {group: 0.0 for group in periods}
        next_cbit_check_at = 0.0
        # CBIT는 100ms 파워미터와 500ms 온도 상태 샘플을 재사용한다.
        # PLC가 끊겼다 다시 시작돼도 이전 샘플이 최신처럼 보이면 안 된다.
        cbit_group_updated_at: dict[str, float | None] = {"fast": None, "slow": None}
        # IBIT 뒤에는 진단이 끝난 *이후* 미터 스냅샷과 온도 스냅샷이
        # 모두 새로 갱신돼야 CBIT를 재개한다.
        post_ibit_fresh = {"fast": False, "slow": False}
        last_cbit_resume_generation = getattr(
            self.plc_controller, "_cbit_resume_generation", 0)
        try:
            plc = PLCController(PLC_LOGICAL_STATION_NUMBER, test_mode=not ENABLE_PLC)
            plc.log_block_changes = False
            # 상태 갱신은 별도 COM 연결과 별도 I/O 잠금을 사용한다.
            # IBIT 전수검사와 PLC 주 I/O 잠금에 대기해 3초 경고가 뜨는 것을 방지한다.
            # 다만 설정값 시험의 짧은 쓰기/복원 구간만 별도 잠금으로 조율한다.
            plc._diagnostic_snapshot_lock = (
                self.plc_controller._diagnostic_snapshot_lock
            )
            if not ENABLE_PLC:
                plc._test_devices = self.plc_controller._test_devices
                plc._lock = self.plc_controller._lock
            while not self._status_worker_stop.is_set():
                started = time.monotonic()
                try:
                    if not plc.is_connected:
                        plc.connect()
                    # IBIT의 설정값 시험은 임시값을 썼다가 반드시 복원한다.
                    # 상태 화면은 쓰기/복원 사이 값을 표시하지 않도록 조율하되,
                    # 긴 IBIT 전체 검사 시간에는 대기하지 않는다.
                    now = time.monotonic()
                    due_groups = {group for group, due in due_at.items() if now >= due}
                    if not due_groups:
                        self._status_worker_stop.wait(max(0.005, min(due_at.values()) - now))
                        continue
                    with plc._diagnostic_snapshot_lock:
                        # PBIT/IBIT 실제 실행 중에만 CBIT 1Hz 검사를 잠시 중지한다.
                        # IBIT 명령 0x01이 완료 후 유지되어도 CBIT는 계속 갱신한다.
                        # OCE 30Hz 송신은 이 결과 캐시를 사용하므로 PLC 읽기를 추가하지 않는다.
                        pbit_busy = getattr(self.plc_controller, "_pbit_test_running", None)
                        ibit_busy = getattr(self.plc_controller, "_ibit_test_running", None)
                        diagnostics_running = any(
                            event is not None and event.is_set()
                            for event in (pbit_busy, ibit_busy)
                        )
                        if settings is None:
                            settings = {"fan": plc.get_device("D3138") / VAPOR_PERCENT_PLC_SCALE,
                                        "heater1": plc.read_device_block2("D3048", 1)[0] / TEMPERATURE_PLC_SCALE,
                                        "heater2": plc.read_device_block2("D3052", 1)[0] / TEMPERATURE_PLC_SCALE,
                                        "rise_time": plc.get_device(VAPOR_RISE_TIME_DEVICE) / VAPOR_RISE_TIME_PLC_SCALE}
                        data = self.read_status_from_device(plc, raise_on_error=True,
                                                            groups=due_groups)
                        received = time.monotonic()
                        for group in due_groups:
                            due_at[group] = received + periods[group]
                            if group in cbit_group_updated_at:
                                cbit_group_updated_at[group] = received
                        # 상태 COM 호출 도중에 진단이 시작될 수 있으므로
                        # 읽은 뒤에 플래그를 *다시* 확인한다.
                        # PBIT/IBIT 중에는 CBIT 판정을 하지 않는다.
                        diagnostics_running = diagnostics_running or any(
                            event is not None and event.is_set()
                            for event in (pbit_busy, ibit_busy)
                        )
                        resume_pending = getattr(
                            self.plc_controller, "_cbit_resume_pending", None)
                        recovering = (resume_pending is not None
                                      and resume_pending.is_set())
                        generation = getattr(
                            self.plc_controller, "_cbit_resume_generation", 0)
                        if generation != last_cbit_resume_generation:
                            post_ibit_fresh = {"fast": False, "slow": False}
                            last_cbit_resume_generation = generation
                        if diagnostics_running:
                            # 진단이 반복되면 항상 *가장 최근* 시험 이후의
                            # 새 읽기 한 쌍이 필요하다.
                            post_ibit_fresh = {"fast": False, "slow": False}
                        if not diagnostics_running and recovering:
                            for group in post_ibit_fresh:
                                if group in due_groups:
                                    post_ibit_fresh[group] = True
                        if (not diagnostics_running
                                and (received >= next_cbit_check_at or recovering)
                                and (not recovering or all(post_ibit_fresh.values()))):
                            # 두 상태 그룹 모두 IBIT 이후 값이 들어왔다.
                            # 오래된 온도나 IBIT 중 잠깐 꺼진 미터 때문에
                            # FAIL을 게시하지 않는다.
                            if getattr(plc, "test_mode", False):
                                sensor_health = {key: 0 for key in CBIT_SENSOR_KEYS}
                            else:
                                sensor_health = cbit_sensor_status_from_status_cache(
                                    data, cbit_group_updated_at, now=received,
                                    stale_seconds=PLC_STATUS_STALE_SECONDS,
                                    temperature_stale_seconds=CBIT_TEMPERATURE_MAX_SAMPLE_AGE_SEC,
                                )
                            self._cbit_sensor_snapshot = (sensor_health, received)
                            next_cbit_check_at = received + CBIT_CHECK_INTERVAL_SEC
                            if recovering:
                                # OCE CBIT 일시중지를 풀기 전에 먼저 게시한다.
                                post_ibit_fresh = {"fast": False, "slow": False}
                                resume_pending.clear()
                                print("[CBIT] IBIT 종료 후 센서 상태 재확인 완료: 검사 재개",
                                      sensor_health, flush=True)
                    result = (data, settings, None, received)
                    last_error = None
                except Exception as error:
                    if str(error) != last_error:
                        print(f"PLC 상태 읽기 오류: {error}")
                        last_error = str(error)
                    result = (None, None, str(error), None)
                    # 상태 읽기 한 번 실패로 정상 온도계 두 개를 FAIL로 바꾸면 안 된다.
                    # 마지막으로 확인된 원시값은 정해진 유효시간 안에서만
                    # 유지한다.
                    # 실패가 계속되면 get_acm_cbit_sensor_state()가 FAIL을 낸다.
                    # 이 COM 객체의 연결/해제는 항상 같은 작업 스레드에서 한다.
                    try:
                        plc.disconnect()
                    except Exception:
                        pass
                try:
                    self._status_results.get_nowait()
                except Empty:
                    pass
                self._status_results.put_nowait(result)
                if result[2] is not None:
                    # 사용자 요청: 실패 후 PLC 자동 재연결 없음.
                    # 오류는 UI가 한 번 보고하도록 남기고 종료한다.
                    break
                else:
                    self._status_worker_stop.wait(
                        max(0.005, min(due_at.values()) - time.monotonic()))
        except Exception as error:
            print(f"PLC 상태 작업 오류: {error}")
            try:
                self._status_results.get_nowait()
            except Empty:
                pass
            self._status_results.put_nowait((None, None, str(error), None))
        finally:
            if plc is not None:
                try:
                    plc.disconnect()
                except Exception:
                    pass
            pythoncom.CoUninitialize()

    def set_runtime_plc_connection(self, connected: bool, error: str = "") -> None:
        """PLC 고장은 고정(latch)된다. 한 번만 경고하고 백그라운드 재연결이나 자동 종료는 없다."""
        if getattr(self, "_plc_connection_failed", False):
            return
        title = "PLC 통신 끊김"
        label = "불량 (PLC 통신 끊김)"
        description = "PLC 통신이 끊겼거나 정상 응답을 받지 못했습니다."
        heartbeat = getattr(self, "_plc_heartbeat", None)
        health = heartbeat.snapshot() if heartbeat is not None else None
        if health is not None and health.failed:
            connected = False
            error = health.message
            title = "PLC 하트비트 이상"
            label = "불량 (하트비트 이상)"
            description = "PC–PLC 하트비트 감시에서 이상이 확인되었습니다."
        elif not connected and health is not None and health.healthy:
            title = "PLC 상태 갱신 지연"
            label = "불량 (상태 갱신 지연)"
            description = "M200 하트비트는 정상이지만 장비 상태값 갱신이 지연되었습니다."
        if connected == self._plc_runtime_connected:
            if not connected and getattr(self, "_plc_fault_kind", "") != title:
                self._plc_fault_kind = title
                self.pbit_status_label.configure(text=label)
                print(f"[{title}] {error}")
            return
        self._plc_runtime_connected = connected
        if not connected and getattr(self, "_vapor_auto_enabled", False):
            self.stop_vapor_autocontrol("PLC 통신이 끊겼습니다.")
        self.update_ui_pbit(connected)
        if connected:
            self._plc_fault_kind = ""
            print("PLC 통신 복구: 정상 응답을 다시 받았습니다.")
            return
        self._plc_fault_kind = title
        self._plc_connection_failed = True
        status_stop = getattr(self, "_status_worker_stop", None)
        if status_stop is not None:
            status_stop.set()
        if heartbeat is not None and hasattr(heartbeat, "stop"):
            heartbeat.stop()
        self.pbit_status_label.configure(text=label)
        print(f"[{title}] {error}")
        if not self._vapor_recording_paused:
            self.stop_vapor_recording()
        if self._vapor_started_at is not None:
            self._vapor_elapsed_seconds += time.monotonic() - self._vapor_started_at
            self._vapor_started_at = None
            self.update_vapor_runtime_label()
        if not getattr(self, "_plc_connection_error_shown", False):
            self._plc_connection_error_shown = True
            messagebox.showerror(
                title,
                description + "\n그래프 기록이 정지됩니다." + error,
            )

    def sync_pm101_power_buttons(self) -> None:
        """PBIT/IBIT/SICD/UI에서 성공한 PLC 전원 *명령*을 파워미터 버튼에 표시한다.

        Tk 위젯은 메인 스레드에서만 건드린다. PM101 측정 통신 상태는 BIT/CBIT가 따로 판정하므로,
        ON 버튼을 시리얼 연결 정상으로 해석하면 안 된다.
        """
        revision, states = snapshot_pm101_command_states()
        if revision == getattr(self, "_pm101_ui_power_revision", -1):
            return
        buttons = getattr(self, "vapor_buttons", {})
        for name, label in (("powermeter589", "파워미터 589"),
                            ("powermeter1064", "파워미터 1064")):
            if name not in states:
                continue  # 아직 확인된 명령이 없음. 초기 UI 상태를 그대로 둔다.
            button = buttons.get(name)
            if button is None:
                continue
            enabled = states[name]
            button.set_state(enabled)
            button.set_text(f"{label} {state_text(enabled)}")
        self._pm101_ui_power_revision = revision

    def poll_device_status(self) -> None:
        """완료된 읽기 결과와 응답 지연을 UI에 반영한다."""
        if not self.running:
            return
        # PBIT 확인과 IBIT는 메인 PLC/상태 폴링 시작 전을 포함해
        # 다른 스레드에서 전원 명령을 쓸 수 있다.
        self.sync_pm101_power_buttons()
        try:
            data, settings, error, received_at = self._status_results.get_nowait()
        except Empty:
            data, settings, error, received_at = None, None, None, None
        now = time.monotonic()
        if error is not None:
            # 한 번의 순간 읽기 오류는 바로 연결 끊김으로 판정하지 않는다.
            # 마지막 정상 상태가 3초 넘게 갱신되지 않을 때 아래에서 판정한다.
            self._last_plc_status_error = error
        elif data is not None and now - received_at <= PLC_STATUS_STALE_SECONDS:
            self._last_plc_status_at = received_at
            self._turbulence_status_received = True
            self._last_plc_status_error = ""
            self.set_runtime_plc_connection(True)
            if not self._vapor_settings_loaded:
                initial = [(self.vapor_fan_speed_entry, settings["fan"]),
                           (self.vapor_heater_entries[1], settings["heater1"]),
                           (self.vapor_heater_entries[2], settings["heater2"])]
                if "rise_time" in settings:
                    initial.append((self.vapor_rise_time_entry, f'{settings["rise_time"]:g}'))
                initial.extend((entry, data[f"fog{no}_input_current"])
                               for no, entry in self.vapor_fog_current_boxes.items())
                for entry, value in initial:
                    if (entry not in self._vapor_dirty_entries
                            and not (getattr(self, "_oce_vapor_static_hold", False)
                                     and (entry is self.vapor_fan_speed_entry
                                          or entry in self.vapor_fog_current_boxes.values()))):
                        entry.set_value(value)
                self._vapor_settings_loaded = True
            # 센서/CBIT/ACM 캐시 갱신은 기존 취득 주기를 유지한다.
            # 비용이 큰, 대부분 정적인 Tk 글자/라벨 갱신만 500ms로 제한한다.
            # PM101/투과율은 여전히 100ms마다 다시 그린다.
            refresh_slow = now >= getattr(self, '_next_slow_ui_refresh', 0.0)
            if refresh_slow:
                self._next_slow_ui_refresh = now + 0.5
            self.update_status_ui(data, refresh_slow=refresh_slow)
        if (self._last_plc_status_at is not None
                and now - self._last_plc_status_at > PLC_STATUS_STALE_SECONDS):
            detail = "PLC 상태 응답이 3초 이상 갱신되지 않았습니다."
            if self._last_plc_status_error:
                detail += "\n최근 오류: " + self._last_plc_status_error
            self.set_runtime_plc_connection(False, detail)
        heartbeat = getattr(self, "_plc_heartbeat", None)
        if heartbeat is not None:
            health = heartbeat.snapshot(now)
            if health.failed:
                self.set_runtime_plc_connection(False, health.message)
        if self.running:
            self._status_poll_job = self.after(STATUS_REFRESH_MS, self.poll_device_status)

    def read_temperature(self, device: str) -> float:
        """PLC의 10배 스케일 1워드 온도를 PC의 ℃ 값으로 읽는다."""
        (plc_value,) = self.plc_controller.read_device_block2(device, 1)
        return round(
            plc_value / TEMPERATURE_PLC_SCALE,
            1,
        )

    def write_temperature(
        self,
        device: str,
        value: str | float,
    ) -> int:
        """PC의 ℃ 값을 10배 스케일 1워드로 변환해 PLC에 쓴다."""
        plc_value = round(float(value) * TEMPERATURE_PLC_SCALE)
        self.plc_controller.set_device(device, plc_value)
        return plc_value

    def write_heater_temperature_setpoint(
        self,
        system: int,
        value: str | float,
    ) -> bool:
        """화면의 히터 온도 설정값을 10배 스케일 1워드로 쓴다."""
        if system == 1:
            device = "D3040"  # HEATER A 설정 온도 SV
        elif system == 2:
            device = "D3044"  # HEATER B 설정 온도 SV
        else:
            raise ValueError(f"알 수 없는 히터 시스템: {system}")

        try:
            plc_value = self.write_temperature(device, value)
        except (PLCError, ValueError, OverflowError) as error:
            messagebox.showerror("PLC 쓰기 오류", str(error))
            return False

        print(
            f"히터 {system} 온도 설정: "
            f"{device}={float(value):g}℃ -> PLC WORD {plc_value}"
        )
        return True

    def write_cooling_temperature_setpoint(
        self,
        value: str | float,
    ) -> bool:
        """SMC 칠러 설정값을 D3140에 10배 스케일 1워드로 쓴다."""
        try:
            plc_value = self.write_temperature("D3140", value)
        except (PLCError, ValueError, OverflowError) as error:
            messagebox.showerror("PLC 쓰기 오류", str(error))
            return False

        print(
            f"SMC 칠러 온도 설정: D3140={float(value):g}℃ "
            f"-> PLC WORD {plc_value}"
        )
        return True

    def write_airflow_setpoint(
        self,
        device: str,
        value: str | float,
    ) -> bool:
        """풍량 0~100%를 PLC용 DINT 0~1000으로 변환해 쓴다."""
        try:
            percent = float(value)
            if not 0.0 <= percent <= 100.0:
                raise ValueError(
                    "H.wind/C.wind 설정값은 0~100%로 입력하세요."
                )
            plc_value = round(percent * AIRFLOW_PLC_SCALE)
            self.plc_controller.write_int32(device, plc_value)
        except (PLCError, ValueError, OverflowError) as error:
            messagebox.showerror("PLC 쓰기 오류", str(error))
            return False

        print(
            f"풍량 설정: {device}="
            f"{percent:g}% -> PLC WORD {plc_value}"
        )
        return True

    def write_recalled_setpoints_to_plc(self) -> bool:
        """RECALL로 불러온 1·2 히터쿨러 설정값 전체를 PLC에 쓴다."""
        try:
            values = {
                key: float(self.textboxes[key].get_value())
                for key in CONTROL_SETTING_KEYS
            }
        except KeyError as error:
            messagebox.showerror(
                "Recall 오류",
                f"설정 입력칸을 찾을 수 없습니다: {error.args[0]}",
            )
            return False
        except (TypeError, ValueError):
            messagebox.showerror(
                "Recall 오류",
                "불러온 설정값을 숫자로 변환할 수 없습니다.",
            )
            return False

        invalid_airflow_keys = [
            key
            for key in AIRFLOW_SETPOINT_DEVICES
            if not 0.0 <= values[key] <= 100.0
        ]
        if invalid_airflow_keys:
            messagebox.showerror(
                "Recall 오류",
                "불러온 H.wind/C.wind 설정값은 "
                "0~100% 범위여야 합니다.",
            )
            return False

        if not self.write_heater_temperature_setpoint(
            1,
            values["system1_heating_set"],
        ):
            return False
        if not self.write_cooling_temperature_setpoint(
            values["system1_cooling_set"]
        ):
            return False
        if not self.write_heater_temperature_setpoint(
            2,
            values["system2_heating_set"],
        ):
            return False

        for key, device in AIRFLOW_SETPOINT_DEVICES.items():
            if not self.write_airflow_setpoint(device, values[key]):
                return False

        print("RECALL 설정값 19개 PLC 기록 완료")
        return True

    def read_status_from_device(self, controller=None, *, raise_on_error=False,
                                groups=None) -> dict[str, object]:
        """100/200/500ms 주기 읽기를 하나의 일관된 상태 캐시로 합친다.

        groups=None이면 개별 호출·초기 읽기·진단용으로 기존처럼 전체를 읽는다.
        백그라운드 폴링 중에는 Tk 스레드에서 호출하지 않는다.
        """
        plc = controller or self.plc_controller
        requested = frozenset(("fast", "medium", "slow") if groups is None else groups)
        if not requested <= {"fast", "medium", "slow"}:
            raise ValueError(f"Unknown PLC status group: {requested}")
        if plc.is_connected:
            values = self._last_plc_values.copy()
            try:
                if "fast" in requested:
                    # 100ms PLC 상태 읽기. PM101 시리얼 값은 이미 mW 단위다.
                    # 새롭고 유효한 샘플만 스케일된 DINT 정수로 PLC에 쓴다:
                    # 0.132 mW -> 132 를 D3060/D3061에 (589nm)
                    # 1.234 mW -> 1234 를 D3062/D3063에 (1064nm)
                    # 오래됐거나 OFF인 샘플, 실수(REAL) 값은 쓰지 않는다.
                    serial_manager = getattr(self, "pm101_manager", None)
                    last_written = getattr(self, "_pm101_plc_written_at", None)
                    if last_written is None:
                        last_written = {}
                        self._pm101_plc_written_at = last_written
                    meter_raw = {}
                    for laser_name, device in VAPOR_LASER_MEASUREMENT_DEVICES.items():
                        if serial_manager is not None and serial_manager.is_configured(laser_name):
                            sample = serial_manager.snapshot(laser_name)
                            mw = sample.get("mw")
                            meter_raw[laser_name] = mw if mw is not None else 0.0
                            measured_at = sample.get("updated")
                            if (sample.get("enabled", mw is not None)
                                    and measured_at is not None and mw is not None
                                    and last_written.get(laser_name) != measured_at):
                                plc_value = pm101_mw_to_plc_dint(mw)
                                plc.write_int32(device, plc_value)
                                last_written[laser_name] = measured_at
                        elif serial_manager is not None:
                            # COM 포트 없음: 추측값을 PLC에 쓰지 않는다.
                            meter_raw[laser_name] = 0.0
                        else:
                            # 예전 시험 환경: 시리얼 관리자가 주어지지 않음.
                            meter_raw[laser_name] = plc.read_int32(device)
                    values.update({
                        f"vapor_{laser_name}_measurement": value
                        for laser_name, value in meter_raw.items()
                    })
                    values["_cbit_power_meter_raw"] = (
                        meter_raw["laser589"], meter_raw["laser1064"]
                    )
                    # CBIT는 *TST?를 보내지 않는다. ON: 최신 시리얼 측정값,
                    # OFF: 마지막 PBIT/IBIT 결과. 새 시리얼/PLC 입출력 없음.
                    values["_cbit_power_meter_health"] = tuple(
                        bool(serial_manager.cbit_healthy(name))
                        if serial_manager is not None and serial_manager.is_configured(name)
                        else False
                        for name in ("laser589", "laser1064")
                    )

                if "medium" in requested:
                    values.update({
                        f"heater{system}_running": bool(plc.get_device(device))
                        for system, device in HEATER_RUN_STATUS_DEVICES.items()
                    })
                    values["chiller_running"] = bool(plc.get_device(CHILLER_RUN_STATUS_DEVICE))
                    # D3200~D3205: FOG 3개 DINT를 하나의 블록으로 읽는다.
                    # 구형 PLC 테스트 더블은 기존 read_int32 호출로 호환한다.
                    if hasattr(plc, "read_int32_block"):
                        fog_inputs = plc.read_int32_block("D3200", 3)
                    else:
                        fog_inputs = [plc.read_int32(device)
                                      for device in ("D3200", "D3202", "D3204")]
                    for number, raw in enumerate(fog_inputs, start=1):
                        values[f"fog{number}_input_current"] = round(
                            raw / VAPOR_PERCENT_PLC_SCALE, 1)

                if "slow" in requested:
                    def temperature(device):
                        return round(plc.read_device_block2(device, 1)[0]
                                     / TEMPERATURE_PLC_SCALE, 1)
                    values["heater1_current"] = temperature("D3042")
                    values["heater2_current"] = temperature("D3046")
                    # 히터 PID 출력률: PLC 원시값은 10배 스케일.
                    # 예) D3090=1000 -> 100.0%, D3092=385 -> 38.5%.
                    values["heater1_output_percent"] = round(
                        plc.read_device_block2("D3090", 1)[0] / 10.0, 1)
                    values["heater2_output_percent"] = round(
                        plc.read_device_block2("D3092", 1)[0] / 10.0, 1)
                    values["chiller_current"] = temperature("D3142")
                    for number, device in VAPOR_HEATER_CURRENT_DEVICES.items():
                        values[f"vapor_heater{number}_current"] = temperature(device)
                    vapor_temp_raw = plc.read_device_block2(
                        VAPOR_SPACE_TEMPERATURE_DEVICE, 1
                    )[0]
                    values["vapor_space_current"] = round(
                        vapor_temp_raw / TEMPERATURE_PLC_SCALE, 1
                    )
                    values["_cbit_vapor_temperature_raw"] = vapor_temp_raw
                    # H FAN 8개 = D3020~D3035(16워드)
                    # C FAN 8개 + 수증기 FAN1 = D3120~D3137(18워드)
                    # 각 팬의 하위/상위 WORD 조립과 부호는 PLCController가 처리한다.
                    for prefix, start_address, count, fan_order in (
                        ("hfan", 3020, 8, (0, 1, 3, 2, 5, 4, 6, 7)),
                        ("cfan", 3120, 9, (1, 0, 3, 2, 4, 5, 6, 7))
                    ):
                        if hasattr(plc, "read_int32_block"):
                            rpms = plc.read_int32_block(f"D{start_address}", count)
                        else:
                            rpms = [plc.read_int32(f"D{start_address + idx * 2}")
                                    for idx in range(count)]
                        for system in SYSTEMS:
                            for fan in range(1, 5):
                                idx = (system - 1) * 4 + fan - 1
                                values[f"{prefix}_{system}_{fan}"] = rpms[fan_order[idx]]
                        if prefix == "cfan":
                            values["vapor_fan1_rpm_current"] = rpms[8]
                    space_words = plc.read_device_block2(
                        SPACE_TEMPERATURE_START_DEVICE, SPACE_TEMPERATURE_COUNT)
                    values["_cbit_chamber_temperature_raw"] = tuple(space_words)
                    for system in SYSTEMS:
                        for number in range(1, 5):
                            values[f"space_{system}_{number}"] = round(
                                space_words[(system - 1) * 4 + number - 1]
                                / TEMPERATURE_PLC_SCALE, 1)
            except PLCError as error:
                if not self._plc_read_error_reported:
                    print(f"PLC 상태 읽기 오류: {error}")
                    self._plc_read_error_reported = True
                if raise_on_error:
                    raise
            else:
                # 한 그룹 읽기가 실패하면 반쯤 갱신된 스냅샷을 내보내지 않는다.
                self._last_plc_values = values
                self._plc_read_error_reported = False
        values = self._last_plc_values.copy()
        return {
            "system1": {"heating": values["heater1_current"],
                        "cooling": values["chiller_current"]},
            "system2": {"heating": values["heater2_current"]},
            **values,
        }

    def effective_vapor_transmittance(self, live_percent: float) -> float:
        """외부 발사 STATIC 중에만 마지막 측정 투과율을 유지해 보여준다. DYNAMIC/READY는 실시간 값."""
        if self._oce_aerosol_held_percent is not None:
            return self._oce_aerosol_held_percent
        return live_percent

    def update_status_ui(self, data: dict[str, object], *, refresh_slow: bool = True) -> None:
        """상태 화면 갱신: 파워미터는 100ms, 온도/RPM 등 느린 위젯은 500ms."""
        self.update_operation_indicators()

        measurement_key = (
            f"vapor_{self.selected_vapor_laser}_measurement"
        )
        measurement = data.get(measurement_key, 0)
        transmittance = self.effective_vapor_transmittance(
            self.calculate_vapor_transmittance(measurement)
        )
        self._acm_transmittance_percent = transmittance
        for laser in VAPOR_LASER_DEVICES:
            current = data.get(f"vapor_{laser}_measurement", 0)
            serial_manager = getattr(self, "pm101_manager", None)
            if serial_manager is not None and serial_manager.is_configured(laser):
                sample = serial_manager.snapshot(laser)["mw"]
                self.vapor_powermeter_current_boxes[laser].set_value(
                    f"{sample:.3f}" if sample is not None else "--"
                )
            else:
                # D3060/D3062는 PLC 원시값이지 PM101 mW가 아니다. 시리얼 COM 포트가
                # 설정되지 않았으면 mW로 표시하지 않는다.
                self.vapor_powermeter_current_boxes[laser].set_value("--")
            has_serial = serial_manager is not None and serial_manager.is_configured(laser)
            percent = transmittance if laser == self.selected_vapor_laser else self.calculate_vapor_transmittance(current, laser)
            # 마지막 피드백 퍼센트는 STATIC 진입 때만 캡처한다.
            # PM101 포트를 잠시 쓸 수 없어도 계속 보여준다.
            # 일반 실시간 표시는 여전히 시리얼 데이터가 필요하다.
            held_selected = (laser == self.selected_vapor_laser
                             and getattr(self, "_oce_aerosol_held_percent", None) is not None)
            self.vapor_transmittance_current_boxes[laser].set_value(
                percent if (has_serial or held_selected) else "--")
        # 상태값 갱신과 별개로 목표/기준 입력의 INFO도 새로고침한다.
        if hasattr(self, "vapor_control_info_label"):
            self.refresh_vapor_control_info()
        if not refresh_slow:
            return
        self.vapor_space_current_box.set_value(
            data["vapor_space_current"]
        )

        for system in SYSTEMS:
            system_data = data.get(f"system{system}", {})
            if not isinstance(system_data, dict):
                continue
            for field in STATUS_FIELDS:
                textbox_name = f"system{system}_{field}_current"
                if textbox_name not in self.textboxes:
                    continue
                value = system_data.get(field, 0)
                self.textboxes[textbox_name].set_value(value)
            percent_box = self.textboxes.get(
                f"system{system}_heating_output_percent_current"
            )
            if percent_box is not None:
                percent_value = data.get(f"heater{system}_output_percent", 0)
                percent_box.set_value(f"{float(percent_value):.1f}%")

        for system in SYSTEMS:
            for sensor_no in range(1, 5):
                textbox_name = (
                    f"system{system}_space{sensor_no}_current"
                )
                current_box = self.textboxes.get(textbox_name)
                if current_box is not None:
                    source_system, source_slot = turbulence_space_display_source(
                        system, sensor_no
                    )
                    current_box.set_value(
                        data[f"space_{source_system}_{source_slot}"]
                    )

        for heater_no, current_box in getattr(
            self,
            "vapor_heater_current_boxes",
            {},
        ).items():
            current_box.set_value(
                data[f"vapor_heater{heater_no}_current"]
            )

        self.vapor_fan1_current_box.set_value(
            data["vapor_fan1_rpm_current"]
        )

        for is_heater, prefix in ((True, "hfan"), (False, "cfan")):
            for system in SYSTEMS:
                for fan_no in range(1, 5):
                    key = f"{prefix}_{system}_{fan_no}"
                    label = self.fan_rpm_labels[(system, is_heater, fan_no)]
                    text = str(data[key])
                    if getattr(label, "_last_rpm_text", None) != text:
                        label.configure(text=text)
                        label._last_rpm_text = text

    def start_system(self) -> None:
        """난류 운전 START(선택된 시스템의 히터·칠러 운전과 FAN 시작). 비상정지 중이면 무시."""
        if getattr(self, "_oce_emergency_stop_active", False):
            self.sync_system_running_state()
            return
        if self.cooling_mode_is_active():
            self.stop_cooling_mode()
            if self.cooling_mode_is_active():
                return
        if self.system_running:
            return

        selected_systems = {
            system
            for system, button in zip(SYSTEMS, self.system_select_buttons)
            if button.state
        }
        if not selected_systems:
            messagebox.showwarning("확인", "가동할 시스템을 선택하세요.")
            return

        if any(self.circulation_active[system] and not self.has_runnable_pattern(
            system, self.current_pattern_key()
        ) for system in selected_systems):
            messagebox.showwarning("확인", "순환 패턴에 0초보다 큰 유지시간을 설정하세요.")
            return

        if not self.write_recalled_setpoints_to_plc():
            return

        # 공용 칠러 RUN -> 선택 히터 RUN 순서 (전원 ON/OFF 미사용).
        if not self.set_system_operation(True):
            operation_stopped = self.set_system_operation(False)
            self.running_systems = set()
            self.system_running = not operation_stopped
            self.sync_system_running_state()
            self.update_operation_indicators()
            return

        started_systems: set[int] = set()
        for system in sorted(selected_systems):
            if self.set_system_heater(system, True):
                started_systems.add(system)
                continue

            rollback_failed: set[int] = set()
            for started_system in sorted(started_systems | {system}):
                if not self.set_system_heater(started_system, False):
                    rollback_failed.add(started_system)
            operation_stopped = self.set_system_operation(False)
            self.running_systems = rollback_failed
            self.system_running = bool(rollback_failed) or not operation_stopped
            self.sync_system_running_state()
            self.update_operation_indicators()
            return

        self.running_systems = started_systems
        self.system_running = True
        for system in sorted(started_systems):
            if not self.start_system_fans(system):
                self.stop_system()
                return
        self.sync_system_running_state()
        self.update_operation_indicators()

    def stop_system(self) -> None:
        """난류 운전 STOP(순환 취소, 히터·칠러·FAN 정지). 튜닝 중이면 튜닝을 정지한다."""
        if getattr(self, "_heater_tune_active", False):
            self._heater_tune_stop(reason="난류 STOP 버튼")
            return
        if self.cooling_mode_is_active():
            self.stop_cooling_mode()
        for system in SYSTEMS:
            self.cancel_circulation_job(system)
        stop_targets = self.running_systems | {
            system for system, button in zip(SYSTEMS, self.system_select_buttons)
            if button.state
        }
        fan_failures = {
            system for system in sorted(stop_targets)
            if not self.stop_system_fans(system)
        }
        failed_systems = {
            system
            for system in sorted(stop_targets)
            if not self.set_system_heater(system, False)
        }
        # 칠러 STOP만 전송하고, 사용하지 않는 전원 ON/OFF 명령은 보내지 않는다.
        operation_stopped = self.set_system_operation(False)
        self.running_systems = failed_systems | fan_failures
        self.system_running = bool(self.running_systems) or not operation_stopped
        self.sync_system_running_state()
        self.update_operation_indicators()

    def on_close(self) -> None:
        """창 닫기(X): 모든 출력 OFF 후 PLC 연결을 끊고 종료한다. OFF 실패 시 경고 후 다시 X를 누르면 닫힌다."""
        if getattr(self, "_heater_tune_active", False):
            self._heater_tune_active = False
            self._heater_tune_session += 1
            self._heater_tune_cancel_jobs()
            self._heater_tune_progress_popup(False)
        if self._closing:
            # 실패한 OFF 시도는 재시도하지 않는다. 사용자가 경고를 본 뒤
            # X를 두 번째로 누르면 UI를 명시적으로 닫는다.
            if getattr(self, "_shutdown_failed", False):
                heartbeat = getattr(self, "_plc_heartbeat", None)
                if heartbeat is not None:
                    heartbeat.stop()
                self.destroy()
            return
        if self.system_running:
            if not messagebox.askyesno("종료 확인", "난류 시스템이 가동 중입니다. 종료할까요?"):
                return
        # X 종료도 OCE 0x05/PowerDown과 동일한 전체 OFF 출력을 처리한다.
        # 현재 선택 여부/운전 여부와 무관하게 레이저, FOG, 열선, 밸브,
        # 파워미터, 히터, FAN 및 공용 칠러 RUN STOP 명령을 전송한다.
        # PLC SetDevice/Close는 Tk가 아닌 기존 COM 소유 스레드에서 실행한다.
        from acm_side import ACM_OFF_M_ADDRESSES
        off_devices = ACM_OFF_M_ADDRESSES
        # 설정 저장 오류로 인해 필수 OFF 명령이 건너뛰어지지 않도록 한다.
        for description, save_action in (
            ("구간 설정", self.store_current_zone_settings),
            ("난류 패턴", lambda: self.store_current_pattern(save_file=True)),
            ("히터 PID 설정", getattr(self, "save_heater_pid_settings", lambda: True)),
            ("파워미터 기준값", self.save_vapor_reference_settings),
        ):
            try:
                save_action()
            except Exception as error:
                print(f"[종료] {description} 저장 실패 (전체 OFF는 계속): {error}", flush=True)
        self._cancel_vapor_start_and_purge()
        stop_auto = getattr(self, "stop_vapor_autocontrol", None)
        if callable(stop_auto):
            stop_auto()
        self._closing = True
        pm101_manager = getattr(self, "pm101_manager", None)
        if pm101_manager is not None:
            pm101_manager.stop()
        self.running = False
        runtime = getattr(self, "_async_actions", None)
        if runtime is not None:
            runtime.close()
        refresh = getattr(self, "_graph_refresh", None)
        if refresh is not None:
            refresh.close()
        files = getattr(self, "_background_files", None)
        if files is not None:
            files.close()
        self.plc_controller._emergency_command_inhibit.set()
        self.plc_controller._diagnostic_cancel.set()
        if self._central_overlay_watch_job is not None:
            self.after_cancel(self._central_overlay_watch_job)
            self._central_overlay_watch_job = None
        if self._central_overlay_job is not None:
            self.after_cancel(self._central_overlay_job)
            self._central_overlay_job = None
        if self._central_overlay is not None:
            self._central_overlay.destroy()
            self._central_overlay = None
        self._status_worker_stop.set()
        for job in (
            self._clock_job,
            self._vapor_runtime_job,
            self._vapor_measurement_job,
            self._status_poll_job,
            getattr(self, "_acm_start_poll_job", None),
            self._acm_command_job,
            self._plc_connect_poll_job,
            getattr(self, "_plc_open_poll_job", None),
            self._cooling_mode_job,
            self._vapor_reference_save_job,
        ):
            if job is None:
                continue
            try:
                self.after_cancel(job)
            except tk.TclError:
                pass
        for system in SYSTEMS:
            self.cancel_circulation_job(system)
        self._acm_stop_event.set()

        # 진행 팝업 없이 기존 창에서 메시지 처리를 계속한다.
        # 종료 중 장비 버튼 재입력은 막고 창 닫기는 실패 시 재시도로 사용한다.
        self._disable_shutdown_controls(self)
        self._shutdown_off_devices = tuple(dict.fromkeys(off_devices))
        if not getattr(self, "_plc_ever_connected", True):
            # 시작 시 Open이 한 번도 성공하지 않음: 정지할 운전 출력이 없다.
            # 여기서 PLC Open을 시도하면 오류/재시도 무한 반복이 생겼다.
            print("[종료] PLC 초기 연결 실패: 연결/전체 OFF 재시도 생략", flush=True)
            heartbeat = getattr(self, "_plc_heartbeat", None)
            if heartbeat is not None:
                heartbeat.stop()
            self.destroy()
            return
        self._retry_shutdown()

    def _disable_shutdown_controls(self, widget) -> None:
        """종료 중 모든 하위 위젯을 비활성화한다."""
        for child in widget.winfo_children():
            self._disable_shutdown_controls(child)
            try:
                child.configure(state="disabled")
            except tk.TclError:
                pass  # Frame/Label 등 state 옵션이 없는 위젯.

    def _retry_shutdown(self) -> None:
        """이전 PLC 스레드 정리가 끝나면 종료 작업(출력 OFF)을 다시 등록한다."""
        # 이전 COM 소유 스레드가 정리 중이면 UI를 막지 않고 다시 확인한다.
        owner = self.plc_controller._owner_thread
        if (self._shutdown_future is not None and owner is not None
                and owner.is_alive()):
            self.after(100, self._retry_shutdown)
            return
        self._shutdown_disconnect_at = None
        self._shutdown_future = self.plc_controller.shutdown_async(
            self._shutdown_off_devices,
            allow_connect=not getattr(self, "_plc_connection_failed", False),
        )
        self.after(100, self._poll_shutdown)

    def _poll_shutdown(self) -> None:
        """종료 작업 완료를 100ms마다 확인하고, 끝나면 창을 닫는다."""
        future = self._shutdown_future
        if future.done():
            try:
                future.result()
            except Exception as error:
                # 경고는 한 번만. 재연결이나 자동 종료 재시도 없음.
                # 출력 상태가 불확실해도 UI를 닫을지는 사용자가 결정한다.
                self._shutdown_failed = True
                messagebox.showerror(
                    "종료 오류",
                    f"장비 정지 명령을 완료하지 못했습니다.\n{error}\n\n"
                    "장치가 켜져 있을 수 있습니다. 실제 장비 상태를 확인하세요.\n",
                    parent=self,
                )
                return
            files = getattr(self, "_background_files", None)
            if files is not None and files.pending:
                self.after(100, self._poll_shutdown)
                return
            heartbeat = getattr(self, "_plc_heartbeat", None)
            if heartbeat is not None:
                heartbeat.stop()
            self.destroy()
            return
        phase = self.plc_controller.shutdown_phase
        if phase == "disconnect" and self.plc_controller.shutdown_outputs_stopped.is_set():
            now = time.monotonic()
            if self._shutdown_disconnect_at is None:
                self._shutdown_disconnect_at = now
            elif (now - self._shutdown_disconnect_at >= 3.0
                  and not (getattr(self, "_background_files", None) is not None
                           and self._background_files.pending)):
                # 정지 명령 성공 후 Close만 지연될 때 창은 더 기다리지 않는다.
                # COM 객체는 전용 daemon 소유 스레드에만 남아 있다.
                message = "[종료] Close 대기 3초 초과: UI 종료 (정지 명령 완료)"
                print(message, flush=True)
                heartbeat = getattr(self, "_plc_heartbeat", None)
                if heartbeat is not None:
                    heartbeat.stop()
                self.destroy()
                return
        self.after(100, self._poll_shutdown)


if __name__ == "__main__":

    app = EquipmentUI()
    app.mainloop()
