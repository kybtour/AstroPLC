# -*- coding: utf-8 -*-
# [2026-11-20 2차 수정본] 변경 이력
# 내용: 난류+PID 통합 CSV, 수증기 CSV, FOG2 보간
# 행 번호는 2차 수정 당시 기준이며 현재 파일과 맞지 않음. 함수 이름으로 찾을 것. (26.12.11 주석 정리)
# 1차 수정본을 기반으로 하며 기존 PLC 주소/안전 인터록은 변경하지 않음.
# - read_pattern: 53~58행
# - write_pattern: 61~68행
# - read_pid_dat: 71~86행
# - write_pid_dat: 89~102행
# - load_vapor: 105~118행
# - fog2_initial_duty: 133~146행
# - save_vapor: 149~159행
# - migrate: 162~194행
# 주의: 실제 PLC/광학장치 동작은 현장 검증이 필요함.
# --------------------------------------------------
from __future__ import annotations
import csv
import io
import math
import threading
from pathlib import Path

_LOCK = threading.RLock()
TURBULENCE_NAME = 'setparameter_turbulence.csv'
VAPOR_NAME = 'setparameter_vapor.csv'
DEFAULT_FOG2_TABLE = [(90, 10.0), (80, 12.5), (70, 15.0), (60, 17.5),
                      (50, 20.0), (40, 23.75), (30, 27.5)]
DEFAULT_VAPOR = {'PM101_589': 'COM5', 'PM101_1064': 'COM6',
                 'PM101_BAUDRATE': '115200', 'PM101_POLL_SECONDS': '0.5',
                 'reference589': '0', 'reference1064': '0'}


def _atomic_csv(path, rows):
    """CSV를 임시 파일(.tmp)에 먼저 쓴 뒤 교체해, 저장 중 전원이 끊겨도 기존 파일이 깨지지 않게 한다.

    항상 UTF-8(BOM 포함, 엑셀 호환)으로 저장한다.
    """
    path = Path(path)
    temp = path.with_name(path.name + '.tmp')
    with temp.open('w', encoding='utf-8-sig', newline='') as out:
        csv.writer(out).writerows(rows)
    temp.replace(path)


def _read_csv(path):
    """UTF-8 및 Windows CP949 저장 형식을 지원한다."""

    path = Path(path)
    if not path.exists():
        return []

    raw = path.read_bytes()

    # 문자 인코딩 자동 대응
    if raw.startswith((b'\xff\xfe', b'\xfe\xff')):
        text = raw.decode('utf-16')
    else:
        try:
            text = raw.decode('utf-8-sig')
        except UnicodeDecodeError:
            text = raw.decode('cp949')

    # CSV 데이터 읽기
    rows = list(csv.reader(io.StringIO(text, newline='')))

    # 탭으로 구분되어 저장된 파일 처리
    nonempty = [row for row in rows if row]

    if nonempty and all(
        len(row) == 1 and '\t' in row[0]
        for row in nonempty
    ):
        rows = [
            row[0].split('\t') if row else []
            for row in rows
        ]

    return rows


def read_turbulence(path):
    """난류 설정 CSV(setparameter_turbulence.csv)의 모든 행을 그대로 읽는다."""
    return _read_csv(path)


def read_pattern(path):
    """난류 설정 CSV에서 '난류패턴' 행만 골라, 구분 열을 뺀 CSV 문자열로 돌려준다."""
    # 각 난류패턴 항목을 개별 CSV 열로 저장해 엑셀 편집을 쉽게 한다.
    rows = [row[1:] for row in _read_csv(path) if row and row[0] == '난류패턴']
    buf = io.StringIO(newline='')
    csv.writer(buf, lineterminator='\n').writerows(rows)
    return buf.getvalue()


def write_pattern(path, content):
    """난류패턴 행 전체를 content(CSV 문자열)로 교체하고, 히터PID 등 나머지 행은 그대로 유지해 저장한다."""
    with _LOCK:
        existing = _read_csv(path)
        remaining = [row for row in existing if row and row[0] != '난류패턴']
        rows = [['구분', '항목', '값1', '값2', '값3', '값4', '값5'],
                *[['난류패턴', *row] for row in csv.reader(io.StringIO(content))],
                *[row for row in remaining if row[0] != '구분']]
        _atomic_csv(path, rows)


def read_pid_dat(path, systems=(1, 2), keys=()):
    """난류 설정 CSV의 '히터PID' 행을 읽어 {히터번호: {구간: {'P','I','D': 값}}} 형태로 돌려준다.

    값마다 pid_dint_words로 PLC 범위 검사를 하며, 형식이 틀리면 ValueError를 낸다.
    """
    from heater_tuning_runtime import pid_dint_words
    data = {str(h): {key: {g: '' for g in 'PID'} for key in keys} for h in systems}
    for row in _read_csv(path):
        if not row or row[0] != '히터PID':
            continue
        if len(row) != 6:
            raise ValueError('히터PID CSV 행 형식 오류')
        _, heater, zone, *values = row
        if heater not in data or zone not in data[heater]:
            raise ValueError(f'히터PID 구간 오류: {heater}, {zone}')
        for gain, value in zip('PID', values):
            if value:
                pid_dint_words(gain, value)
            data[heater][zone][gain] = value
    return data


def write_pid_dat(path, values, systems=(1, 2), keys=()):
    """히터 PID 값을 검사한 뒤 '히터PID' 행만 새로 써서 난류 설정 CSV에 저장한다(다른 행은 유지)."""
    from heater_tuning_runtime import pid_dint_words
    with _LOCK:
        existing = [row for row in _read_csv(path)
                    if row and row[0] not in ('히터PID', '구분')]
        pid = []
        for heater in systems:
            for zone in keys:
                gains = values[str(heater)][zone]
                for gain in 'PID':
                    if gains[gain] != '':
                        pid_dint_words(gain, gains[gain])
                pid.append(['히터PID', str(heater), zone, *(gains[g] for g in 'PID')])
        _atomic_csv(path, [['구분','항목','값1','값2','값3','값4','값5'], *existing, *pid])


def load_vapor(path):
    """수증기 설정 CSV를 읽어 (설정값 사전, FOG2 초기값 표)를 돌려준다.

    '설정' 행은 파워미터 포트·기준값 등이고, 'FOG2초기값' 행은 (목표투과율 %, FOG2 초기출력 %) 쌍이다.
    표가 비어 있으면 DEFAULT_FOG2_TABLE을 쓴다.
    """
    values = DEFAULT_VAPOR.copy()
    table = []
    for row in _read_csv(path):
        if not row:
            continue
        if row[0] == '설정' and len(row) >= 3:
            values[row[1]] = row[2]
        elif row[0] == 'FOG2초기값' and len(row) >= 3:
            table.append((float(row[1].strip().removesuffix("%")),
                          float(row[2].strip().removesuffix("%"))))
    if not table:
        table = list(DEFAULT_FOG2_TABLE)
    return values, validate_fog2_table(table)


def validate_fog2_table(table):
    """FOG2 초기값 표를 검사하고 목표투과율 내림차순으로 정렬해 돌려준다.

    두 점 이상, 투과율 중복 없음, 모든 값 0~100% 범위여야 한다.
    """
    if len(table) < 2:
        raise ValueError('FOG2 초기값은 두 점 이상 필요합니다.')
    entries = sorted(((float(target), float(duty)) for target, duty in table), reverse=True)
    if len({item[0] for item in entries}) != len(entries):
        raise ValueError('FOG2 투과율 기준 중복')
    if any(not (math.isfinite(t) and 0 <= t <= 100 and math.isfinite(d) and 0 <= d <= 100)
           for t, d in entries):
        raise ValueError('FOG2 초기값 범위는 0~100%입니다.')
    return entries


def fog2_initial_duty(target, table):
    """가까운 두 기준점 사이를 선형 보간하고, 기준 밖에서는 끝값 사용."""
    target = float(target)
    if target >= 100:
        return 0.0
    table = validate_fog2_table(table)
    if target >= table[0][0]:
        return table[0][1]
    if target <= table[-1][0]:
        return table[-1][1]
    for (upper_t, upper_d), (lower_t, lower_d) in zip(table, table[1:]):
        if lower_t <= target <= upper_t:
            return round(lower_d + (upper_d - lower_d) * (target-lower_t)/(upper_t-lower_t), 3)
    raise ValueError('FOG2 초기값 보간 실패')


def save_vapor(path, updates=None, table=None):
    """수증기 설정 CSV를 저장한다. updates는 '설정' 항목 덮어쓰기, table은 FOG2 초기값 표 교체(없으면 기존 표 유지)."""
    with _LOCK:
        settings, original = load_vapor(path)
        if updates:
            settings.update({k:str(v) for k,v in updates.items()})
        table = validate_fog2_table(table if table is not None else original)
        rows = [['구분','항목','값'],
                *[['설정', key, value] for key, value in settings.items()],
                ['구분','목표투과율(%)','FOG2 초기출력(%)'],
                *[['FOG2초기값', f'{t:g}', f'{d:g}'] for t,d in table]]
        _atomic_csv(path, rows)


def migrate(folder):
    """처음 실행 때만 구 DAT를 읽어 신규 CSV 생성; 원본 DAT 무변경."""
    folder = Path(folder)
    turbulence = folder / TURBULENCE_NAME
    vapor = folder / VAPOR_NAME
    if not turbulence.exists():
        old_pattern = folder / 'turbulence_pattern.dat'
        old_pid = folder / 'heater_pid_settings.dat'
        if not old_pattern.exists(): old_pattern = folder / 'legacy_backup' / 'turbulence_pattern.dat'
        if not old_pid.exists(): old_pid = folder / 'legacy_backup' / 'heater_pid_settings.dat'
        if old_pattern.exists():
            text = old_pattern.read_text(encoding='utf-8-sig')
            # 수증기 항목은 별도 파일로 이관하고 난류 원본만 신규 저장.
            keep = [line for line in text.splitlines()
                    if line.partition(',')[0].strip() not in
                    ('PM101_589','PM101_1064','PM101_BAUDRATE','PM101_POLL_SECONDS','파워미터기준값')]
            write_pattern(turbulence, '\n'.join(keep) + '\n')
        if old_pid.exists():
            rows = list(csv.reader(io.StringIO(old_pid.read_text(encoding='utf-8-sig'))))
            existing = _read_csv(turbulence)
            pid = [['히터PID', *r] for r in rows if len(r)==5 and r[0] not in ('히터','')]
            _atomic_csv(turbulence, [*existing, *pid])
    if not vapor.exists():
        settings = DEFAULT_VAPOR.copy()
        old = folder / 'turbulence_pattern.dat'
        if not old.exists(): old = folder / 'legacy_backup' / 'turbulence_pattern.dat'
        if old.exists():
            for row in csv.reader(io.StringIO(old.read_text(encoding='utf-8-sig'))):
                if row and row[0] in settings and len(row)>=2:
                    settings[row[0]] = row[1]
                if row and row[0] == '파워미터기준값' and len(row)>=3:
                    settings['reference589'], settings['reference1064'] = row[1:3]
        save_vapor(vapor, settings)
