# Copyright 2026 Akiba <dev@akiba.at>
#
# Permission is hereby granted, free of charge, to any person
# obtaining a copy of this software and associated documentation files
# (the "Software"), to deal in the Software without restriction,
# including without limitation the rights to use, copy, modify, merge,
# publish, distribute, sublicense, and/or sell copies of the Software,
# and to permit persons to whom the Software is furnished to do so,
# subject to the following conditions:
#
# The above copyright notice and this permission notice shall be
# included in all copies or substantial portions of the Software.
#
# THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND,
# EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF
# MERCHANTABILITY, FITNESS FOR A PARTICULAR PURPOSE AND
# NONINFRINGEMENT. IN NO EVENT SHALL THE AUTHORS OR COPYRIGHT HOLDERS BE
# LIABLE FOR ANY CLAIM, DAMAGES OR OTHER LIABILITY, WHETHER IN AN ACTION
# OF CONTRACT, TORT OR OTHERWISE, ARISING FROM, OUT OF OR IN CONNECTION
# WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE SOFTWARE.

import ast
import collections
import dataclasses
import inspect
import math
import os
import threading
import traceback
from collections.abc import Callable
from enum import Enum
from functools import partial
from types import FrameType, ModuleType
from typing import Any

import renpy

from . import remote
from .breakpoints import Breakpoint, BreakpointManager
from .formatting import format_value, get_statement_text
from .monitor import PythonMonitor
from .script_index import get_index, normalize_path
from .variables import VariableInspector, set_local


def _same_path(a: str, b: str) -> bool:
    return os.path.normcase(normalize_path(a)) == os.path.normcase(normalize_path(b))


class DebuggerState(Enum):
    DISCONNECTED = "disconnected"
    RUNNING = "running"
    PAUSED = "paused"


class StepMode(Enum):
    INTO = "into"
    OVER = "over"
    OUT = "out"


@dataclasses.dataclass(slots=True)
class Step:
    """
    Decides where the game stops next.
    """

    reason: str = "step"

    # The deepest statement to stop at, or None for any.
    depth: tuple[int, int] | None = None

    # The Python frames to stop in, or None for any.
    frames: set[FrameType] | None = None

    # True if the step may stop in screens and actions.
    interacting: bool = False


def take_snapshot(value, _seen: dict[int, Any] | None = None):
    """
    Copies containers recursively so changes inside them can be detected.
    Memoizes visited containers by identity to avoid exponential blowup on DAGs
    and handle reference cycles cleanly.
    """

    if _seen is None:
        _seen = {}

    if isinstance(value, (list, dict, set, tuple)):
        if isinstance(value, set):
            return set(value)
        obj_id = id(value)
        if obj_id in _seen:
            return _seen[obj_id]
        if isinstance(value, list):
            copy: list[Any] = []
            _seen[obj_id] = copy
            copy.extend(take_snapshot(v, _seen) for v in value)
            return copy
        if isinstance(value, dict):
            copy_dict: dict[Any, Any] = {}
            _seen[obj_id] = copy_dict
            for k, v in value.items():
                copy_dict[k] = take_snapshot(v, _seen)
            return copy_dict
        # Tuples are immutable; guard cycles via placeholder sentinel.
        _seen[obj_id] = value
        result = tuple(take_snapshot(v, _seen) for v in value)
        _seen[obj_id] = result
        return result

    return value


def _values_equal(a, b, _seen: set[tuple[int, int]] | None = None) -> bool:
    if a is b:
        return True
    if isinstance(a, bool) != isinstance(b, bool):
        return False
    if isinstance(a, float) and isinstance(b, float) and math.isnan(a) and math.isnan(b):
        return True
    if (
        (isinstance(a, list) and isinstance(b, list))
        or (isinstance(a, dict) and isinstance(b, dict))
        or (isinstance(a, tuple) and isinstance(b, tuple))
    ):
        if _seen is None:
            _seen = set()
        pair = (id(a), id(b))
        if pair in _seen:
            return True
        _seen.add(pair)
        if isinstance(a, (list, tuple)):
            return len(a) == len(b) and all(_values_equal(x, y, _seen) for x, y in zip(a, b))
        return a.keys() == b.keys() and all(_values_equal(a[k], b[k], _seen) for k in a)
    try:
        return bool(a == b)
    except (*renpy.game.CONTROL_EXCEPTIONS, renpy.display.core.EndInteraction):
        raise
    except Exception:
        return a is b


class DebuggerCore:
    """
    Connects the debug server to the running game.
    """

    def __init__(self):
        self.state = DebuggerState.DISCONNECTED

        self._pause_event = threading.Event()
        self._pause_event.set()
        self._wake_event = threading.Event()
        self._lock = threading.RLock()

        self.breakpoint_manager = BreakpointManager()
        self.variable_inspector = VariableInspector()
        self._monitor = PythonMonitor(self._is_game_file, self._on_python_line, self._on_python_raise)

        self._dap_server: Any = None

        self.current_node: Any | None = None

        # The Python frame the game is stopped in, if any.
        self._current_frame: FrameType | None = None

        # Maps stack frame ids to Python frames.
        self._frames: dict[int, FrameType | None] = {}

        self._step: Step | None = None
        self._run_to: tuple[str, int, str | None, tuple[int, int], bool] | None = None

        # Queued actions to run on the main thread.
        self._pending: collections.deque[Callable[[], None]] = collections.deque()

        # True while the debugger itself runs game code.
        self._evaluating = False

        # True until a followed line is shown.
        self._following = False

        # The last (file, line) sent to the editor via renpyLocation.
        self._last_location: tuple[str, int] | None = None

        self._break_on_raised = False
        self._break_on_uncaught = True
        self._current_exception: BaseException | None = None
        self._last_exception: BaseException | None = None
        self._exception_mode = "always"

        self._function_breakpoints: dict[str, Breakpoint] = {}

        # Maps watched variables to their id, condition and last value.
        self._watchpoints: dict[str, dict] = {}

        self._pending_quit = False
        self._quitting = False
        self._reloading = False

        self._shutdown_requested = False

        # True if debugger fast-skipping is active (e.g. for "Run to Line").
        self._skipping = False

        self._game_files: dict[str, bool] = {}
        self._goto_targets: dict[int, str] = {}

    def _update(self, restart: bool = True) -> None:
        with self._lock:
            attached = self.state != DebuggerState.DISCONNECTED and not self._reloading
            lines = (
                self.breakpoint_manager.has_breakpoints()
                or self._run_to is not None
                or (self._step is not None and self._step.frames != set())
            )
            self._monitor.watch(attached and lines, attached and self._break_on_raised, restart=restart)

    def attach(self, dap_server) -> None:
        """
        Starts listening for events once a client connects.
        """

        with self._lock:
            self._dap_server = dap_server
            self.state = DebuggerState.RUNNING
            self._last_location = None
            self._pause_event.set()
            self._wake_event.set()
            if not self._reloading:
                self._register_hooks()

        self._update()

    def detach(self) -> None:
        """
        Detaches when a debug client disconnects.
        """

        with self._lock:
            self._dap_server = None
            self.state = DebuggerState.DISCONNECTED
            self._step = None
            self._run_to = None
            self._pending.clear()
            self._last_location = None
            self._break_on_raised = False
            self._break_on_uncaught = True
            self._following = False
            renpy.session.pop(renpy.warp.FOLLOW_AFTER_RELOAD, None)
            self._current_exception = None
            self._last_exception = None
            self.current_node = None
            self._game_files = {}
            self._function_breakpoints = {}
            self._watchpoints = {}
            self._goto_targets.clear()
            if self._skipping:
                renpy.display.behavior.debugger_skip = False
                self._skipping = False

            if not self._pending_quit:
                self._unregister_hooks()
            self.variable_inspector.clear_references()
            # Clients send their breakpoints when they connect.
            self.breakpoint_manager.clear_all()
            self._update()
            self._pause_event.set()
            self._wake_event.set()

    def terminate(self) -> None:
        """
        Quits the game on its main thread, from any thread.
        """

        self._pending_quit = True
        server = self._dap_server
        if server is not None:
            server.request_shutdown()
        self._invoke(self._check_pending_quit)
        self.detach()

    def shutdown(self) -> None:
        """
        Stops the debugger and releases its monitoring hooks.
        """

        self._shutdown_requested = True
        self.detach()
        self._monitor.close()
        self._unregister_hooks()

    def _before_reload(self) -> None:
        with self._lock:
            self._reloading = True
            self._monitor.watch(False, False)
            self._unregister_hooks()

    def _refresh_function_breakpoints(self) -> list[Breakpoint]:
        script = renpy.game.script
        changed: list[Breakpoint] = []
        with self._lock:
            old_fn_bps = list(self._function_breakpoints.items())
            new_fn_bps = {}
            for name, bp in old_fn_bps:
                node = script.namemap.get(name) if script is not None else None
                if node is not None:
                    new_file = normalize_path(node.filename)
                    new_line = node.linenumber
                    if (new_file, new_line, True) != (bp.file, bp.line, bp.verified):
                        bp.file = new_file
                        bp.line = new_line
                        bp.verified = True
                        changed.append(bp)
                    new_fn_bps[name] = bp
                else:
                    bp.verified = False
                    changed.append(bp)
            self._function_breakpoints = new_fn_bps
        return changed

    def _on_reload(self) -> None:
        with self._lock:
            self._reloading = False
            self.current_node = None
            self._step = None
            self._run_to = None
            self._pending.clear()
            self._last_location = None
            self._following = False
            self._current_exception = None
            self._last_exception = None
            removed_watchpoints = [wp["id"] for wp in self._watchpoints.values()]
            self._watchpoints.clear()
            self._game_files = {}
            self._goto_targets.clear()

        self._stop_skipping()
        self.variable_inspector.clear_references()

        if self.state != DebuggerState.DISCONNECTED:
            self._register_hooks()

        for wp_id in removed_watchpoints:
            self._send_event("breakpoint", {"reason": "removed", "breakpoint": {"id": wp_id, "verified": False}})

        self.move_breakpoints()

    def move_breakpoints(self) -> None:
        """
        Moves breakpoints to lines the current script can run.
        """

        for bp in self._refresh_function_breakpoints():
            self._send_event("breakpoint", {"reason": "changed", "breakpoint": bp.to_dap()})
        for bp in self.breakpoint_manager.resolve_again(get_index().resolve_line):
            self._send_event("breakpoint", {"reason": "changed", "breakpoint": bp.to_dap()})
        self._update()

    def _register_hooks(self) -> None:
        renpy.display.core._debugger_start_interact = self._on_interact
        renpy.execution._debugger_pre_statement = self._on_statement
        renpy.execution._debugger_uncaught_exception = self._on_uncaught_exception

    def _unregister_hooks(self) -> None:
        if renpy.display.core._debugger_start_interact == self._on_interact:
            renpy.display.core._debugger_start_interact = None
        if renpy.execution._debugger_pre_statement == self._on_statement:
            renpy.execution._debugger_pre_statement = None
        if renpy.execution._debugger_uncaught_exception == self._on_uncaught_exception:
            renpy.execution._debugger_uncaught_exception = None

    def _send_event(self, event: str, body) -> None:
        server = self._dap_server
        if server is not None:
            server.send_event(event, body)

    def show_output(self, output: str, **body) -> None:
        """
        Shows text in the editor's debug console.
        """

        self._send_event("output", {"category": "console", "output": output + "\n", **body})

    def _invoke(self, function):
        interface = renpy.display.interface
        if interface is not None:
            with interface.invoke_lock:
                interface.invoke_queue.append((function, (), {}))
            interface.post_time_event()

    def _schedule(self, function: Callable[[], None]) -> None:
        with self._lock:
            self._pending.append(function)
            paused = self.state == DebuggerState.PAUSED

        if paused:
            self.resume()
        else:
            self._invoke(self._run_pending)

    def _run_pending(self) -> None:
        while True:
            with self._lock:
                if not self._pending:
                    return
                function = self._pending.popleft()

            function()

    def _check_pending_quit(self) -> None:
        # The "quit" label may run statements and interactions itself.
        if not self._pending_quit or self._quitting:
            return

        self._quitting = True
        try:
            renpy.exports.quit()
        finally:
            self._quitting = False
            self._pending_quit = False
            with self._lock:
                if self.state == DebuggerState.DISCONNECTED:
                    self._unregister_hooks()

    def set_exception_breakpoints(self, break_on_raised: bool, break_on_uncaught: bool) -> None:
        """
        Configures exception breakpoints.
        """

        with self._lock:
            self._break_on_raised = break_on_raised
            self._break_on_uncaught = break_on_uncaught
        self._update()

    def _on_python_raise(self, frame: FrameType, exception: BaseException) -> None:
        # Ignore Ren'Py control flow and internal display/SL2 signaling exceptions.
        if remote.is_control_exception(exception) or isinstance(
            exception,
            (
                renpy.display.core.IgnoreEvent,
                renpy.sl2.slast.SLForException,
                renpy.display.layout.IgnoreLayers,
                renpy.display.tts.TTSRoot,
            ),
        ):
            return

        if not self._can_stop() or exception is self._last_exception:
            return

        self._stop_at_exception(exception, frame, "always")

    def _on_uncaught_exception(self, exception: Exception) -> None:
        self._following = False
        with self._lock:
            had_run_to = self._run_to is not None
            self._run_to = None
        self._stop_skipping()
        if had_run_to:
            self._update(restart=False)
        if not self._break_on_uncaught or not self._can_stop() or exception is self._last_exception:
            return

        frame = None
        tb = exception.__traceback__

        while tb:
            if self._is_game_file(tb.tb_frame.f_code.co_filename):
                frame = tb.tb_frame
            tb = tb.tb_next

        self._stop_at_exception(exception, frame, "unhandled")

    def _stop_at_exception(self, exception: BaseException, frame: FrameType | None, mode: str) -> None:
        self._last_exception = exception
        self._current_exception = exception
        self._exception_mode = mode

        try:
            self._stop(
                "exception",
                frame=frame,
                description=type(exception).__name__,
                text=f"{type(exception).__name__}: {exception}",
            )
        finally:
            self._current_exception = None

    def get_exception_info(self) -> dict | None:
        """
        Gets information about the current exception.
        """

        exception = self._current_exception

        if exception is None:
            return None

        name = type(exception).__name__

        return {
            "exceptionId": name,
            "description": str(exception),
            "breakMode": self._exception_mode,
            "details": {
                "message": str(exception),
                "typeName": name,
                "fullTypeName": f"{type(exception).__module__}.{name}",
                "stackTrace": "".join(traceback.format_exception(exception)),
            },
        }

    def _can_stop(self) -> bool:
        return (
            self.state == DebuggerState.RUNNING
            and not self._evaluating
            and not self._following
            and not renpy.display.predict.predicting
        )

    def _on_interact(self) -> None:
        self._following = False
        self._last_exception = None
        self._send_location()

    def _send_location(self) -> None:
        if self.state == DebuggerState.DISCONNECTED:
            return

        node = self.current_node or self._get_context_node()
        if node is None or not self._is_game_file(node.filename) or not node.linenumber:
            return

        location = (normalize_path(node.filename), node.linenumber)
        if location == self._last_location:
            return

        self._last_location = location
        self._send_event("renpyLocation", {"file": location[0], "line": location[1]})

    def _should_step_statement(self, filename: str) -> bool:
        step = self._step
        if step is None or (step.depth is not None and self._get_depth() > step.depth):
            return False

        # Steps skip Ren'Py's own statements.
        return step.reason != "step" or self._is_game_file(filename)

    def _statement_stop(self, node) -> tuple[str, int | None] | None:
        if self._function_breakpoints:
            bp = self._function_breakpoints.get(node.name)
            if bp and self._check_breakpoint(bp):
                return "function breakpoint", bp.id

        # A call ends with statements on its own line.
        if (
            self._function_breakpoints or self.breakpoint_manager.has_breakpoints() or self._step is not None
        ) and isinstance(node, (renpy.ast.Label, renpy.ast.Pass)) and node.name in get_index().call_returns:
            return None

        filename = node.filename
        line = node.linenumber

        if self.breakpoint_manager.has_breakpoints():
            for bp in self.breakpoint_manager.check_breakpoints(filename, line):
                if self._check_breakpoint(bp):
                    return "breakpoint", bp.id

        run_to = self._run_to
        if run_to is not None:
            if self._is_run_to(filename, line, run_to):
                return "goto", None
            guard_label, base_depth, cancel_on_statement = run_to[2], run_to[3], run_to[4]
            depth = self._get_depth()
            should_cancel = cancel_on_statement or depth < base_depth
            if not should_cancel and guard_label is not None and depth <= base_depth:
                current_label = get_index().get_label(filename, line)
                if current_label != guard_label and not (
                    current_label is not None and current_label.startswith(guard_label + ".")
                ):
                    should_cancel = True
            if should_cancel:
                self._run_to = None
                self._stop_skipping()
                self._update(restart=False)

        step = self._step
        if step is not None and self._should_step_statement(filename):
            return step.reason, None

        if self._watchpoints and (wp := self._check_watchpoints()):
            return "data breakpoint", wp["id"]

        return None

    def _on_statement(self, node) -> None:
        if self._pending_quit:
            self._check_pending_quit()

        if self.state != DebuggerState.RUNNING or self._evaluating:
            return

        self.current_node = node
        self._last_exception = None

        if self._pending:
            self._run_pending()

        if self._following:
            return

        if (stop := self._statement_stop(node)) is not None:
            self._stop(*stop)

    def _should_step_python(self, frame: FrameType) -> bool:
        step = self._step
        if step is None or (step.frames is not None and frame not in step.frames):
            return False

        return step.interacting or not self._is_interacting(frame)

    def _on_python_line(self, frame: FrameType, line: int) -> bool:
        filename = frame.f_code.co_filename
        bps = self.breakpoint_manager.check_breakpoints(filename, line)

        if not bps and self._step is None and self._run_to is None:
            return False

        if not self._can_stop():
            return True

        # The statement hook has already handled the statement's own line.
        node = self.current_node
        if (
            node is not None
            and frame.f_code.co_name == "<module>"
            and line == node.linenumber
            and _same_path(filename, node.filename)
        ):
            return True

        for bp in bps:
            if self._check_breakpoint(bp, frame):
                self._stop("breakpoint", bp.id, frame)
                return True

        run_to = self._run_to
        step = self._step
        if run_to is not None and self._is_run_to(filename, line, run_to):
            self._stop("goto", frame=frame)
        elif step is not None and self._should_step_python(frame):
            self._stop(step.reason, frame=frame)

        return True

    def _is_run_to(self, filename: str, line: int, run_to) -> bool:
        path, target = run_to[0], run_to[1]
        return line == target and os.path.normcase(normalize_path(filename)) == path

    def _is_interacting(self, frame: FrameType | None) -> bool:
        codes = (
            renpy.display.core.Interface.interact.__code__,
            renpy.display.screen.ScreenDisplayable.update.__code__,
        )

        while frame:
            if frame.f_code in codes:
                return True
            frame = frame.f_back

        return False

    def _get_depth(self) -> tuple[int, int]:
        contexts = renpy.game.contexts
        return len(contexts), len(contexts[-1].return_stack) if contexts else 0

    def _check_breakpoint(self, bp: Breakpoint, frame: FrameType | None = None) -> bool:
        if bp.condition:
            try:
                if not self.call_unstopped(self.evaluate, bp.condition, frame):
                    return False
            except (*renpy.game.CONTROL_EXCEPTIONS, renpy.display.core.EndInteraction):
                raise
            except Exception as e:
                self.show_output(f"Condition of the breakpoint on line {bp.line} failed: {e}")
                return False

        bp.hit_count += 1

        if not bp.matches_hit_count():
            return False

        if bp.log_message:
            self._log_breakpoint_message(bp, frame)
            return False

        return True

    def _log_breakpoint_message(self, bp: Breakpoint, frame: FrameType | None) -> None:
        text = bp.log_message or ""
        parts = []
        i = 0
        n = len(text)
        while i < n:
            ch = text[i]
            if ch == "{":
                if i + 1 < n and text[i + 1] == "{":
                    parts.append("{")
                    i += 2
                    continue
                depth = 1
                j = i + 1
                quote = None
                while j < n and depth > 0:
                    c = text[j]
                    if quote is not None:
                        if c == "\\":
                            j += 2
                            continue
                        if c == quote:
                            quote = None
                    elif c in ("'", '"'):
                        quote = c
                    elif c == "{":
                        depth += 1
                    elif c == "}":
                        depth -= 1
                    j += 1
                if depth == 0:
                    expr = text[i + 1 : j - 1]
                    try:
                        parts.append(str(self.call_unstopped(self.evaluate, expr, frame)))
                    except (*renpy.game.CONTROL_EXCEPTIONS, renpy.display.core.EndInteraction):
                        raise
                    except Exception as e:
                        parts.append(f"<{expr}: {e}>")
                    i = j
                    continue
            elif ch == "}" and i + 1 < n and text[i + 1] == "}":
                parts.append("}")
                i += 2
                continue
            parts.append(ch)
            i += 1
        self.show_output(f"[Logpoint] {''.join(parts)}", source={"path": bp.file}, line=bp.line)

    def _stop(
        self, reason: str, breakpoint_id: int | None = None, frame: FrameType | None = None, **body
    ) -> None:
        if self._shutdown_requested:
            return

        with self._lock:
            if self.state != DebuggerState.RUNNING:
                return

            self.state = DebuggerState.PAUSED
            self._pause_event.clear()

        self._step = None
        self._run_to = None
        self._current_frame = frame
        self._stop_skipping()

        body.update(reason=reason, threadId=1, allThreadsStopped=True)
        if breakpoint_id is not None:
            body["hitBreakpointIds"] = [breakpoint_id]
        self._send_event("stopped", body)
        self._send_location()

        try:
            self._wait_for_resume()
        finally:
            # Time spent paused at a breakpoint must not trip infinite-loop detection.
            renpy.execution.not_infinite_loop(60)

            # Code from the debug console can jump elsewhere.
            if self.state == DebuggerState.PAUSED:
                self.resume()

            self._current_frame = None
            self._frames = {}
            self.variable_inspector.clear_references()

        self._check_pending_quit()
        self._run_pending()

    def _wait_for_resume(self) -> None:
        on_main = threading.current_thread() is threading.main_thread()
        remote.add_wake_event(self._wake_event)
        try:
            while not self._pause_event.is_set():
                self._wake_event.clear()
                if on_main and renpy.display.interface is not None:
                    try:
                        renpy.pygame.event.pump()
                    except (AttributeError, renpy.pygame.error):
                        pass
                remote.run_calls()
                self._run_pending()
                with self._lock:
                    server = self._dap_server
                    should_detach = not self._pause_event.is_set() and (server is None or not server.is_connected)

                if should_detach:
                    self.detach()
                    break

                if not self._pause_event.is_set():
                    self._wake_event.wait(timeout=0.02)
        finally:
            remote.remove_wake_event(self._wake_event)

    def _continue(self, restart: bool = True) -> None:
        self._update(restart=restart)

        with self._lock:
            if self.state == DebuggerState.PAUSED:
                self.state = DebuggerState.RUNNING
            self._pause_event.set()
            self._wake_event.set()

    def resume(self, emit_event: bool = True) -> None:
        with self._lock:
            self._step = None
        self._continue(restart=False)
        if emit_event:
            self._send_event("continued", {"threadId": 1, "allThreadsContinued": True})

    def pause(self) -> None:
        """
        Stops the game, even while it waits for the player.
        """

        with self._lock:
            if self.state != DebuggerState.RUNNING or self._reloading:
                return
            self._step = Step("pause")
        self._update()
        self._invoke(self._pause_interaction)

    def _pause_interaction(self) -> None:
        if self._step is not None and self._step.reason == "pause":
            self.current_node = self._get_context_node()
            self._stop("pause")

    def _get_context_node(self):
        if not renpy.game.contexts or renpy.game.script is None:
            return None
        return renpy.game.script.namemap.get(renpy.game.context().current)

    def step(self, mode: StepMode) -> None:
        """
        Starts stepping with the given mode.
        """

        if self.state != DebuggerState.PAUSED:
            return

        frame = self._current_frame
        step = Step(interacting=self._is_interacting(frame))

        if mode != StepMode.INTO:
            contexts, calls = self._get_depth()
            frames = []

            while frame:
                if self._is_game_file(frame.f_code.co_filename):
                    frames.append(frame)
                frame = frame.f_back

            if mode == StepMode.OUT:
                if frames:
                    frames.pop(0)
                elif calls > 0:
                    calls -= 1
                elif contexts > 1:
                    contexts -= 1

            step.depth = (contexts, calls)
            step.frames = set(frames)

        self._step = step
        self._continue()

    def step_back(self) -> None:
        """
        Steps backwards using Ren'Py's rollback system.
        """

        self.roll_back(1, stop=True)

    def roll_back(
        self, checkpoints: int = 1, greedy: bool = True, stop: bool | None = None, entry=None
    ) -> None:
        """
        Rolls back, stopping there if the game is stopped now.
        """

        if renpy.game.log is None:
            raise ValueError("The game can't roll back that far")

        if entry is not None:
            if entry not in renpy.game.log.log:
                raise ValueError("Checkpoint not found")
            if entry.context is None or not renpy.game.script.has_label(entry.context.current):
                raise ValueError("Checkpoint target is no longer valid")
        elif not renpy.game.log.can_rollback(checkpoints, True):
            raise ValueError("The game can't roll back that far")

        if stop is None:
            stop = self.state == DebuggerState.PAUSED

        def roll_back():
            if stop:
                self._step = Step(frames=set())
            if entry is not None:
                renpy.config.skipping = None
                raise renpy.rollback.RollbackException(checkpoints=0, greedy=False, entry=entry)
            renpy.exports.rollback(force=True, checkpoints=checkpoints, greedy=greedy)

        self._schedule(roll_back)

    def jump_to_label(self, label_name: str, pause_after: bool = True) -> bool:
        """
        Jumps to a label and returns false without one.
        """

        if renpy.game.script is None or label_name not in renpy.game.script.namemap:
            return False

        self._schedule(partial(self._jump, label_name, pause_after))
        return True

    def _jump(self, label: str, stop: bool) -> None:
        if stop:
            self._step = Step("goto", frames=set())

        if len(renpy.game.contexts) > 1:
            renpy.exports.jump_out_of_context(label)

        raise renpy.game.JumpException(label)

    def run_to_line(self, filename: str, line: int) -> dict:
        """
        Skips to a line, from its label if necessary.
        """

        index = get_index()
        target = index.resolve_line(filename, line)

        if target is None:
            return {"success": False, "message": f"No statement runs on or after line {line}"}

        path = os.path.normcase(normalize_path(filename))
        label = index.get_label(filename, target)
        in_python = self._current_frame is not None

        if label is None and not in_python and self._get_context_node() is None:
            return {"success": False, "message": f"Cannot run to line {target}"}

        def run():
            node = self.current_node = self._get_context_node()
            on_the_way = (
                label is not None
                and node is not None
                and os.path.normcase(normalize_path(node.filename)) == path
                and index.get_label(node.filename, node.linenumber) == label
                and node.linenumber < target
            )

            will_jump = label is not None and not on_the_way
            if will_jump:
                contexts = renpy.game.contexts
                base_depth = (1, len(contexts[0].return_stack)) if contexts else (1, 0)
            else:
                base_depth = self._get_depth()

            if label is None:
                guard_label = None if in_python else (index.get_label(node.filename, node.linenumber) if node else None)
                cancel_on_statement = in_python
            else:
                guard_label = label
                cancel_on_statement = False

            with self._lock:
                self._run_to = (path, target, guard_label, base_depth, cancel_on_statement)
            self._update()
            if will_jump or not in_python:
                self._start_skipping()

            if will_jump:
                self._jump(label, False)

            # Skipping starts with the next event.
            interface = renpy.display.interface
            if interface is not None:
                interface.timeout(0)

        self._schedule(run)
        return {"success": True, "message": f"Running to line {target}"}

    def _find_script(self, filename: str) -> str:
        contexts = renpy.game.contexts
        if not contexts or contexts[0].init_phase:
            raise ValueError("The game hasn't started")

        path = os.path.normcase(normalize_path(filename))

        for i in renpy.game.script.file_stmts:
            if os.path.normcase(normalize_path(i)) == path:
                return i

        raise ValueError(f"Not a script of this game: {filename}")

    def begin_follow(self) -> None:
        """
        Prepares debugger state so a follow-cursor warp runs past breakpoints.
        """

        self._following = True
        self._step = None
        self._run_to = None
        self._stop_skipping()
        self._update()

    def end_follow(self) -> None:
        """
        Ends a follow-cursor warp if it failed before the next interaction.
        """

        self._following = False

    def apply_edits(self, filename: str, line: int | None = None, variables=None) -> None:
        """
        Applies the saved text of a script to the running game.

        If `line` is given and applying edits triggers a full script reload,
        the follow target is preserved in `renpy.session` so `renpy.warp.warp()`
        warps to it once the reload finishes.
        """

        if self.state == DebuggerState.PAUSED:
            return

        script = self._find_script(filename)

        if line is not None:
            normalized = dict(variables) if variables else None
            renpy.session[renpy.warp.FOLLOW_AFTER_RELOAD] = (script, line, normalized)

        reloading = False
        try:
            if not renpy.autoreload and renpy.livereload.available():
                renpy.exports.set_autoreload(True)
                renpy.exports.reload_script()

            path = renpy.lexer.unelide_filename(script)
            if renpy.loader.has_changed(path):
                renpy.loader.check_file(path)
                renpy.loader.check_autoreload()
        except renpy.game.UtterRestartException:
            reloading = True
            raise
        finally:
            if not reloading and line is not None:
                renpy.session.pop(renpy.warp.FOLLOW_AFTER_RELOAD, None)

    def follow_line(self, filename: str, line: int, variables=None) -> bool:
        """
        Shows the line of a label that the editor's cursor is on.
        """

        if self.state == DebuggerState.PAUSED:
            raise ValueError("The game is stopped")

        script = self._find_script(filename)

        # Lines are counted in the saved text.
        if renpy.loader.has_changed(renpy.lexer.unelide_filename(script)):
            return False

        self.begin_follow()

        try:
            followed = renpy.warp.follow(script, line, variables)
        except BaseException as e:
            if not remote.is_control_exception(e):
                self._following = False
            raise

        self._following = False
        return bool(followed)

    def _start_skipping(self) -> None:
        self._stop_skipping()
        self._skipping = True
        renpy.display.behavior.debugger_skip = True

    def _stop_skipping(self) -> None:
        if self._skipping:
            renpy.display.behavior.debugger_skip = False
            self._skipping = False

    def get_namespaces(self, frame: FrameType | None = None):
        """
        Returns globals and locals of a frame, or the store.
        """

        if frame is None:
            store = renpy.python.store_dicts["store"]
            return store, store

        return frame.f_globals, frame.f_locals

    def get_frame(self, frame_id: int | None) -> FrameType | None:
        """
        Returns the Python frame that a stack frame shows.
        """

        if frame_id is None:
            return self._current_frame
        return self._frames.get(frame_id)

    def _compile(self, source: str, mode: str, namespace: dict):
        if isinstance(namespace, renpy.python.StoreDict):
            return renpy.python.py_compile(source, mode)

        return compile(source, "<debugger>", mode)

    def evaluate(self, expression: str, frame: FrameType | None = None):
        """
        Evaluates an expression in a frame, or in the store.
        """

        namespace, variables = self.get_namespaces(frame)
        code = self._compile(expression, "eval", namespace)

        return renpy.python.py_eval_bytecode(code, namespace, variables)

    def call_unstopped(self, function, *args):
        """
        Calls a function without stopping at its breakpoints.
        """

        prev = self._evaluating
        self._evaluating = True
        try:
            return function(*args)
        finally:
            self._evaluating = prev

    def _is_config_object(self, value) -> bool:
        return isinstance(value, renpy.defaultstore._Config) or value is renpy.config

    def _static_targets_config(self, target_expr: ast.expr, frame: FrameType | None) -> bool:
        namespace, variables = self.get_namespaces(frame)
        if isinstance(target_expr, ast.Starred):
            return self._static_targets_config(target_expr.value, frame)
        if isinstance(target_expr, (ast.Tuple, ast.List)):
            return any(self._static_targets_config(elt, frame) for elt in target_expr.elts)

        def lookup_name(name: str):
            if name in variables:
                return variables[name]
            if name in namespace:
                return namespace[name]
            return None

        cur = target_expr
        chain: list[str] = []
        while isinstance(cur, (ast.Attribute, ast.Subscript)):
            if isinstance(cur, ast.Attribute):
                chain.append(cur.attr)
            else:
                chain.clear()
            cur = cur.value
            if isinstance(cur, ast.Name):
                if cur.id == "config":
                    return True
                val = lookup_name(cur.id)
                if self._is_config_object(val):
                    return True
                # Also catch `renpy.config.*` and attribute aliases of config.
                resolved = val
                for attr in reversed(chain):
                    if resolved is None:
                        break
                    if attr == "config" and resolved is renpy:
                        return True
                    if isinstance(resolved, ModuleType):
                        resolved = getattr(resolved, attr, None)
                        if self._is_config_object(resolved):
                            return True
                    else:
                        break
        if isinstance(target_expr, ast.Name):
            if target_expr.id == "config":
                return True
            if self._is_config_object(lookup_name(target_expr.id)):
                return True
        return False

    def set_expression(self, expression: str, value: str, frame: FrameType | None = None):
        """
        Evaluates `value` once and assigns it to `expression`.
        """

        target = ast.parse(expression, mode="eval")
        clean_target = ast.unparse(target)
        ast.parse(f"{clean_target} = None", mode="exec")
        if self._static_targets_config(target.body, frame):
            raise ValueError("Cannot modify config at runtime")

        namespace, variables = self.get_namespaces(frame)

        def unique_tmp(prefix: str) -> str:
            name = prefix
            while name in namespace or name in variables:
                name += "_"
            return name

        if isinstance(target.body, (ast.Attribute, ast.Subscript)):
            base_obj = self.evaluate(ast.unparse(target.body.value), frame)
            if self._is_config_object(base_obj):
                raise ValueError("Cannot modify config at runtime")
            new_value = self.evaluate(value, frame)
            tmp_target = unique_tmp("__renpy_dap_target__")
            tmp_value = unique_tmp("__renpy_dap_value__")
            extra = {tmp_target: base_obj, tmp_value: new_value}
            if isinstance(target.body, ast.Attribute):
                stmt = f"{tmp_target}.{target.body.attr} = {tmp_value}"
            else:
                stmt = f"{tmp_target}[{ast.unparse(target.body.slice)}] = {tmp_value}"
            self.execute(stmt, frame, extra_locals=extra)
            return new_value

        new_value = self.evaluate(value, frame)
        tmp_name = unique_tmp("__renpy_dap_value__")
        self.execute(f"{clean_target} = {tmp_name}", frame, extra_locals={tmp_name: new_value})
        return new_value

    def execute(self, source: str, frame: FrameType | None = None, extra_locals: dict | None = None) -> None:
        """
        Runs statements in a frame, or in the store.
        """

        namespace, variables = self.get_namespaces(frame)
        code = self._compile(source, "exec", namespace)

        if variables is namespace:
            if extra_locals:
                is_store = isinstance(namespace, renpy.python.StoreDict)
                saved = {k: namespace[k] for k in extra_locals if k in namespace}
                had_changed = set(namespace.ever_been_changed) & set(extra_locals) if is_store else set()
                namespace.update(extra_locals)
                try:
                    renpy.python.py_exec_bytecode(code, globals=namespace)
                finally:
                    for k in extra_locals:
                        if k in saved:
                            namespace[k] = saved[k]
                        else:
                            namespace.pop(k, None)
                        if is_store and k not in had_changed:
                            namespace.ever_been_changed.discard(k)
            else:
                renpy.python.py_exec_bytecode(code, globals=namespace)
        else:
            before = dict(variables)
            after = dict(variables)
            if extra_locals:
                after.update(extra_locals)
            renpy.python.py_exec_bytecode(code, globals=namespace, locals=after)

            code_obj = frame.f_code
            optimized = bool(code_obj.co_flags & inspect.CO_OPTIMIZED)
            frame_names = set(code_obj.co_varnames + code_obj.co_cellvars + code_obj.co_freevars)
            for name, value in after.items():
                if extra_locals and name in extra_locals:
                    continue
                if name in before and before[name] is value:
                    continue
                if not optimized or name in frame_names or name in before or name in namespace:
                    set_local(frame, name, value)

            if not optimized:
                for name in before:
                    if name not in after:
                        variables.pop(name, None)

        # Screens may show the changed variables.
        renpy.exports.restart_interaction()

    def _is_game_file(self, filename: str) -> bool:
        with self._lock:
            rv = self._game_files.get(filename)

        if rv is None:
            gamedir = os.path.normcase(os.path.realpath(renpy.config.gamedir)) if renpy.config.gamedir else ""
            normalized = os.path.normcase(normalize_path(filename))
            rel = os.path.normpath(filename.replace("\\", "/")).replace("\\", "/")
            rv = (bool(gamedir) and normalized.startswith(gamedir + os.sep)) or rel.startswith("game/")
            with self._lock:
                self._game_files[filename] = rv

        return rv

    def _frame_label(self, frame: FrameType, node) -> tuple[str, bool]:
        code = frame.f_code
        if code.co_name != "<module>":
            return code.co_name, False
        if self._is_interacting(frame):
            return "screen", False
        if node is not None and _same_path(node.filename, code.co_filename):
            return get_statement_text(node), True
        if code.co_filename.lower().endswith(".py"):
            return os.path.basename(code.co_filename), False
        return "screen", False

    def get_stack_trace(self) -> list[dict]:
        """
        Returns Ren'Py and Python frames for the current stop.
        """

        frames = []
        self._frames = {}

        def add(name: str, filename: str, line: int, frame: FrameType | None = None):
            frame_id = len(frames) + 1
            self._frames[frame_id] = frame
            frames.append({
                "id": frame_id,
                "name": name,
                "source": {"path": normalize_path(filename), "name": os.path.basename(filename)},
                "line": line,
                "column": 0,
            })

        node = self.current_node
        shows_statement = False
        frame = self._current_frame

        while frame:
            code = frame.f_code
            if self._is_game_file(code.co_filename):
                label, matches_node = self._frame_label(frame, node)
                shows_statement = shows_statement or matches_node
                add(label, code.co_filename, frame.f_lineno, frame)
            frame = frame.f_back

        if node is not None and not shows_statement:
            add(get_statement_text(node), node.filename, node.linenumber)

        contexts = renpy.game.contexts
        if contexts:
            for name in reversed(contexts[-1].return_stack):
                node = renpy.game.script.namemap.get(name)
                if node is not None:
                    add(f"return to {name if isinstance(name, str) else name[0]}", node.filename, node.linenumber)

        return frames

    def set_breakpoints(self, file: str, breakpoint_data: list[dict]) -> list[Breakpoint]:
        """
        Sets breakpoints for a file.
        """

        bps = self.breakpoint_manager.set_breakpoints(file, breakpoint_data, get_index().resolve_line)
        self._update()
        return bps

    def set_function_breakpoints(self, breakpoints: list[dict]) -> list[dict]:
        """
        Replaces the breakpoints on labels.
        """

        function_breakpoints = {}
        verified = []

        for data in breakpoints:
            name = data.get("name", "")
            node = renpy.game.script.namemap.get(name) if name and renpy.game.script is not None else None

            if node is None:
                verified.append({"verified": False, "message": f"Label '{name}' not found"})
                continue

            bp = Breakpoint(
                id=self.breakpoint_manager.next_id(),
                file=normalize_path(node.filename),
                line=node.linenumber,
                condition=data.get("condition"),
                hit_condition=data.get("hitCondition"),
            )
            function_breakpoints[name] = bp
            verified.append(bp.to_dap())

        with self._lock:
            self._function_breakpoints = function_breakpoints
        return verified

    def set_data_breakpoints(self, breakpoints: list[dict]) -> list[dict]:
        """
        Replaces the watched variables.
        """

        watchpoints = {}
        verified = []

        for bp_data in breakpoints:
            name = bp_data.get("dataId", "")

            if not name:
                verified.append({"verified": False, "message": "No variable name provided"})
                continue

            bp_id = self.breakpoint_manager.next_id()
            watchpoints[name] = {
                "id": bp_id,
                "condition": bp_data.get("condition"),
                "last_value": take_snapshot(self._get_watchpoint_value(name)),
            }
            verified.append({"id": bp_id, "verified": True})

        with self._lock:
            self._watchpoints = watchpoints
        return verified

    def _get_watchpoint_value(self, name: str):
        return renpy.python.store_dicts["store"].get(name)

    def _check_watchpoints(self) -> dict | None:
        with self._lock:
            items = list(self._watchpoints.items())

        hit = None
        for name, wp in items:
            value = self._get_watchpoint_value(name)
            last_value = wp["last_value"]

            if self.call_unstopped(_values_equal, value, last_value):
                continue

            wp["last_value"] = take_snapshot(value)

            try:
                if wp["condition"] and not self.call_unstopped(self.evaluate, wp["condition"]):
                    continue
            except (*renpy.game.CONTROL_EXCEPTIONS, renpy.display.core.EndInteraction):
                raise
            except Exception as e:
                self.show_output(f"Condition of watchpoint '{name}' failed: {e}")
                continue

            old_text = self.call_unstopped(format_value, last_value, 200)
            new_text = self.call_unstopped(format_value, value, 200)
            self.show_output(f"[Watchpoint] '{name}' changed: {old_text} -> {new_text}")
            if hit is None:
                hit = wp

        return hit

    def get_data_breakpoint_info(self, name: str, variables_reference: int = 0) -> dict:
        """
        Returns whether a variable can be watched.
        """

        if variables_reference not in (0, VariableInspector.SCOPE_STORE, VariableInspector.SCOPE_GLOBALS):
            return {"dataId": None, "description": "Only variables in the store can be watched"}

        if name not in renpy.python.store_dicts["store"]:
            return {"dataId": None, "description": f"'{name}' is not a variable in the store"}

        return {
            "dataId": name,
            "description": f"Watch '{name}' for changes",
            "accessTypes": ["write"],
            "canPersist": False,
        }

    def get_scopes(self, frame_id: int | None) -> list[dict]:
        return self.variable_inspector.get_scopes(self.get_frame(frame_id))

    def get_variables(self, reference: int, kind: str | None = None, page: slice | None = None) -> list[dict]:
        return self.variable_inspector.get_variables(reference, kind, page)

    def set_variable(self, reference: int, name: str, value: str) -> dict:
        if reference in (self.variable_inspector.SCOPE_STORE, self.variable_inspector.SCOPE_GLOBALS):
            frame = None
        else:
            frame = self.variable_inspector.get_frame(reference)
            if frame is None:
                frame = self._current_frame
        try:
            evaluated = self.evaluate(value, frame)
        except (*renpy.game.CONTROL_EXCEPTIONS, renpy.display.core.EndInteraction):
            raise
        except Exception as e:
            return {"success": False, "message": str(e)}
        return self.variable_inspector.set_variable(reference, name, evaluated)

    def get_goto_targets(self, filename: str) -> list[dict]:
        """
        Returns the labels that can be jumped to.
        """

        targets = []
        goto_targets: dict[int, str] = {}
        current = normalize_path(filename)
        next_id = 1

        for path, nodes in get_index().files.items():
            for node in nodes:
                # Skip non-label statements (including Testcase) and internal labels.
                if not isinstance(node, renpy.ast.Label) or not isinstance(node.name, str) or node.name.startswith("_"):
                    continue

                goto_targets[next_id] = node.name
                target = {
                    "id": next_id,
                    "label": node.name,
                    "line": node.linenumber,
                    "column": 0,
                }
                next_id += 1

                if path != os.path.normcase(current):
                    target["instructionPointerReference"] = normalize_path(node.filename)

                targets.append(target)

        # Labels of this file come first.
        targets.sort(key=lambda t: ("instructionPointerReference" in t, t["line"]))
        with self._lock:
            self._goto_targets = goto_targets

        return targets

    def get_goto_label(self, target_id: int) -> str | None:
        with self._lock:
            return self._goto_targets.get(target_id)
