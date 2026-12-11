"""A separate, stop-triggered CSV for vapor/FOG feedback diagnosis.

The entire capture is held in RAM while recording.  Only an explicit Record
Stop saves a file.  This is separate from the manual USB graph CSV export.
"""
from __future__ import annotations

import csv
import sys
from datetime import datetime
from pathlib import Path


ANALYSIS_COLUMNS = (
    "시각", "경과시간(sec)", "기록구분", "제어파장", "제어ON",
    "목표투과율(%)", "589측정(mW)", "589기준(mW)", "589투과율(%)",
    "1064측정(mW)", "1064기준(mW)", "1064투과율(%)",
    "제어10초평균(%)", "오차(%p)", "변화속도(%p/s)",
    "FOG1_설정표시(%)", "FOG2_설정표시(%)", "FOG3_설정표시(%)",
    "FOG합계_설정표시(%)",
    "FOG1_요청(%)", "FOG2_요청(%)", "FOG3_요청(%)",
    "FOG합계_요청(%)", "단계요청(%p)", "계산변경량(%p)",
    "관찰잔여(sec)", "제어상태", "제어사유", "PLC쓰기상태",
    "FAN1_ON", "FAN2_ON", "FAN3_ON", "FAN1_입력설정(%)", "FAN1_실측RPM",
    "FOG1_ON", "FOG2_ON", "FOG3_ON",
)


##### 수정 26.12.11 ###
def build_log_stem(rows) -> str:
    """로그 파일 이름(확장자 제외): vaporlog_YYMMDD_589nm_T90%_100min

    날짜/파장/목표투과율은 기록 시작 시점, 시간(min)은 첫 행~마지막 행의
    실제(벽시계) 경과 시간을 반올림한 값이다. 알 수 없는 항목은 NA로 둔다.
    """
    first = rows[0] if rows else {}
    last = rows[-1] if rows else {}
    start = None
    try:
        start = datetime.fromisoformat(str(first.get("시각")))
        date_text = start.strftime("%y%m%d")
    except (TypeError, ValueError):
        date_text = datetime.now().strftime("%y%m%d")
    wavelength = "NA"
    for row in rows:
        mapped = {"laser589": "589", "laser1064": "1064"}.get(str(row.get("제어파장", "")))
        if mapped:
            wavelength = mapped
            break
    target_text = "NA"
    for row in rows:
        try:
            target_text = f"{float(row.get('목표투과율(%)')):g}"
            break
        except (TypeError, ValueError):
            continue
    minutes_text = "NA"
    try:
        end = datetime.fromisoformat(str(last.get("시각")))
        if start is not None:
            minutes_text = str(max(0, round((end - start).total_seconds() / 60)))
    except (TypeError, ValueError):
        pass
    return f"vaporlog_{date_text}_{wavelength}nm_T{target_text}%_{minutes_text}min"
##### 수정 26.12.11 끝 ###


class VaporAnalysisCapture:
    """Collect rows on the Tk/UI thread, export an immutable snapshot later."""

    def __init__(self) -> None:
        self.rows: list[dict[str, object]] = []
        self.samples = 0
        self.controls = 0

    def append(self, kind: str, elapsed: float, *, values: dict | None = None) -> None:
        entry = {
            "시각": datetime.now().astimezone().isoformat(timespec="milliseconds"),
            "경과시간(sec)": f"{elapsed:.3f}",
            "기록구분": kind,
        }
        for key, value in (values or {}).items():
            if key in ANALYSIS_COLUMNS:
                entry[key] = "" if value is None else value
        self.rows.append(entry)
        if kind == "측정":
            self.samples += 1
        elif kind == "제어판단":
            self.controls += 1

    def snapshot(self) -> tuple[dict, ...]:
        return tuple(dict(row) for row in self.rows)

    @staticmethod
    def default_folder() -> Path:
        """Use the executable folder for portable builds, otherwise source folder."""
        if getattr(sys, "frozen", False):
            return Path(sys.executable).resolve().parent / "analysis_logs"
        return Path(__file__).resolve().parent / "analysis_logs"

    @classmethod
    ##### 수정 26.12.11 ###
    def save(cls, rows: tuple[dict, ...], folder: Path | None = None,
             stem: str | None = None) -> Path:
    ##### 수정 26.12.11 끝 ###
        """Use an exclusive filename, never overwrite an earlier test run."""
        if not rows:
            raise ValueError("저장할 분석 데이터가 없습니다.")
        directory = cls.default_folder() if folder is None else Path(folder)
        directory.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")[:-3]
        ##### 수정 26.12.11 ###
        base = stem or f"vapor_analysis_{stamp}"
        ##### 수정 26.12.11 끝 ###
        for index in range(1000):
            suffix = f"_{index}" if index else ""
            path = directory / f"{base}{suffix}.csv"
            try:
                with path.open("x", encoding="utf-8-sig", newline="") as fp:
                    writer = csv.DictWriter(fp, fieldnames=ANALYSIS_COLUMNS,
                                            extrasaction="ignore")
                    writer.writeheader()
                    writer.writerows(rows)
                return path
            except FileExistsError:
                continue
        raise FileExistsError("분석 CSV 파일명을 생성할 수 없습니다.")
