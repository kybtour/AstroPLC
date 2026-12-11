# -*- coding: utf-8 -*-
# [2026-11-20] 수증기모듈 UI 및 운전 시퀀스 변경 이력
# 변경 줄 번호는 이 파일 최종본(상단 주석 포함) 기준.
# 실제 PLC 출력 및 안전 인터록은 현장 PLC 래더/도면과 반드시 대조하십시오.
# 주요 변경 함수:
# - _kind: 185~222행
# 기타: 이력에 열거되지 않은 연계 수정 사항도 있습니다.
# -------------------------------------------------------------
"""기존 UI 제어 함수를 화면이 멈추지 않게(비차단) 실행하는 모듈.

메인 컨트롤러 소스를 읽어, PLC 대기 호출과 그 호출자들만 await로 바꾼 코루틴으로
다시 컴파일한다. 분기, 명령 순서, 오류 처리는 원래 함수 그대로이며,
Tk 작업은 계속 UI 스레드에서 실행된다.

주의: 메인 파일의 EquipmentUI 메서드 이름·구조를 바꾸면 이 변환 결과도 바뀐다.
"""
from __future__ import annotations

import ast
import copy
import functools
import inspect
import threading
from collections import deque
from concurrent.futures import Future
from pathlib import Path
import sys

IO_METHODS = frozenset(('set_device', 'get_device', 'read_int32', 'write_int32',
                       'read_device_block2', 'write_device_block2', 'connect', 'disconnect'))
EXCLUDED = frozenset(('__init__', 'process_acm_command_queue', 'read_status_from_device',
    '_read_status_worker', '_probe_plc_connection', 'get_acm_ui_state',
    'get_acm_turbulence_readiness', 'on_close', '_retry_shutdown', '_poll_shutdown',
    'write_emergency_release'))


class _Calls(ast.NodeVisitor):
    """메서드 본문에서 호출하는 self 메서드 목록과, PLC 입출력(self.plc_controller.*) 호출 여부를 수집한다."""
    def __init__(self):
        self.methods = set()
        self.io = False
    def visit_Lambda(self, node): pass
    def visit_FunctionDef(self, node): pass
    def visit_AsyncFunctionDef(self, node): pass
    def visit_Call(self, node):
        """self.메서드() 호출과 PLC 입출력 호출을 기록한다."""
        f = node.func
        if isinstance(f, ast.Attribute):
            if isinstance(f.value, ast.Name) and f.value.id == 'self':
                self.methods.add(f.attr)
            if (isinstance(f.value, ast.Attribute) and f.value.attr == 'plc_controller'
                    and isinstance(f.value.value, ast.Name) and f.value.value.id == 'self'
                    and f.attr in IO_METHODS):
                self.io = True
        self.generic_visit(node)


class _AwaitCalls(ast.NodeTransformer):
    """PLC 입출력 호출과 PLC를 쓰는 self 메서드 호출을 await 형태로 바꾸는 AST 변환기."""
    def __init__(self, names): self.names = names
    def visit_Lambda(self, node): return node
    def visit_FunctionDef(self, node): return node
    def visit_AsyncFunctionDef(self, node): return node
    def visit_Call(self, node):
        """호출 노드를 await self._async_actions.plc(...) 또는 invoke(...)로 바꾼다. messagebox.showerror는 취소 시 생략되는 버전으로 바꾼다."""
        node = self.generic_visit(node)
        f = node.func
        if not isinstance(f, ast.Attribute): return node
        if (isinstance(f.value, ast.Name) and f.value.id == 'messagebox'
                and f.attr == 'showerror'):
            # 사용자가 누른 STOP이 대기 중인 ON을 취소할 수 있다. 그때 기존 롤백 처리가
            # 모달 오류창 때문에 STOP을 붙잡지 않고 실행되도록 한다.
            return ast.copy_location(ast.Call(func=ast.Attribute(
                value=ast.Attribute(value=ast.Name(id='self', ctx=ast.Load()),
                    attr='_async_actions', ctx=ast.Load()),
                attr='showerror', ctx=ast.Load()), args=node.args, keywords=node.keywords), node)
        operation = None
        if (isinstance(f.value, ast.Attribute) and f.value.attr == 'plc_controller'
                and isinstance(f.value.value, ast.Name) and f.value.value.id == 'self'
                and f.attr in IO_METHODS):
            operation = 'plc'
        elif isinstance(f.value, ast.Name) and f.value.id == 'self' and f.attr in self.names:
            operation = 'invoke'
        if operation is None: return node
        call = ast.Call(func=ast.Attribute(value=ast.Attribute(value=ast.Name(id='self', ctx=ast.Load()),
            attr='_async_actions', ctx=ast.Load()), attr=operation, ctx=ast.Load()),
            args=[ast.Constant(f.attr), *node.args], keywords=node.keywords)
        return ast.copy_location(ast.Await(value=call), node)


def compile_actions(source, namespace, class_name='EquipmentUI'):
    """EquipmentUI 소스에서 PLC를 직접·간접으로 쓰는 메서드를 찾아 async 버전으로 컴파일해 돌려준다.

    EXCLUDED에 있는 메서드(초기화, 상태 읽기 스레드, 종료 처리 등)는 변환하지 않는다.
    """
    tree = ast.parse(source)
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == class_name)
    methods = {n.name:n for n in cls.body if isinstance(n, ast.FunctionDef)}
    calls = {}
    for name, node in methods.items():
        visitor = _Calls()
        for statement in node.body: visitor.visit(statement)
        calls[name] = visitor
    names = {name for name, visitor in calls.items() if visitor.io and name not in EXCLUDED}
    while True:
        more = names | {name for name, visitor in calls.items()
                        if name not in EXCLUDED and visitor.methods.intersection(names)}
        if more == names: break
        names = more
    generated = []
    for name in sorted(names):
        node = copy.deepcopy(methods[name])
        transformer = _AwaitCalls(names)
        body = [transformer.visit(statement) for statement in node.body]
        extra = ({'type_params': getattr(node, 'type_params', [])}
                 if 'type_params' in ast.AsyncFunctionDef._fields else {})
        generated.append(ast.AsyncFunctionDef(name=name, args=node.args, body=body,
            decorator_list=[], returns=node.returns, type_comment=node.type_comment, **extra))
    module = ast.fix_missing_locations(ast.Module(body=[
        ast.ImportFrom(module='__future__', names=[ast.alias(name='annotations')], level=0),
        *generated], type_ignores=[]))
    globals_copy = dict(namespace)
    exec(compile(module, '<nonblocking control actions>', 'exec'), globals_copy)
    return {name:globals_copy[name] for name in names}


class _AwaitPLC:
    """PLC 작업 Future를 코루틴에서 기다릴 수 있게 감싸는 객체."""
    def __init__(self, future): self.future = future
    def __await__(self):
        """Future를 _pump에 넘기고, 완료되면 결과를 돌려받는다."""
        result = yield self.future
        return result


class _Job:
    """대기열에 들어간 UI 제어 작업 1건."""
    def __init__(self, name, args, kwargs, can_start, urgent, key):
        self.name, self.args, self.kwargs = name, args, kwargs
        self.can_start, self.urgent, self.key = can_start, urgent, key
        self.future = Future()
        self.cancelled = False
        self.coroutine = None
        self.waiting = None
        self.selection_toggle = None


class UIActions:
    """UI 제어 작업 대기열과 실행기.

    변환된 메서드를 감싸서, UI 스레드에서 호출되면 대기열에 넣고 Tk after 타이머로
    한 단계씩 실행한다. 정지(STOP) 계열은 긴급 작업으로 맨 앞에 넣고 대기 중인 시작 작업을 취소한다.
    """
    def __init__(self, ui, compiled, on_error=None):
        """변환된 메서드들을 UI 객체의 원래 메서드 자리에 감싼 함수로 바꿔 끼운다."""
        self.ui, self.compiled = ui, compiled
        self.originals = {name:getattr(ui, name) for name in compiled}
        self.ui_thread = threading.get_ident()
        self.jobs = deque()
        self.current = None
        self.lock = threading.RLock()
        self.timer = None
        self.stepping = False
        self.closed = False
        self.on_error = on_error
        self.messages = type(ui).start_system.__globals__['messagebox']
        ui._async_actions = self
        for name in compiled:
            original = self.originals[name]
            @functools.wraps(original)
            def wrapper(*args, _name=name, _original=original, **kwargs):
                if threading.get_ident() != self.ui_thread:
                    return _original(*args, **kwargs)
                return self.submit(_name, *args, **kwargs)
            setattr(ui, name, wrapper)

    @classmethod
    def _load_controller_source(cls, source_path):
        """async 변환에 쓸 최신 EquipmentUI 소스를 읽는다.

        PyInstaller 단일 EXE 빌드에서는 소스를 데이터로 포함해야 한다:
        --add-data "Turbulence_controller.py;." 실행 시 sys._MEIPASS 아래에 풀린다.
        주의: EXE에서는 파일 이름이 'Turbulence_controller.py'로 고정되어 있다.
        """
        if getattr(sys, 'frozen', False):
            bundle_dir = getattr(sys, '_MEIPASS', None)
            if not bundle_dir:
                raise RuntimeError('PyInstaller extraction directory is unavailable.')
            source_path = Path(bundle_dir) / 'Turbulence_controller.py'
            if not source_path.is_file():
                raise RuntimeError(
                    'The controller source is missing from this EXE. '
                    'Rebuild with --add-data "Turbulence_controller.py;.".'
                )
        return Path(source_path).read_text(encoding='utf-8-sig')

    @classmethod
    def install(cls, ui, source_path):
        """UI 객체에 비차단 실행기를 설치하고 돌려준다."""
        original = type(ui).start_system
        compiled = compile_actions(cls._load_controller_source(source_path), original.__globals__)
        return cls(ui, compiled)

    def _kind(self, name, args, kwargs=None):
        """작업 이름과 인자로 (긴급 여부, 시작 계열 여부, 중복 합치기 키)를 판정한다."""
        urgent = name in ('stop_system', 'stop_oce_turbulence', 'stop_cooling_mode', 'finish_cooling_mode',
                          'stop_vapor_sequence', 'finish_vapor_dry_mode')
        can_start = name in ('start_system', 'start_oce_turbulence', 'start_cooling_mode',
                            'run_circulation_stage', 'start_circulation_cycle', 'click_circulation',
                            'click_system_select', 'click_fan', 'click_valve', 'click_vapor_device',
                            'click_zone', 'select_section', 'show_page', 'recall_control',
                            'start_vapor_sequence', 'start_vapor_dry_mode')
        key = None
        if name == 'on_button' and args:
            urgent = args[0] == 'stop'
            can_start = not urgent and (bool(args[1]) if len(args) > 1 else True)
            key = (name, args[0])
        elif name == 'click_system_select' and len(args) > 1:
            can_start = bool(args[1])
        elif name in ('click_fan', 'click_valve', 'click_vapor_device'):
            state_index = 3 if name == 'click_fan' else 2
            state = args[state_index] if len(args) > state_index else (kwargs or {}).get('state', True)
            can_start = bool(state)
        elif name == 'click_cooling_mode' and args:
            urgent, can_start = not bool(args[0]), bool(args[0])
            key = name
        elif name == 'apply_acm_ui_command' and args:
            cmd = args[0]
            urgent = bool(cmd.get('emergency_stop_active') or cmd.get('ibit_requested')
                          or (cmd.get('turbulence_cmd') == 0
                              and getattr(self.ui, '_last_oce_turbulence_cmd', None) != 0))
            can_start = (cmd.get('turbulence_cmd') == 1
                         or cmd.get('aerosol_supply_state') in (1, 2)) and not urgent
            # OCE 이산 상태 전환은 뒤에 오는 30Hz 상태 패킷이 덮어쓰지 않는다.
            # 연속 UI 상태만 작업 하나로 합친다.
            key = None if cmd.get('_oce_discrete_transition') else 'oce-ui-command'
        elif name in ('start_system', 'stop_system', 'start_oce_turbulence',
                      'stop_oce_turbulence', 'start_cooling_mode', 'stop_cooling_mode',
                      'start_vapor_recording'):
            key = name
        elif name == 'run_circulation_stage' and args:
            key = (name, args[0])
        return urgent, can_start, key

    def cancel_starts(self):
        """스레드 안전(Tk 호출 없음): 긴급 OCE 정지가 대기 중인 ON 작업을 무효화할 수 있게 한다."""
        with self.lock:
            if self.current is not None and self.current.can_start:
                self.current.cancelled = True
            keep = deque()
            for job in self.jobs:
                if job.can_start: job.future.cancel()
                else: keep.append(job)
            self.jobs = keep

    def submit(self, action_name, *args, **kwargs):
        """제어 작업을 대기열에 넣고 Future를 돌려준다.

        같은 키의 작업이 이미 대기 중이면 인자만 최신으로 바꾼다. 전원차단 금지 중에는 시작 작업을 거부한다.
        """
        name = action_name
        if name == 'start_vapor_recording':
            # 클릭 시점의 세대 번호를 잡아 둔다(대기열에서 기다리기 전에).
            kwargs.setdefault('_request_generation', getattr(self.ui, '_vapor_recording_generation', 0))
        urgent, can_start, key = self._kind(name, args, kwargs)
        selection_toggle = None
        if name == 'click_system_select' and len(args) > 1:
            selection_toggle = (self.ui.system_select_buttons[int(args[0])-1], bool(args[1]))
        elif (name == 'on_button' and len(args) > 1
              and str(args[0]).startswith('system')):
            number = int(str(args[0]).replace('system', ''))
            selection_toggle = (self.ui.system_select_buttons[number-1], bool(args[1]))
        with self.lock:
            if self.closed or (can_start and self.ui.plc_controller._powerdown_command_inhibit.is_set()):
                result = Future(); result.cancel(); return result
            if urgent: self.cancel_starts()
            if name == 'apply_acm_ui_command' and args and args[0].get('_oce_discrete_transition'):
                # 새로 받은 물리적 상태 전환은 *이전* 연속 UI 스냅샷을 대체한다.
                # 단, 전환 이벤트 자체는 지우지 않는다.
                keep = deque()
                for pending in self.jobs:
                    if pending.key == 'oce-ui-command':
                        pending.future.cancel()
                    else:
                        keep.append(pending)
                self.jobs = keep
            # Tk 토글 버튼은 호출 전에 이미 상태가 바뀐다. 대기 중인 선택 변경이
            # 진행 중인 START의 조건을 바꾸지 않도록 되돌려 둔다.
            if selection_toggle is not None and (self.current is not None or self.jobs):
                selection_toggle[0].set_state(not selection_toggle[1])
            if key is not None:
                for job in self.jobs:
                    if job.key == key:
                        job.args, job.kwargs = args, kwargs
                        job.can_start = can_start
                        job.selection_toggle = selection_toggle
                        return job.future
                if (name != 'apply_acm_ui_command' and self.current is not None
                        and self.current.key == key and not self.current.cancelled):
                    return self.current.future
            job = _Job(name, args, kwargs, can_start, urgent, key)
            job.selection_toggle = selection_toggle
            (self.jobs.appendleft if urgent else self.jobs.append)(job)
        self._schedule(0)
        return job.future

    def cancel_recording_starts(self):
        """기록 정지 시 대기 중이거나 이미 실행 중인 기록 시작 작업을 모두 무효화한다."""
        with self.lock:
            if self.current is not None and self.current.name == 'start_vapor_recording':
                self.current.cancelled = True
            keep = deque()
            for job in self.jobs:
                if job.name == 'start_vapor_recording': job.future.cancel()
                else: keep.append(job)
            self.jobs = keep

    def _schedule(self, delay=20):
        """다음 _pump 실행을 예약한다."""
        if self.timer is None and not self.closed:
            self.timer = self.ui.after(delay, self._pump)

    def showerror(self, *args, **kwargs):
        """현재 작업이 취소되지 않았을 때만 오류 대화상자를 띄운다."""
        if self.current is None or not self.current.cancelled:
            return self.messages.showerror(*args, **kwargs)

    async def invoke(self, action_name, *args, **kwargs):
        """변환된 메서드(또는 외부에서 바꿔 끼운 원래 메서드)를 실행한다."""
        name = action_name
        original = self.originals[name]
        # 테스트나 애플리케이션이 명시적으로 바꿔 끼운 메서드는 컴파일본 대신 그대로 쓴다.
        if getattr(original, '__self__', None) is not self.ui:
            value = original(*args, **kwargs)
            return await value if inspect.isawaitable(value) else value
        return await self.compiled[name](self.ui, *args, **kwargs)

    def plc(self, method, *args, **kwargs):
        """PLC 작업을 큐에 넣고 기다릴 객체를 돌려준다. 비상 관련 ON 명령에는 취소·외부정지 확인 가드를 붙인다."""
        from Plc_control import EMERGENCY_ON_COMMAND_ADDRESSES
        job = self.current
        guard = None
        if (method == 'set_device' and len(args) >= 2 and int(args[1]) == 1
                and str(args[0]).upper() in EMERGENCY_ON_COMMAND_ADDRESSES):
            def guard():
                busy = getattr(self.ui.plc_controller, '_external_stop_pending', None)
                return (not self.closed and not job.cancelled
                        and not (busy is not None and busy.is_set()))
        return _AwaitPLC(self.ui.plc_controller.submit(method, *args, guard=guard, **kwargs))

    def _pump(self):
        """현재 작업 코루틴을 한 단계 진행한다. PLC Future가 끝나야 다음 단계로 넘어간다."""
        self.timer = None
        if self.closed: return
        if self.stepping:
            self._schedule(); return
        self.stepping = True
        try:
            with self.lock:
                if self.current is None and self.jobs:
                    self.current = self.jobs.popleft()
                    if self.current.selection_toggle is not None:
                        button, desired = self.current.selection_toggle
                        button.set_state(desired)
                    self.current.coroutine = self.invoke(self.current.name,
                        *self.current.args, **self.current.kwargs)
                job = self.current
            if job is None: return
            if job.waiting is not None and not job.waiting.done(): return
            try:
                if job.waiting is None:
                    waiting = job.coroutine.send(None)
                else:
                    completed = job.waiting
                    job.waiting = None
                    try: value = completed.result()
                    except BaseException as exc: waiting = job.coroutine.throw(exc)
                    else: waiting = job.coroutine.send(value)
                if not isinstance(waiting, Future):
                    raise TypeError('Control action yielded a non-PLC future')
                job.waiting = waiting
            except StopIteration as result:
                job.future.set_result(result.value)
                with self.lock: self.current = None
            except BaseException as exc:
                job.future.set_exception(exc)
                with self.lock: self.current = None
                if self.on_error is not None: self.on_error(exc)
                else:
                    from tkinter import messagebox
                    messagebox.showerror('제어 오류', str(exc))
        finally:
            self.stepping = False
            if self.current is not None or self.jobs: self._schedule()

    def close(self):
        """모든 작업을 취소하고 실행기를 닫는다."""
        with self.lock:
            self.closed = True
            self.cancel_starts()
            for job in self.jobs: job.future.cancel()
            self.jobs.clear()
        if self.timer is not None:
            self.ui.after_cancel(self.timer)
            self.timer = None
        if self.current is not None:
            self.current.coroutine.close()
            self.current.future.cancel()
            self.current = None


class GraphRefresh:
    """샘플은 모두 유지하되, 비용이 큰 Canvas 다시 그리기는 interval_ms마다 한 번으로 합친다."""
    def __init__(self, ui, draw, interval_ms=100):
        self.ui, self.draw, self.interval_ms = ui, draw, interval_ms
        self.job = None
        self.closed = False
    def request(self):
        """다시 그리기를 요청한다(이미 예약돼 있으면 무시)."""
        if self.job is None and not self.closed:
            self.job = self.ui.after(self.interval_ms, self._draw)
    def _draw(self):
        """예약된 다시 그리기를 실행한다."""
        self.job = None
        if not self.closed: self.draw()
    def close(self):
        """예약을 취소하고 닫는다."""
        self.closed = True
        if self.job is not None:
            self.ui.after_cancel(self.job)
            self.job = None


class BackgroundFiles:
    """CSV 내보내기 같은 파일 작업을 별도 작업 스레드에서 실행하고, 끝나면 UI 스레드에서 success/failure를 호출한다."""
    def __init__(self, ui):
        from acm_side import SerialPLCJobs
        self.ui = ui
        self.worker = SerialPLCJobs('CSV-Export')
        self.jobs = []
        self.timer = None
        self.closed = False
    @property
    def pending(self): return any(not future.done() for future, _, _ in self.jobs)
    def submit(self, function, success, failure):
        """파일 작업을 제출한다."""
        if self.closed: return
        self.jobs.append((self.worker.submit(function), success, failure))
        if self.timer is None: self.timer = self.ui.after(50, self._poll)
    def _poll(self):
        """완료된 파일 작업을 확인해 콜백을 호출한다(50ms 주기)."""
        self.timer = None
        keep = []
        for future, success, failure in self.jobs:
            if not future.done(): keep.append((future, success, failure)); continue
            try: future.result()
            except Exception as exc:
                if not self.closed: failure(exc)
            else:
                if not self.closed: success()
        self.jobs = keep
        if self.jobs: self.timer = self.ui.after(50, self._poll)
    def close(self):
        """새 작업을 막고 진행 중인 내보내기가 끝날 때까지 기다린 뒤 닫는다."""
        # 진행 중인 내보내기는 프로그램 종료 전에 끝까지 완료한다.
        self.closed = True
        self.worker.close()
