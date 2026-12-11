"""Transport-side optimizations. No PLC I/O or SICD state-machine logic here."""
from __future__ import annotations

from collections import deque
from queue import Empty, SimpleQueue
from threading import Lock, Thread
import time


class CoalescingOCEQueue:
    """Keep one latest telemetry state; preserve transitions in receipt order.

    The command handler still evaluates *every* received packet before placing
    its UI snapshot here. Only repetitive UI notifications are coalesced.
    All discrete transitions (including START/STOP, modes, emergency, zone,
    optical output, IBIT) remain in the FIFO.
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
        outputs = cmd.get('aerosol_output_states') or {}
        return tuple(cmd.get(name) for name in self._EVENT_FIELDS) + (
            tuple(sorted(outputs.items())),
        )

    def put(self, item, block=True, timeout=None):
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
        with self._lock:
            if not self._pending:
                raise Empty
            return self._pending.popleft()

    def empty(self):
        with self._lock:
            return not self._pending

    def qsize(self):
        with self._lock:
            return len(self._pending)

    def clear(self):
        with self._lock:
            self._pending.clear()
            self._previous_signature = None


class PacketConsoleLogger:
    """Nonblocking FIFO for selected full-detail RX/TX logs on CMD stdout.

    The caller retains the existing first/30th/60th/... sampling. This worker
    does not summarize or discard any selected log. Slow console output may
    delay display, but does not block the UDP socket's send/receive loop.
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
        self._jobs.put(('rx', dict(cmd), bytes(payload), sender))

    def tx(self, payload, target, system_count, fields):
        self._jobs.put(('tx', bytes(payload), target, system_count, dict(fields)))

    def _run(self):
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
                # Never allow a terminal output error to affect SICD UDP.
                try:
                    print(f'[OCE LOG] 출력 실패: {exc}', flush=True)
                except Exception:
                    pass

    def close(self, timeout=1.0):
        self._jobs.put(None)
        self._thread.join(timeout=timeout)

class AtomicDATWriter:
    """Serialize the pattern DAT's manual and background writes.

    A manual/safety-critical save is synchronous. Pending automatic reference
    autosaves use a generation token and cannot overwrite a later manual save.
    """
    def __init__(self):
        self._lock = Lock()
        self._generation = 0

    def reserve(self):
        with self._lock:
            self._generation += 1
            return self._generation

    @staticmethod
    def _replace(path, text):
        temporary_path = path.with_suffix('.tmp')
        temporary_path.write_text(text, encoding='utf-8')
        temporary_path.replace(path)

    def write_sync(self, path, text):
        with self._lock:
            self._generation += 1
            self._replace(path, text)

    def write_if_latest(self, path, text, generation):
        with self._lock:
            if self._generation != generation:
                return False
            self._replace(path, text)
            return True
