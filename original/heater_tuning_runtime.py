"""히터 PID 설정 저장·PLC 적용, 히터 오토튜닝 명령, 튜닝 중 난류패턴 운전.

PID의 PLC 표현: P는 x10, I/D는 x1, 모두 signed DINT32(하위 워드 먼저).
PLC 데이터 형식은 실제 래더 프로그램과 대조해 확인해야 한다.

PLC 주소: 튜닝 시작 M1805/M1825, 정지 M1815/M1835, PID 적용 M132/M142,
튜닝 진행 중 M130/M131, 게인 D3310~D3315(히터1) / D4310~D4315(히터2).
"""
from __future__ import annotations

import csv
import io
import json
from decimal import Decimal, InvalidOperation
import sys
import time
import tkinter as tk
from pathlib import Path
from tkinter import messagebox

HEATER_PID_START = {1: "M1805", 2: "M1825"}
HEATER_PID_STOP = {1: "M1815", 2: "M1835"}
HEATER_PID_APPLY = {1: "M132", 2: "M142"}
HEATER_PID_BUSY = {1: "M130", 2: "M131"}
HEATER_PID_GAIN = {
    1: {"P": "D3310", "I": "D3312", "D": "D3314"},
    2: {"P": "D4310", "I": "D4312", "D": "D4314"},
}
HEATER_PID_ENCODING = "DINT32_P10_ID1"
HEATER_TUNE_START_ACK_TIMEOUT_SEC = 18.0
HEATER_TUNE_POLL_MS = 500


def pid_scaled_int(gain: str, value: str | float | int) -> int:
    """화면에 표시된 PID 숫자를 검사하고 PLC용 DINT 정수로 바꾼다.

    P: 109.2 -> 1092, I: 114 -> 114, D: 19 -> 19.
    소수 둘째 자리 이상의 P 값이나 소수가 있는 I/D 값은 정확히 표현할 수 없으므로 거부한다.
    """
    if gain not in ("P", "I", "D"):
        raise ValueError(f"알 수 없는 PID 항목: {gain}")
    try:
        number = Decimal(str(value).strip())
    except (InvalidOperation, ValueError) as error:
        raise ValueError(f"PID {gain} 값이 숫자가 아닙니다: {value}") from error
    if not number.is_finite() or number < 0:
        raise ValueError("PID 값은 0 이상의 유한한 숫자여야 합니다.")
    scaled = number * (10 if gain == "P" else 1)
    if scaled != scaled.to_integral_value():
        if gain == "P":
            raise ValueError("P 값은 소수점 첫째 자리까지만 입력할 수 있습니다.")
        raise ValueError(f"{gain} 값은 정수로 입력해야 합니다 (스케일링 없음).")
    integer = int(scaled)
    if integer > 2147483647:
        raise ValueError("PID DINT32 범위를 초과합니다.")
    return integer


def pid_dint_words(gain: str, value: str | float | int) -> tuple[int, int]:
    """스케일된 32비트 PID 정수를 미쓰비시 signed 하위/상위 워드 쌍으로 바꾼다."""
    integer = pid_scaled_int(gain, value)
    low, high = integer & 0xFFFF, (integer >> 16) & 0xFFFF
    return (low - 65536 if low >= 32768 else low,
            high - 65536 if high >= 32768 else high)


def read_pid_dat(path: Path, systems=(1, 2), keys=()):
    """(구버전) 사람이 읽을 수 있는 UTF-8 CSV 형식 .dat에서 히터 PID를 읽는다. 파일이나 칸이 없으면 빈칸으로 둔다.

    참고: 현재 메인 프로그램은 settings_store.read_pid_dat(통합 CSV)를 쓴다.
    """
    data = {str(h): {key: {g: "" for g in "PID"} for key in keys} for h in systems}
    if not path.exists():
        return data
    rows = list(csv.reader(io.StringIO(path.read_text(encoding="utf-8-sig"))))
    for line_number, cells in enumerate(rows, 1):
        if not cells or not any(cells) or cells[0].startswith("#"):
            continue
        if cells == ["히터", "구간", "P", "I", "D"]:
            continue
        if len(cells) != 5:
            raise ValueError(f"히터 PID DAT {line_number}행: 열 개수가 올바르지 않습니다.")
        heater, key, *values = [cell.strip() for cell in cells]
        if heater not in data or key not in data[heater]:
            raise ValueError(f"히터 PID DAT {line_number}행: 알 수 없는 히터/구간입니다.")
        for gain, value in zip("PID", values):
            if value:
                pid_dint_words(gain, value)
            data[heater][key][gain] = value
    return data


def write_pid_dat(path: Path, values, systems=(1, 2), keys=()):
    """(구버전) 히터 PID를 .dat 파일에 저장한다. 현재는 settings_store.write_pid_dat를 쓴다."""
    content = io.StringIO(newline="")
    writer = csv.writer(content, lineterminator="\n")
    writer.writerow(["히터", "구간", "P", "I", "D"])
    for heater in systems:
        for key in keys:
            gains = values[str(heater)][key]
            for gain in "PID":
                if gains[gain] != "":
                    pid_dint_words(gain, gains[gain])
            writer.writerow([heater, key, *(gains[g] for g in "PID")])
    temp = path.with_suffix(".tmp")
    temp.write_text(content.getvalue(), encoding="utf-8")
    temp.replace(path)


class HeaterTuneMixin:
    """히터 튜닝 기능 믹스인. EquipmentUI의 기존 PLC, FAN, 상태 메서드가 필요하다.

    UI 스레드는 MX Component 입출력을 기다리지 않는다. 모든 PLC 작업은
    QueuedPLCController의 단일 COM 스레드에서 순서대로 처리된다.
    """

    def _heater_tune_init(self):
        """튜닝 관련 상태 변수를 초기화한다."""
        self._heater_tune_active = False
        self._heater_tune_session = 0
        self._heater_tune_selected = None
        self._heater_tune_started_at = 0.0
        self._heater_tune_seen = {1: False, 2: False}
        self._heater_tune_last_busy = {1: False, 2: False}
        self._heater_tune_poll_job = None
        self._heater_tune_jobs = {1: None, 2: None}
        self._heater_tune_popup = None
        self._heater_tune_stop_future = None
        self._heater_tune_wrote_run = False
        self._heater_pid_apply_generation = 0
        self._heater_pid_apply_future = None
        self._heater_pid_last_applied_key = None
        self._heater_pid_last_applied_values = None

    def _heater_pid_section_values(self, key):
        """구간의 PID 설정 스냅샷. 마지막으로 PLC에 적용한 값과 같은지 비교하는 데 쓴다."""
        return tuple((heater, gain, self.heater_pid_settings[str(heater)][key][gain])
                     for heater in (1, 2) for gain in "PID")

    def _heater_pid_apply_for_control_selection(self, section, zone):
        """난류 제어 화면에서 구간을 선택했을 때만 그 구간의 PID를 PLC에 적용한다.

        히터 튜닝 START 경로에서는 부르지 않는다. PLC 입출력은 기존 MX Component
        스레드 큐로 보내며 Tkinter를 막지 않는다.
        """
        key = f"{section}-{zone}"
        self._heater_pid_apply_generation += 1
        generation = self._heater_pid_apply_generation
        self._heater_pid_last_applied_key = None
        self._heater_pid_last_applied_values = None
        self._heater_pid_apply_future = None
        if not self.plc_controller.is_connected:
            print(f"[히터 PID] {key}구간 선택: PLC 미연결, PID 적용 보류", flush=True)
            return
        if getattr(self, "_heater_tune_active", False):
            print(f"[히터 PID] {key}구간 변경 불가: 튜닝 진행 중", flush=True)
            return
        if getattr(self, "_oce_emergency_stop_active", False):
            return
        for name in ("_pbit_test_running", "_ibit_test_running"):
            flag = getattr(self.plc_controller, name, None)
            if flag is not None and flag.is_set():
                print(f"[히터 PID] {key}구간 PID 적용 보류: PBIT/IBIT 진행 중", flush=True)
                return
        try:
            values = self._heater_pid_section_values(key)
            writes = []
            for heater, gain, raw in values:
                if raw == "":
                    raise ValueError(f"히터 {heater} {key}구간 {gain} 값이 비어 있습니다.")
                low, high = pid_dint_words(gain, raw)
                base = int(HEATER_PID_GAIN[heater][gain][1:])
                writes.extend(((f"D{base}", low), (f"D{base + 1}", high)))
            writes.extend((HEATER_PID_APPLY[heater], 1) for heater in (1, 2))
        except (ValueError, KeyError, TypeError) as error:
            messagebox.showerror("히터 PID 적용", str(error))
            return
        try:
            future = self.plc_controller.submit("execute_write_sequence", tuple(writes),
                guard=lambda: (not getattr(self, "_closing", False)
                    and generation == self._heater_pid_apply_generation
                    and self.current_section == section and self.current_zone == zone
                    and not self._heater_tune_active
                    and not getattr(self, "_oce_emergency_stop_active", False)
                    and not any((getattr(self.plc_controller, flag, None) is not None
                            and getattr(self.plc_controller, flag).is_set())
                            for flag in ("_pbit_test_running", "_ibit_test_running"))))
        except Exception as error:
            messagebox.showerror("히터 PID 적용 실패", str(error))
            return
        self._heater_pid_apply_future = future

        def confirm():
            if getattr(self, "_closing", False) or generation != self._heater_pid_apply_generation:
                return
            if not future.done():
                self.after(50, confirm)
                return
            try:
                future.result()
            except Exception as error:
                messagebox.showerror("히터 PID 적용 실패", f"{key}구간: {error}")
                return
            self._heater_pid_last_applied_key = key
            self._heater_pid_last_applied_values = values
            print(f"[히터 PID] {key}구간 PLC 적용 완료 (P x10, I/D x1)", flush=True)
        self.after(50, confirm)

    def _heater_tune_cancel_jobs(self):
        """예약된 튜닝 폴링·패턴 타이머를 모두 취소한다."""
        for job in (self._heater_tune_poll_job, *self._heater_tune_jobs.values()):
            if job is not None:
                try:
                    self.after_cancel(job)
                except tk.TclError:
                    pass
        self._heater_tune_poll_job = None
        self._heater_tune_jobs = {1: None, 2: None}

    def _heater_tune_progress_popup(self, visible):
        """'히터 튜닝 중' 안내 팝업을 띄우거나 닫는다(비모달)."""
        popup = self._heater_tune_popup
        if not visible:
            if popup is not None:
                try:
                    if popup.winfo_exists():
                        popup.destroy()
                except tk.TclError:
                    pass
            self._heater_tune_popup = None
            return
        if popup is not None and popup.winfo_exists():
            popup.lift()
            return
        from Design import UIConfig
        popup = tk.Toplevel(self)
        popup.withdraw()
        popup.overrideredirect(True)
        popup.configure(bg=UIConfig.NAVY_DARK, highlightthickness=2,
                        highlightbackground=UIConfig.NAVY)
        popup.transient(self)
        label = tk.Label(popup, text="히터 튜닝 중", fg="#FF9E22",
                         bg=UIConfig.NAVY_DARK,
                         font=(UIConfig.FONT, 29, "bold"))
        label.pack(fill="both", expand=True)
        w, h = 620, 145
        self.update_idletasks()
        x = self.winfo_rootx() + (max(self.winfo_width(), 1240)-w)//2
        y = self.winfo_rooty() + (max(self.winfo_height(), 760)-h)//2
        popup.geometry(f"{w}x{h}+{x}+{y}")
        popup.deiconify()
        popup.lift()
        # 의도적으로 비모달: 빨간 '튜닝 중지' 버튼을 계속 누를 수 있어야 한다.
        self._heater_tune_popup = popup

    def _heater_tune_ready(self):
        """튜닝을 시작할 수 있는지 검사하고, 안 되면 이유 문자열을 돌려준다."""
        plc = self.plc_controller
        if self._heater_tune_active or (self._heater_tune_stop_future is not None
                                        and not self._heater_tune_stop_future.done()):
            return "현재 튜닝 또는 정지 처리가 진행 중입니다."
        if not plc.is_connected or getattr(self, "_plc_connection_failed", False):
            return "PLC 연결이 정상인 상태에서만 튜닝할 수 있습니다."
        if self.system_running or self.cooling_mode_is_active():
            return "기존 난류 운전 및 냉각모드를 먼저 정지하세요."
        if getattr(self, "_oce_emergency_stop_active", False):
            return "비상정지 중에는 튜닝할 수 없습니다."
        for name in ("_pbit_test_running", "_ibit_test_running"):
            flag = getattr(plc, name, None)
            if flag is not None and flag.is_set():
                return "PBIT·IBIT 수행 중에는 튜닝할 수 없습니다."
        return None

    def _heater_tune_start(self):
        """히터 튜닝 시작: 선택 구간의 온도·풍량 설정을 쓰고 칠러·히터 운전과 오토튜닝 START 비트를 켠다.

        PID 값은 시작 전에 제어 화면 구간 선택으로 이미 PLC에 적용돼 있어야 한다.
        """
        error = self._heater_tune_ready()
        if error:
            messagebox.showwarning("히터 튜닝", error)
            return
        if not self.save_heater_pid_settings():
            messagebox.showerror("히터 튜닝", "PID 값을 올바르게 입력해주세요.")
            return
        label = self.heater_tuning_section_var.get()
        key = label.removesuffix("구간")
        if key not in self.heater_pid_settings["1"]:
            messagebox.showerror("히터 튜닝", "유효한 난류 구간을 선택하세요.")
            return
        current_key = f"{getattr(self, 'current_section', 1)}-{getattr(self, 'current_zone', 1)}"
        future = getattr(self, "_heater_pid_apply_future", None)
        if future is not None and not future.done():
            messagebox.showwarning("히터 튜닝", "구간 PID PLC 적용 중입니다. 적용 완료 후 시작해주세요.")
            return
        if (key != current_key or self._heater_pid_last_applied_key != key
                or self._heater_pid_last_applied_values != self._heater_pid_section_values(key)):
            messagebox.showwarning(
                "히터 튜닝",
                f"난류모사모듈 제어 화면에서 {key}구간을 선택해 PID를 적용한 뒤 시작해주세요.\n"
                "튜닝 시작 버튼은 PID 값을 다시 기록하지 않습니다.",
            )
            return
        try:
            plan = []
            for heater in (1, 2):
                if not self.has_runnable_pattern(heater, key):
                    raise ValueError(f"{heater} 히터 {key}구간 난류패턴 유지시간이 모두 0초입니다.")
            # 선택한 구간에 저장된 히터/칠러 온도와 FAN 풍량 프리셋을 패턴 시작 전에
            # PLC에 쓴다. 튜닝 동작은 UI 선택이나 turbulence_pattern.dat를
            # 덮어쓰지 않는다.
            settings = self.pattern_data["settings"][key]
            heater_temp = ("system1_heating_set", "system2_heating_set")
            for heater, name in enumerate(heater_temp, 1):
                word = round(float(settings[name]) * 10)
                if not -32768 <= word <= 32767:
                    raise ValueError(f"{name} 온도 설정이 범위를 초과합니다.")
                plan.append(("D3040" if heater == 1 else "D3044", word))
            coolant = round(float(settings["system1_cooling_set"]) * 10)
            if not -32768 <= coolant <= 32767:
                raise ValueError("칠러 온도 설정이 범위를 초과합니다.")
            plan.append(("D3140", coolant))
            airflow_devices = sys.modules[type(self).__module__].AIRFLOW_SETPOINT_DEVICES
            for name, device in airflow_devices.items():
                percent = float(settings[name])
                if not 0 <= percent <= 100:
                    raise ValueError(f"{name} 풍량 설정은 0~100%여야 합니다.")
                raw = round(percent * 10) & 0xFFFFFFFF
                base = int(device[1:])
                for offset, word in enumerate((raw & 65535, (raw >> 16) & 65535)):
                    plan.append((f"D{base + offset}", word - 65536 if word >= 32768 else word))
            # PID DINT 쓰기와 적용은 난류 구간 클릭 시 이미 수행됐다.
            # 튜닝 START는 저장된 FAN/온도 프리셋, 칠러/히터 운전,
            # 오토튜닝 START 비트만 켠다.
            plan.extend((("M1745", 1), ("M1005", 1), ("M1025", 1)))
            plan.extend([(HEATER_PID_START[h], 1) for h in (1, 2)])
        except (ValueError, KeyError, TypeError, OverflowError) as exc:
            messagebox.showerror("히터 튜닝", str(exc))
            return
        self._heater_tune_session += 1
        session = self._heater_tune_session
        self._heater_tune_active = True
        self._heater_tune_selected = key
        self._heater_tune_started_at = time.monotonic()
        self._heater_tune_seen = {1: False, 2: False}
        self._heater_tune_last_busy = {1: False, 2: False}
        self._heater_tune_wrote_run = True
        print(f"[히터 튜닝] 시작 요청: {key}구간 / PID는 제어화면 선택 시 적용됨", flush=True)
        try:
            future = self.plc_controller.submit("execute_write_sequence", tuple(plan))
        except Exception as exc:
            self._heater_tune_stop(reason=f"PLC 시작 등록 오류: {exc}", emergency=True)
            return
        self._heater_tune_wait(future, session, self._heater_tune_start_confirmed)

    def _heater_tune_wait(self, future, session, callback, *, failed=None):
        """PLC Future가 끝나면 UI 스레드에서 callback(session)을 호출한다. 실패하면 failed 또는 비상 정지."""
        def check():
            if self._closing or session != self._heater_tune_session:
                return
            if not future.done():
                self.after(50, check)
                return
            try:
                future.result()
            except Exception as exc:
                if failed is not None:
                    failed(exc)
                else:
                    self._heater_tune_stop(reason=f"PLC 작업 실패: {exc}", emergency=True)
                return
            callback(session)
        self.after(50, check)

    def _heater_tune_start_confirmed(self, session):
        """시작 명령이 PLC에 써진 뒤: 운전 상태 표시, 히터별 난류패턴 실행, 튜닝 상태 폴링을 시작한다."""
        if not self._heater_tune_active or session != self._heater_tune_session:
            return
        if getattr(self, "_oce_emergency_stop_active", False):
            self._heater_tune_stop(reason="비상정지로 튜닝 취소", emergency=True)
            return
        self.running_systems = {1, 2}
        self.system_running = True
        self.sync_system_running_state()
        self.update_operation_indicators()
        self._heater_tune_started_at = time.monotonic()
        for heater in (1, 2):
            self._heater_tune_pattern_stage(heater, 0, session)
        self._heater_tune_poll(session)

    def _heater_tune_pattern_stage(self, heater, start_stage, session):
        """튜닝 중 난류패턴 단계를 하나 실행하고, 유지시간 뒤 다음 단계를 예약한다(유지시간 0인 단계는 건너뜀)."""
        if not self._heater_tune_active or self._closing or session != self._heater_tune_session:
            return
        if getattr(self, "_oce_emergency_stop_active", False):
            self._heater_tune_stop(reason="비상정지로 튜닝 취소", emergency=True)
            return
        from Design import FAN_LAYOUT, PATTERN_STAGE_COUNT
        stages = self.get_system_pattern(heater, self._heater_tune_selected)
        selected = None
        for i in range(PATTERN_STAGE_COUNT):
            stage = (start_stage + i) % PATTERN_STAGE_COUNT
            if float(stages[stage]["time_sec"]) > 0:
                selected = stage
                break
        if selected is None:
            self._heater_tune_stop(reason=f"히터 {heater} 난류패턴 유지시간이 없습니다.", emergency=True)
            return
        states = stages[selected]["fans"]
        fan_devices = sys.modules[type(self).__module__].FAN_COMMAND_DEVICES
        commands = [
            (fan_devices[(heater, is_heater, number)][bool(state)], 1)
            for (is_heater, number), state in zip(FAN_LAYOUT, states)
        ]
        try:
            future = self.plc_controller.submit("execute_write_sequence", tuple(commands))
        except Exception as exc:
            self._heater_tune_stop(reason=f"FAN 패턴 전송 실패: {exc}", emergency=True)
            return

        def applied(_session):
            for (is_heater, number), state in zip(FAN_LAYOUT, states):
                self.set_fan_state(heater, is_heater, number, bool(state))
            duration = float(stages[selected]["time_sec"])
            print(f"[히터 튜닝 패턴] {self._heater_tune_selected} 히터{heater} 단계{selected+1} {duration}s", flush=True)
            self._heater_tune_jobs[heater] = self.after(
                max(1, round(duration * 1000)),
                lambda: self._heater_tune_pattern_stage(heater, (selected + 1) % PATTERN_STAGE_COUNT, session),
            )
        self._heater_tune_wait(future, session, applied)

    def _heater_tune_poll(self, session):
        """M130/M131(튜닝 진행) 비트를 0.5초마다 읽는다. 두 히터 모두 1을 거쳐 0이 되면 완료, 18초 안에 시작 확인이 없으면 비상 정지."""
        if not self._heater_tune_active or self._closing or session != self._heater_tune_session:
            return
        if getattr(self, "_oce_emergency_stop_active", False):
            self._heater_tune_stop(reason="비상정지로 튜닝 취소", emergency=True)
            return
        for event_name in ("_pbit_test_running", "_ibit_test_running"):
            flag = getattr(self.plc_controller, event_name, None)
            if flag is not None and flag.is_set():
                self._heater_tune_stop(reason="PBIT/IBIT 실행으로 튜닝 취소", emergency=True)
                return
        try:
            future = self.plc_controller.submit("read_device_sequence",
                                                (HEATER_PID_BUSY[1], HEATER_PID_BUSY[2]))
        except Exception as exc:
            self._heater_tune_stop(reason=f"튜닝 상태 조회 오류: {exc}", emergency=True)
            return

        def updated(_session):
            try:
                bits = future.result()
                busy = {1: bool(bits[0]), 2: bool(bits[1])}
            except Exception as exc:
                self._heater_tune_stop(reason=f"튜닝 상태 읽기 오류: {exc}", emergency=True)
                return
            if busy != self._heater_tune_last_busy:
                print(f"[히터 튜닝 상태] M130={int(busy[1])}, "
                      f"M131={int(busy[2])}", flush=True)
            self._heater_tune_last_busy = busy
            for heater in (1, 2):
                if busy[heater]:
                    self._heater_tune_seen[heater] = True
            if any(busy.values()):
                self._heater_tune_progress_popup(True)
            else:
                self._heater_tune_progress_popup(False)
            if all(self._heater_tune_seen.values()) and not any(busy.values()):
                print("[히터 튜닝] M130=0 M131=0: 두 히터 튜닝 완료", flush=True)
                self._heater_tune_stop(reason="히터 1·2 튜닝 완료", emergency=False, completed=True)
                return
            if (time.monotonic() - self._heater_tune_started_at > HEATER_TUNE_START_ACK_TIMEOUT_SEC
                    and not all(self._heater_tune_seen.values())):
                self._heater_tune_stop(reason="M130/M131 튜닝 시작 확인시간 초과", emergency=True)
                return
            self._heater_tune_poll_job = self.after(HEATER_TUNE_POLL_MS,
                                                    lambda: self._heater_tune_poll(session))
        self._heater_tune_wait(future, session, updated)

    def _heater_tune_stop(self, *, reason="사용자 중지", emergency=False, completed=False):
        """튜닝 정지: (완료가 아니면) 튜닝 STOP, 모든 FAN OFF, 히터·칠러 정지 명령을 쓴다."""
        if not self._heater_tune_active and not self._heater_tune_wrote_run:
            return
        self._heater_tune_active = False
        self._heater_tune_session += 1  # 대기 중인 콜백 무효화
        session = self._heater_tune_session
        self._heater_tune_cancel_jobs()
        self._heater_tune_progress_popup(False)
        fan_devices = sys.modules[type(self).__module__].FAN_COMMAND_DEVICES
        from Design import FAN_LAYOUT
        commands = []
        if not completed:
            commands.extend((HEATER_PID_STOP[heater], 1) for heater in (1, 2))
        for heater in (1, 2):
            commands.extend((fan_devices[(heater, is_heater, number)][False], 1)
                            for is_heater, number in FAN_LAYOUT)
        commands.extend((("M1015", 1), ("M1035", 1), ("M1755", 1)))
        try:
            future = self.plc_controller.submit("execute_write_sequence", tuple(commands))
        except Exception as exc:
            messagebox.showerror("히터 튜닝 중지 실패", str(exc))
            return
        self._heater_tune_stop_future = future
        print(f"[히터 튜닝] 정지 요청: {reason}", flush=True)

        def stopped(_session):
            self._heater_tune_wrote_run = False
            self.running_systems = set()
            self.system_running = False
            self.sync_system_running_state()
            for heater in (1, 2):
                self.show_basic_fan_selection(heater)
            self.update_operation_indicators()
            print(f"[히터 튜닝] 난류패턴/히터/칠러 정지 완료: {reason}", flush=True)
            if emergency:
                messagebox.showerror("히터 튜닝", reason)
        self._heater_tune_wait(future, session, stopped,
                               failed=lambda exc: messagebox.showerror("히터 튜닝 정지 실패", str(exc)))
