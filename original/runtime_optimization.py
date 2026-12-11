"""통신 처리 최적화 도구. 여기에는 PLC 입출력이나 SICD 상태머신 로직이 없다."""
from __future__ import annotations

from collections import deque
from queue import Empty, SimpleQueue
from threading import Lock, Thread
import time


class CoalescingOCEQueue:
    """OCE 수신 상태는 최신 1건만 남기고, 상태 전환 패킷은 받은 순서대로 모두 보존하는 큐.

    명령 처리부는 여전히 수신한 *모든* 패킷을 평가한 뒤 UI 스냅샷을 여기에 넣는다.
    반복되는 UI 알림만 합쳐지며, START/STOP·모드·비상정지·구간·광출력·IBIT 같은
    모든 이산 상태 전환은 FIFO에 그대로 남는다.
    """
    _EVENT_FIELDS = (
        'turbulence_cmd', 'wavelength', 'r0_cmd', 'aerosol_supply_state', 'transmittance_cmd',
        'emergency_stop_active', 'emergency_popup_generation',
        'emergency_stop_pending', 'emergency_outputs_confirmed_off',
        'ibit_requested', 'ibit_ui_stopped',
        'powerdown_active', 'powerdown_generation',
    )

    def __init__(self):
        self._pending = deque()
        self._lock = Lock()
        self._previous_signature = None

    def _signature(self, cmd):
        """상태 전환 판단용 서명: _EVENT_FIELDS 값과 에어로졸 출력 상태를 묶은 튜플."""
        outputs = cmd.get('aerosol_output_states') or {}
        return tuple(cmd.get(name) for name in self._EVENT_FIELDS) + (
            tuple(sorted(outputs.items())),
        )

    def put(self, item, block=True, timeout=None):
        """패킷을 넣는다. 서명이 바뀌었으면 전환으로 표시해 추가하고, 같으면 마지막 일반 항목을 덮어쓴다."""
        cmd = dict(item)
        signature = self._signature(cmd)
        with self._lock:
            important = signature != self._previous_signature
            self._previous_signature = signature
            if important:
                cmd['_oce_discrete_transition'] = True
                self._pending.append(cmd)
            elif self._pending and not self._pending[-1].get('_oce_discrete_transition'):
                self._pending[-1] = cmd
            else:
                self._pending.append(cmd)

    def get_nowait(self):
        """가장 오래된 항목을 꺼낸다. 비어 있으면 queue.Empty."""
        with self._lock:
            if not self._pending:
                raise Empty
            return self._pending.popleft()

    def empty(self):
        """큐가 비었는지 확인한다."""
        with self._lock:
            return not self._pending

    def qsize(self):
        """대기 중인 항목 수."""
        with self._lock:
            return len(self._pending)

    def clear(self):
        """대기 항목과 마지막 서명을 모두 지운다."""
        with self._lock:
            self._pending.clear()
            self._previous_signature = None


class PacketConsoleLogger:
    """CMD 콘솔에 RX/TX 상세 로그를 출력하는 비차단 FIFO.

    호출 측이 기존 첫 번째/30번째/60번째… 샘플링을 그대로 한다. 이 작업 스레드는
    선택된 로그를 요약하거나 버리지 않는다. 콘솔 출력이 느리면 표시가 늦어질 수는
    있지만 UDP 송수신 루프를 막지는 않는다.
    """
    def __init__(self, rx_formatter, tx_formatter, warning_depth=300):
        self._jobs = SimpleQueue()
        self._rx_formatter = rx_formatter
        self._tx_formatter = tx_formatter
        self._warning_depth = warning_depth
        self._last_warning = 0.0
        self._thread = Thread(target=self._run, name='OCE-Packet-Console', daemon=True)
        self._thread.start()

    def rx(self, cmd, payload, sender):
        """수신 패킷 로그를 출력 대기열에 넣는다."""
        self._jobs.put(('rx', dict(cmd), bytes(payload), sender))

    def tx(self, payload, target, system_count, fields):
        """송신 패킷 로그를 출력 대기열에 넣는다."""
        self._jobs.put(('tx', bytes(payload), target, system_count, dict(fields)))

    def _run(self):
        """작업 스레드 본체: 대기열의 로그를 차례로 출력하고, 300건 이상 밀리면 10초마다 경고한다."""
        while True:
            record = self._jobs.get()
            if record is None:
                return
            try:
                if record[0] == 'rx':
                    self._rx_formatter(*record[1:])
                else:
                    self._tx_formatter(*record[1:])
                depth = self._jobs.qsize()
                now = time.monotonic()
                if depth >= self._warning_depth and now - self._last_warning >= 10.0:
                    self._last_warning = now
                    print(f'[OCE LOG] CMD 출력 대기 {depth}건; 패킷 로그는 생략하지 않습니다.', flush=True)
            except Exception as exc:
                # 콘솔 출력 오류가 SICD UDP 통신에 절대 영향을 주지 않게 한다.
                try:
                    print(f'[OCE LOG] 출력 실패: {exc}', flush=True)
                except Exception:
                    pass

    def close(self, timeout=1.0):
        """작업 스레드를 종료한다(최대 timeout초 대기)."""
        self._jobs.put(None)
        self._thread.join(timeout=timeout)

class AtomicDATWriter:
    """패턴 DAT 파일의 수동 저장과 백그라운드 저장을 직렬화한다.

    수동(안전상 중요한) 저장은 즉시 동기 실행한다. 대기 중인 자동 기준값 저장은
    세대 번호를 받아, 그 뒤에 이루어진 수동 저장을 덮어쓰지 못하게 한다.
    """
    def __init__(self):
        self._lock = Lock()
        self._generation = 0

    def reserve(self):
        """자동 저장용 세대 번호를 하나 발급한다."""
        with self._lock:
            self._generation += 1
            return self._generation

    @staticmethod
    def _replace(path, text):
        """임시 파일에 쓴 뒤 교체하는 원자적 저장."""
        temporary_path = path.with_suffix('.tmp')
        temporary_path.write_text(text, encoding='utf-8')
        temporary_path.replace(path)

    def write_sync(self, path, text):
        """수동 저장: 세대 번호를 올리고 바로 저장한다."""
        with self._lock:
            self._generation += 1
            self._replace(path, text)

    def write_if_latest(self, path, text, generation):
        """자동 저장: 발급 이후 다른 저장이 없었을 때만 저장하고 True를 돌려준다."""
        with self._lock:
            if self._generation != generation:
                return False
            self._replace(path, text)
            return True
