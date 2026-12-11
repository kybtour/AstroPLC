# -*- coding: utf-8 -*-
# [2026-11-20] 수증기모듈 UI 및 운전 시퀀스 변경 이력
# 변경 줄 번호는 이 파일 최종본(상단 주석 포함) 기준.
# 실제 PLC 출력 및 안전 인터록은 현장 PLC 래더/도면과 반드시 대조하십시오.
# 주요 변경 함수:
# - _kind: 185~222행
# 기타: 이력에 열거되지 않은 연계 수정 사항도 있습니다.
# -------------------------------------------------------------
"""Nonblocking execution of the existing UI control functions.

The control source is compiled into coroutines by replacing only PLC waits and
calls to their callers with await. Branches, command order and error handling
remain in the original functions; Tk work continues on the owning UI thread.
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
    def __init__(self):
        self.methods = set()
        self.io = False
    def visit_Lambda(self, node): pass
    def visit_FunctionDef(self, node): pass
    def visit_AsyncFunctionDef(self, node): pass
    def visit_Call(self, node):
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
    def __init__(self, names): self.names = names
    def visit_Lambda(self, node): return node
    def visit_FunctionDef(self, node): return node
    def visit_AsyncFunctionDef(self, node): return node
    def visit_Call(self, node):
        node = self.generic_visit(node)
        f = node.func
        if not isinstance(f, ast.Attribute): return node
        if (isinstance(f.value, ast.Name) and f.value.id == 'messagebox'
                and f.attr == 'showerror'):
            # A user-requested STOP can cancel a pending ON. Its existing
            # rollback must run without a modal error holding up that STOP.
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
    def __init__(self, future): self.future = future
    def __await__(self):
        result = yield self.future
        return result


class _Job:
    def __init__(self, name, args, kwargs, can_start, urgent, key):
        self.name, self.args, self.kwargs = name, args, kwargs
        self.can_start, self.urgent, self.key = can_start, urgent, key
        self.future = Future()
        self.cancelled = False
        self.coroutine = None
        self.waiting = None
        self.selection_toggle = None


class UIActions:
    def __init__(self, ui, compiled, on_error=None):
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
        """Load the latest EquipmentUI source for the unchanged async transformer.

        In a PyInstaller onefile build, the source must be added as data with
        --add-data "Turbulence_controller.py;.". PyInstaller extracts it under
        sys._MEIPASS at runtime; no generated ui_async_embedded module is needed.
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
        original = type(ui).start_system
        compiled = compile_actions(cls._load_controller_source(source_path), original.__globals__)
        return cls(ui, compiled)

    def _kind(self, name, args, kwargs=None):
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
            # Discrete OCE transitions are never overwritten by later 30Hz
            # status packets. Continuous UI states still coalesce to one job.
            key = None if cmd.get('_oce_discrete_transition') else 'oce-ui-command'
        elif name in ('start_system', 'stop_system', 'start_oce_turbulence',
                      'stop_oce_turbulence', 'start_cooling_mode', 'stop_cooling_mode',
                      'start_vapor_recording'):
            key = name
        elif name == 'run_circulation_stage' and args:
            key = (name, args[0])
        return urgent, can_start, key

    def cancel_starts(self):
        """Thread-safe: no Tk calls, so urgent OCE stop can invalidate queued ON."""
        with self.lock:
            if self.current is not None and self.current.can_start:
                self.current.cancelled = True
            keep = deque()
            for job in self.jobs:
                if job.can_start: job.future.cancel()
                else: keep.append(job)
            self.jobs = keep

    def submit(self, action_name, *args, **kwargs):
        name = action_name
        if name == 'start_vapor_recording':
            # Capture at the click, before this request can wait in the queue.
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
                # A newly received physical transition supersedes any *older*
                # continuous UI snapshot; do not remove transition events.
                keep = deque()
                for pending in self.jobs:
                    if pending.key == 'oce-ui-command':
                        pending.future.cancel()
                    else:
                        keep.append(pending)
                self.jobs = keep
            # A Tk toggle changes its state before calling us. Keep a queued
            # selection from changing the conditions of an in-flight START.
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
        """STOP recording invalidates both queued and already waiting STARTs."""
        with self.lock:
            if self.current is not None and self.current.name == 'start_vapor_recording':
                self.current.cancelled = True
            keep = deque()
            for job in self.jobs:
                if job.name == 'start_vapor_recording': job.future.cancel()
                else: keep.append(job)
            self.jobs = keep

    def _schedule(self, delay=20):
        if self.timer is None and not self.closed:
            self.timer = self.ui.after(delay, self._pump)

    def showerror(self, *args, **kwargs):
        if self.current is None or not self.current.cancelled:
            return self.messages.showerror(*args, **kwargs)

    async def invoke(self, action_name, *args, **kwargs):
        name = action_name
        original = self.originals[name]
        # Keep explicit test/application overrides rather than compiling through them.
        if getattr(original, '__self__', None) is not self.ui:
            value = original(*args, **kwargs)
            return await value if inspect.isawaitable(value) else value
        return await self.compiled[name](self.ui, *args, **kwargs)

    def plc(self, method, *args, **kwargs):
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
    """Keep all samples while coalescing expensive Canvas redraws."""
    def __init__(self, ui, draw, interval_ms=100):
        self.ui, self.draw, self.interval_ms = ui, draw, interval_ms
        self.job = None
        self.closed = False
    def request(self):
        if self.job is None and not self.closed:
            self.job = self.ui.after(self.interval_ms, self._draw)
    def _draw(self):
        self.job = None
        if not self.closed: self.draw()
    def close(self):
        self.closed = True
        if self.job is not None:
            self.ui.after_cancel(self.job)
            self.job = None


class BackgroundFiles:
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
        if self.closed: return
        self.jobs.append((self.worker.submit(function), success, failure))
        if self.timer is None: self.timer = self.ui.after(50, self._poll)
    def _poll(self):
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
        # An active export finishes before the application closes.
        self.closed = True
        self.worker.close()
