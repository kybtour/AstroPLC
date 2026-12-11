"""Heater PID settings/apply, tuning commands and turbulence patterns.

PID PLC encoding: P * 10, I/D * 1, all as signed DINT32 (low WORD first).
The PLC data type must be confirmed against the actual ladder program.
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
    """Validate a displayed PID number and return its DINT PLC representation.

    P: 109.2 -> 1092, I: 114 -> 114, D: 19 -> 19.
    Fractional I/D and P values with more than one decimal cannot be
    represented exactly in the requested integer scale and are rejected.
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
    """Signed Mitsubishi low/high words for a scaled 32-bit integer PID."""
    integer = pid_scaled_int(gain, value)
    low, high = integer & 0xFFFF, (integer >> 16) & 0xFFFF
    return (low - 65536 if low >= 32768 else low,
            high - 65536 if high >= 32768 else high)


def read_pid_dat(path: Path, systems=(1, 2), keys=()):
    """Readable UTF-8 CSV-style .dat; missing file/cells remain blank."""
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
    """Requires EquipmentUI's existing PLC, FAN, and status methods.

    The UI thread never waits for MX Component I/O. Every PLC operation is
    serialized by QueuedPLCController's single COM owner thread.
    """

    def _heater_tune_init(self):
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
        """The settings snapshot must match the last PLC-applied selection."""
        return tuple((heater, gain, self.heater_pid_settings[str(heater)][key][gain])
                     for heater in (1, 2) for gain in "PID")

    def _heater_pid_apply_for_control_selection(self, section, zone):
        """Apply PID only when a zone is selected on the turbulence control UI.

        Do not call this from the heater-tuning START path. PLC I/O is queued
        on the existing MX Component owner thread and never blocks Tkinter.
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
        for job in (self._heater_tune_poll_job, *self._heater_tune_jobs.values()):
            if job is not None:
                try:
                    self.after_cancel(job)
                except tk.TclError:
                    pass
        self._heater_tune_poll_job = None
        self._heater_tune_jobs = {1: None, 2: None}

    def _heater_tune_progress_popup(self, visible):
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
        # Non-modal by design: the red '튜닝 중지' stays usable.
        self._heater_tune_popup = popup

    def _heater_tune_ready(self):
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
            # Set the actual selected zone's stored heater/chiller temperature
            # and fan speed presets before starting the pattern. No UI selection
            # or turbulence_pattern.dat is overwritten by the tuning operation.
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
            # PID DINT write and apply occurred on the turbulence zone click.
            # Tuning START only activates the selected stored fan/temperature
            # presets, chiller/heaters, and the autotune START bits.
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
        if not self._heater_tune_active and not self._heater_tune_wrote_run:
            return
        self._heater_tune_active = False
        self._heater_tune_session += 1  # invalidate pending callbacks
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
