# Copyright 2004-2025 Tom Rothamel <pytom@bishoujo.us>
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


"""Stops, steps and inspects a running game."""

from __future__ import annotations

import os
import re
import threading
import traceback
from dataclasses import dataclass
from enum import Enum
from functools import partial
from types import FrameType
from typing import Any, Callable, Optional, TYPE_CHECKING

from .breakpoints import BreakpointManager, Breakpoint
from .variables import VariableInspector, set_local
from .live_edit import LiveEditManager
from .monitor import PythonMonitor
from .script_index import get_index, normalize_path

if TYPE_CHECKING:
    from .player import Player
    from .recorder import Recorder
    from .dap_server import DAPServer


class DebuggerState(Enum):
    """Debugger execution states."""

    DISCONNECTED = "disconnected"  # No debugger attached
    RUNNING = "running"  # Executing normally
    PAUSED = "paused"  # Paused at breakpoint or by user


class StepMode(Enum):
    """Stepping modes."""

    INTO = "into"  # Step into (single statement/line)
    OVER = "over"  # Step over (skip calls)
    OUT = "out"  # Step out (run until return)


@dataclass(slots=True)
class Step:
    """Decides where the game stops next."""

    reason: str = "step"

    # The deepest statement to stop at, or None for any.
    depth: Optional[tuple[int, int]] = None

    # The Python frames to stop in, or None for any.
    frames: Optional[set[FrameType]] = None

    # True if the step may stop in screens and actions.
    interacting: bool = False


def take_snapshot(value: Any) -> Any:
    """Copy containers, so changes inside them can be detected."""
    if isinstance(value, list):
        return list(value)
    if isinstance(value, dict):
        return dict(value)
    if isinstance(value, set):
        return set(value)
    return value


class DebuggerCore:
    """Connects the debug server to the running game."""

    def __init__(self):
        self.state = DebuggerState.DISCONNECTED

        # Threading synchronization
        self._pause_event = threading.Event()
        self._pause_event.set()  # Start unpaused
        self._lock = threading.Lock()

        self.breakpoint_manager = BreakpointManager()
        self.variable_inspector = VariableInspector()
        self._monitor = PythonMonitor(self._is_game_file, self._on_python_line, self._on_python_raise)

        self._dap_server: Optional[DAPServer] = None

        self.current_node: Optional[Any] = None

        # The Python frame the game is stopped in, if any.
        self._current_frame: Optional[FrameType] = None

        # Maps stack frame ids to Python frames.
        self._frames: dict[int, Optional[FrameType]] = {}

        self._step: Optional[Step] = None
        self._run_to: Optional[tuple[str, int]] = None

        # Runs once, on the main thread.
        self._pending: Optional[Callable[[], None]] = None

        # True while the debugger itself runs game code.
        self._evaluating = False

        self._break_on_raised = False
        self._break_on_uncaught = True
        self._current_exception: Optional[BaseException] = None
        self._last_exception: Optional[BaseException] = None
        self._exception_mode = "always"

        self.show_statements: dict[tuple[str, str], dict] = {}
        self._function_breakpoints: dict[str, Breakpoint] = {}

        # Maps watched variables to their id, condition and last value.
        self._watchpoints: dict[str, dict] = {}
        self._watchpoint_id = 1

        self._pending_quit = False
        self._quitting = False

        self._shutdown_requested = False

        # The skip settings to restore after "Run to Line".
        self._skipping: Optional[tuple[Any, ...]] = None

        self._game_files: dict[str, bool] = {}

        self.live_edit_manager = LiveEditManager(self)

        self.recorder: Optional[Recorder] = None
        self.player: Optional[Player] = None

    def _update(self) -> None:
        """Watch only the Python code that can stop the game."""
        attached = self.state != DebuggerState.DISCONNECTED
        lines = (
            self.breakpoint_manager.has_breakpoints()
            or self._run_to is not None
            or (self._step is not None and self._step.frames != set())
        )

        self._monitor.watch(attached and lines, attached and self._break_on_raised)

    def attach(self, dap_server: DAPServer) -> None:
        """Start listening for events once a client connects."""
        with self._lock:
            self._dap_server = dap_server
            self.state = DebuggerState.RUNNING
            self._pause_event.set()
            self._register_hooks()

        self._update()

    def detach(self) -> None:
        """
        Detach the debugger.

        Called when a debug client disconnects.
        """
        with self._lock:
            self.live_edit_manager.disable()

            if self.player is not None:
                self.player.has_stopped = True

            if self.recorder is not None:
                self._invoke(self.stop_recording)

            self._dap_server = None
            self.state = DebuggerState.DISCONNECTED
            self._step = None
            self._run_to = None
            self._pending = None
            self._stop_skipping()

        # Clients send their breakpoints when they connect.
        self.breakpoint_manager.clear_all()
        self._function_breakpoints = {}
        self._watchpoints = {}

        self._update()
        self._pause_event.set()

    def terminate(self) -> None:
        """Quit the game on its main thread, from any thread."""
        self._pending_quit = True
        self._invoke(self._check_pending_quit)
        self.detach()

    def shutdown(self) -> None:
        """Stop every thread and release everything before the game quits."""
        print("[DAP] Debugger shutting down")

        self._shutdown_requested = True
        self.stop_recording(at_last_event=True)
        self.detach()
        self._monitor.close()
        self._unregister_hooks()

    def _on_reload(self) -> None:
        """Register hooks again and drop stale caches after a reload."""
        print("[DAP] Recovering from script reload")

        if self.recorder is not None:
            self.show_output(f"The script was reloaded, so recording {self.recorder.name} stopped")
            self.stop_recording(at_last_event=True)

        self.current_node = None
        self._step = None
        self._run_to = None
        self._pending = None
        self._stop_skipping()

        # Hooks were cleared when renpy.config was restored
        self._register_hooks()

        # File paths may have changed
        self._game_files.clear()
        self.live_edit_manager.start()

        # Clear tracked show/scene statements as they may be stale
        self.show_statements.clear()

        for bp in self.breakpoint_manager.resolve_again(get_index().resolve_line):
            self._send_event("breakpoint", {"reason": "changed", "breakpoint": bp.to_dap()})

        self._update()

    def _register_hooks(self) -> None:
        """Register debugger hooks with Ren'Py."""
        import renpy

        for callbacks, hook in self._get_hooks(renpy.config):
            if hook not in callbacks:
                callbacks.append(hook)

    def _unregister_hooks(self) -> None:
        """Remove debugger hooks from Ren'Py."""
        import renpy

        for callbacks, hook in self._get_hooks(renpy.config):
            if hook in callbacks:
                callbacks.remove(hook)

    def _get_hooks(self, config: Any) -> list[tuple[list, Callable]]:
        return [
            (config.pre_statement_callbacks, self._on_statement),
            (config.uncaught_exception_callbacks, self._on_uncaught_exception),
        ]

    def _send_event(self, event: str, body: dict) -> None:
        if self._dap_server:
            self._dap_server.send_event(event, body)

    def show_output(self, output: str, **body: Any) -> None:
        """Show text in the editor's debug console."""
        self._send_event("output", {"category": "console", "output": output + "\n", **body})

    def stop_recording(self, save: bool = True, at_last_event: bool = False) -> None:
        recorder = self.recorder
        self.recorder = None

        if recorder is None:
            return

        recorder.stop(at_last_event)

        if save:
            recorder.save()
        else:
            recorder.discard()

    @property
    def is_paused(self) -> bool:
        return self.state == DebuggerState.PAUSED

    # Running functions on the main thread

    def _invoke(self, function: Callable[[], None]) -> None:
        """Run a function while the game waits for the player."""
        import renpy

        interface = renpy.display.interface
        if interface is not None:
            interface.invoke_queue.append((function, (), {}))

    def _schedule(self, function: Callable[[], None]) -> None:
        """Run a function on the main thread soon."""
        self._pending = function

        if self.state == DebuggerState.PAUSED:
            self.resume()
        else:
            self._invoke(self._run_pending)

    def _run_pending(self) -> None:
        function = self._pending
        self._pending = None

        if function is not None:
            function()

    def _check_pending_quit(self) -> None:
        """Quit the game if requested. Main thread only."""
        # The "quit" label may run statements and interactions itself.
        if not self._pending_quit or self._quitting:
            return

        import renpy

        self._quitting = True
        try:
            renpy.exports.quit()
        finally:
            self._quitting = False

    # Exceptions

    def set_exception_breakpoints(self, break_on_raised: bool, break_on_uncaught: bool) -> None:
        """Configure exception breakpoints."""
        self._break_on_raised = break_on_raised
        self._break_on_uncaught = break_on_uncaught
        self._update()

    def _on_python_raise(self, frame: FrameType, exception: BaseException) -> None:
        """Called for exceptions raised in, or reaching, game code."""
        import renpy

        # Ren'Py jumps and rolls back by raising exceptions.
        if not isinstance(exception, Exception) or isinstance(exception, renpy.game.CONTROL_EXCEPTIONS):
            return

        if self._evaluating or self.state != DebuggerState.RUNNING or exception is self._last_exception:
            return

        self._stop_at_exception(exception, frame, "always")

    def _on_uncaught_exception(self, exception: Exception) -> None:
        """Called when a statement ends with an exception."""
        if not self._break_on_uncaught or self.state != DebuggerState.RUNNING or exception is self._last_exception:
            return

        frame = None
        tb = exception.__traceback__

        while tb:
            if self._is_game_file(tb.tb_frame.f_code.co_filename):
                frame = tb.tb_frame
            tb = tb.tb_next

        self._stop_at_exception(exception, frame, "unhandled")

    def _stop_at_exception(self, exception: BaseException, frame: Optional[FrameType], mode: str) -> None:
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

    def get_exception_info(self) -> Optional[dict]:
        """Get information about the current exception."""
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

    # Deciding where to stop

    def _on_statement(self, node: Any) -> None:
        """Called before every Ren'Py statement, so it must be fast."""
        if self._pending_quit:
            self._check_pending_quit()

        if self.state != DebuggerState.RUNNING:
            return

        self.current_node = node
        self._last_exception = None

        if type(node).__name__ in ("Show", "Scene"):
            self._track_show_statement(node)

        if self._pending is not None:
            self._run_pending()

        if self._function_breakpoints:
            bp = self._function_breakpoints.get(getattr(node, "name", None))
            if bp and self._check_breakpoint(bp):
                self._stop("function breakpoint", bp.id)
                return

        # A call ends with statements on its own line.
        if type(node).__name__ in ("Label", "Pass") and node.name in get_index().call_returns:
            return

        filename = node.filename
        line = node.linenumber

        bp = self.breakpoint_manager.check_breakpoint(filename, line)
        if bp and self._check_breakpoint(bp):
            self._stop("breakpoint", bp.id)
            return

        if self._run_to is not None and self._is_run_to(filename, line):
            self._stop("goto")
            return

        step = self._step
        if step is not None and (step.depth is None or self._get_depth() <= step.depth):
            # Steps skip Ren'Py's own statements.
            if step.reason != "step" or self._is_game_file(filename):
                self._stop(step.reason)
                return

        if self._watchpoints:
            wp = self._check_watchpoints()
            if wp:
                self._stop("data breakpoint", wp["id"])

    def _on_python_line(self, frame: FrameType, line: int) -> bool:
        """Return false if a line of Python can't stop now."""
        filename = frame.f_code.co_filename
        bp = self.breakpoint_manager.check_breakpoint(filename, line)
        step = self._step

        if bp is None and step is None and self._run_to is None:
            return False

        if self._evaluating or self.state != DebuggerState.RUNNING:
            return True

        # The statement hook has already handled the statement's own line.
        node = self.current_node
        if node is not None and frame.f_code.co_name == "<module>":
            if line == node.linenumber and filename == node.filename:
                return True

        if bp and self._check_breakpoint(bp, frame):
            self._stop("breakpoint", bp.id, frame)
        elif self._run_to is not None and self._is_run_to(filename, line):
            self._stop("goto", frame=frame)
        elif step is not None and (step.frames is None or frame in step.frames):
            if step.interacting or not self._is_interacting(frame):
                self._stop(step.reason, frame=frame)

        return True

    def _is_run_to(self, filename: str, line: int) -> bool:
        """Check for the target of "Run to Line"."""
        path, target = self._run_to
        return line == target and normalize_path(filename) == path

    def _is_interacting(self, frame: Optional[FrameType]) -> bool:
        """Check if a screen or an action called `frame`."""
        import renpy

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
        """Return how deep the current statement is nested."""
        import renpy

        contexts = renpy.game.contexts
        return len(contexts), len(contexts[-1].return_stack) if contexts else 0

    def _check_breakpoint(self, bp: Breakpoint, frame: Optional[FrameType] = None) -> bool:
        """Count a hit, and return whether the game should stop."""
        if bp.condition:
            try:
                if not self.call_unstopped(self.evaluate, bp.condition, frame):
                    return False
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

    def _log_breakpoint_message(self, bp: Breakpoint, frame: Optional[FrameType]) -> None:
        """Log a message for a logpoint without pausing."""

        def replace_expr(match):
            try:
                return str(self.call_unstopped(self.evaluate, match.group(1), frame))
            except Exception as e:
                return f"<{match.group(1)}: {e}>"

        message = re.sub(r"\{([^}]+)\}", replace_expr, bp.log_message)
        self.show_output(f"[Logpoint] {message}", source={"path": bp.file}, line=bp.line)

    # Stopping and continuing

    def _stop(
        self, reason: str, breakpoint_id: Optional[int] = None, frame: Optional[FrameType] = None, **body: Any
    ) -> None:
        """Stop the game until the client continues it."""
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

        try:
            self._wait_for_resume()
        finally:
            # Code from the debug console can jump elsewhere.
            if self.state == DebuggerState.PAUSED:
                self.resume()

            self._current_frame = None
            self._frames = {}
            self.variable_inspector.clear_references()

        self._check_pending_quit()
        self._run_pending()

    def _wait_for_resume(self) -> None:
        """Wait until execution is resumed."""
        from renpy import remote

        while not self._pause_event.wait(timeout=0.02):
            remote.run_calls(interacting=False)
            server = self._dap_server

            if server is None or server._client is None:
                self.detach()

    def _continue(self) -> None:
        """Let a stopped game run."""
        self._update()

        with self._lock:
            if self.state == DebuggerState.PAUSED:
                self.state = DebuggerState.RUNNING
            self._pause_event.set()

    def resume(self) -> None:
        """Resume execution."""
        self._step = None
        self._continue()
        self._send_event("continued", {"threadId": 1, "allThreadsContinued": True})

    def pause(self) -> None:
        """Stop the game, even while it waits for the player."""
        if self.state != DebuggerState.RUNNING:
            return

        self._step = Step("pause")
        self._update()
        self._invoke(self._pause_interaction)

    def _pause_interaction(self) -> None:
        if self._step is not None and self._step.reason == "pause":
            self.current_node = self._get_context_node()
            self._stop("pause")

    def _get_context_node(self) -> Optional[Any]:
        """Return the statement that is executing."""
        import renpy

        return renpy.game.script.namemap.get(renpy.game.context().current)

    def step(self, mode: StepMode) -> None:
        """Start stepping with the given mode."""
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
                else:
                    calls -= 1

            step.depth = (contexts, calls)
            step.frames = set(frames)

        self._step = step
        self._continue()

    def step_back(self) -> None:
        """Step backwards using Ren'Py's rollback system."""
        self.roll_back(1, stop=True)

    def roll_back(self, checkpoints: int, greedy: bool = True, stop: Optional[bool] = None) -> None:
        """Roll back, stopping there if the game is stopped now."""
        import renpy

        if renpy.game.log is None or not renpy.game.log.can_rollback(checkpoints, True):
            raise ValueError("The game can't roll back that far")

        if stop is None:
            stop = self.state == DebuggerState.PAUSED

        def roll_back():
            if stop:
                self._step = Step(frames=set())
            renpy.exports.rollback(force=True, checkpoints=checkpoints, greedy=greedy)

        self._schedule(roll_back)

    def jump_to_label(self, label_name: str, pause_after: bool = True) -> bool:
        """Jump to a label, and return false without one."""
        import renpy

        if label_name not in renpy.game.script.namemap:
            return False

        self._schedule(partial(self._jump, label_name, pause_after))
        return True

    def _jump(self, label: str, stop: bool) -> None:
        """Jump to a label, and leave menus to do so."""
        import renpy

        if stop:
            self._step = Step("goto", frames=set())

        if len(renpy.game.contexts) > 1:
            renpy.exports.jump_out_of_context(label)

        raise renpy.game.JumpException(label)

    def run_to_line(self, filename: str, line: int) -> dict:
        """Skip to a line, from its label if necessary."""
        index = get_index()
        target = index.resolve_line(filename, line)

        if target is None:
            return {"success": False, "message": f"No statement runs on or after line {line}"}

        path = normalize_path(filename)
        label = index.get_label(filename, target)

        def run():
            import renpy

            node = self.current_node = self._get_context_node()
            on_the_way = (
                node is not None
                and normalize_path(node.filename) == path
                and index.get_label(node.filename, node.linenumber) == label
                and node.linenumber < target
            )

            self._run_to = (path, target)
            self._update()
            self._start_skipping()

            if label is not None and not on_the_way:
                self._jump(label, False)

            # Skipping starts with the next event.
            renpy.display.interface.timeout(0)

        self._schedule(run)
        return {"success": True, "message": f"Running to line {target}"}

    def _start_skipping(self) -> None:
        """Skip dialogue until the game stops."""
        import renpy

        self._stop_skipping()

        preferences = renpy.game.preferences
        self._skipping = (
            renpy.config.skipping,
            renpy.config.skip_delay,
            renpy.store._skipping,
            preferences.skip_unseen,
        )

        renpy.config.skipping = "fast"
        renpy.config.skip_delay = 0
        renpy.store._skipping = True
        preferences.skip_unseen = True

    def _stop_skipping(self) -> None:
        """Restore what `_start_skipping` changed."""
        import renpy

        if self._skipping is not None:
            (
                renpy.config.skipping,
                renpy.config.skip_delay,
                renpy.store._skipping,
                renpy.game.preferences.skip_unseen,
            ) = self._skipping
            self._skipping = None

    # Evaluating expressions

    def get_namespaces(self, frame: Optional[FrameType] = None) -> tuple[dict, Any]:
        """Return globals and locals of a frame, or the store."""
        import renpy

        if frame is None:
            store = renpy.python.store_dicts["store"]
            return store, store

        return frame.f_globals, frame.f_locals

    def get_frame(self, frame_id: Optional[int]) -> Optional[FrameType]:
        """Return the Python frame that a stack frame shows."""
        return self._frames.get(frame_id, self._current_frame)

    def _compile(self, source: str, mode: str, namespace: dict) -> Any:
        """Compile code like the code that uses `namespace`."""
        import renpy

        if isinstance(namespace, renpy.python.StoreDict):
            return renpy.python.py_compile(source, mode)

        return compile(source, "<debugger>", mode)

    def evaluate(self, expression: str, frame: Optional[FrameType] = None) -> Any:
        """Evaluate an expression in a frame, or in the store."""
        import renpy

        namespace, variables = self.get_namespaces(frame)
        code = self._compile(expression, "eval", namespace)

        return renpy.python.py_eval_bytecode(code, namespace, variables)

    def call_unstopped(self, function: Callable[..., Any], *args: Any) -> Any:
        """Call a function without stopping at its breakpoints."""
        self._evaluating = True
        try:
            return function(*args)
        finally:
            self._evaluating = False

    def execute(self, source: str, frame: Optional[FrameType] = None) -> None:
        """Run statements in a frame, or in the store."""
        import renpy

        namespace, variables = self.get_namespaces(frame)
        code = self._compile(source, "exec", namespace)

        if variables is namespace:
            exec(code, namespace)
        else:
            before = dict(variables)
            after = dict(variables)
            exec(code, namespace, after)

            for name, value in after.items():
                if name not in before or before[name] is not value:
                    set_local(frame, name, value)

        # Screens may show the changed variables.
        renpy.exports.restart_interaction()

    # The script

    def _is_game_file(self, filename: str) -> bool:
        """Check if a file is in the game directory."""
        rv = self._game_files.get(filename)

        if rv is None:
            import renpy

            gamedir = os.path.realpath(renpy.config.gamedir) if renpy.config.gamedir else ""
            rv = bool(gamedir) and normalize_path(filename).startswith(gamedir + os.sep)
            self._game_files[filename] = rv

        return rv

    def get_stack_trace(self) -> list[dict]:
        """Build a unified stack trace combining Ren'Py and Python frames."""
        import renpy

        frames = []
        self._frames = {}

        def add(name: str, filename: str, line: int, frame: Optional[FrameType] = None):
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
                if code.co_name != "<module>":
                    add(code.co_name, code.co_filename, frame.f_lineno, frame)
                elif node is None or node.filename != code.co_filename or self._is_interacting(frame):
                    add("screen", code.co_filename, frame.f_lineno, frame)
                else:
                    shows_statement = True
                    add(self._get_node_name(node), code.co_filename, frame.f_lineno, frame)
            frame = frame.f_back

        if node is not None and not shows_statement:
            add(self._get_node_name(node), node.filename, node.linenumber)

        for name in reversed(renpy.game.context().return_stack):
            node = renpy.game.script.namemap.get(name)
            if node is not None:
                add(f"return to {name if isinstance(name, str) else name[0]}", node.filename, node.linenumber)

        return frames

    def _get_node_name(self, node: Any) -> str:
        """Get a display name for a statement."""
        node_type = type(node).__name__

        if hasattr(node, "what"):
            what = node.what
            if what and len(what) > 30:
                what = what[:30] + "..."
            return f'say "{what}"'
        elif hasattr(node, "target"):
            return f"{node_type.lower()} {node.target}"
        elif node_type == "Label":
            return f"label {node.name}"
        else:
            return node_type.lower()

    def set_breakpoints(self, file: str, breakpoint_data: list[dict]) -> list[Breakpoint]:
        """Set breakpoints for a file."""
        bps = self.breakpoint_manager.set_breakpoints(file, breakpoint_data, get_index().resolve_line)
        self._update()
        return bps

    def set_function_breakpoints(self, breakpoints: list[dict]) -> list[dict]:
        """Replace the breakpoints on labels."""
        import renpy

        function_breakpoints = {}
        verified = []

        for bp_id, data in enumerate(breakpoints, 1000):
            name = data.get("name", "")
            node = renpy.game.script.namemap.get(name) if name else None

            if node is None:
                verified.append({"verified": False, "message": f"Label '{name}' not found"})
                continue

            bp = Breakpoint(
                id=bp_id,
                file=normalize_path(node.filename),
                line=node.linenumber,
                condition=data.get("condition"),
                hit_condition=data.get("hitCondition"),
            )
            function_breakpoints[name] = bp
            verified.append(bp.to_dap())

        self._function_breakpoints = function_breakpoints
        return verified

    # Watchpoints (data breakpoints)

    def set_data_breakpoints(self, breakpoints: list[dict]) -> list[dict]:
        """Replace the watched variables."""
        watchpoints = {}
        verified = []

        for bp_data in breakpoints:
            name = bp_data.get("dataId", "")

            if not name:
                verified.append({"verified": False, "message": "No variable name provided"})
                continue

            watchpoints[name] = {
                "id": self._watchpoint_id,
                "condition": bp_data.get("condition"),
                "last_value": take_snapshot(self._get_watchpoint_value(name)),
            }
            verified.append({"id": self._watchpoint_id, "verified": True})
            self._watchpoint_id += 1

        self._watchpoints = watchpoints
        return verified

    def _get_watchpoint_value(self, name: str) -> Any:
        """Get the current value of a store variable."""
        import renpy

        return renpy.python.store_dicts["store"].get(name)

    def _check_watchpoints(self) -> Optional[dict]:
        """Return the first watchpoint whose variable changed, if any."""
        for name, wp in self._watchpoints.items():
            value = self._get_watchpoint_value(name)
            last_value = wp["last_value"]

            try:
                changed = bool(value != last_value)
            except Exception:
                # Comparison might fail for some objects
                changed = value is not last_value

            if not changed:
                continue

            wp["last_value"] = take_snapshot(value)

            try:
                if wp["condition"] and not self.call_unstopped(self.evaluate, wp["condition"]):
                    continue
            except Exception:
                continue

            self.show_output(f"[Watchpoint] '{name}' changed: {last_value!r} → {value!r}")
            return wp

        return None

    def get_data_breakpoint_info(self, name: str, variables_reference: int = 0) -> dict:
        """Return whether a variable can be watched."""
        import renpy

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

    # Variable inspection passthrough

    def get_scopes(self, frame_id: int) -> list[dict]:
        """Get variable scopes for a frame."""
        return self.variable_inspector.get_scopes(self.get_frame(frame_id))

    def get_variables(self, reference: int) -> list[dict]:
        """Get variables for a reference."""
        return self.variable_inspector.get_variables(reference)

    def set_variable(self, reference: int, name: str, value: str) -> dict:
        """Set a variable to the value of an expression."""
        return self.variable_inspector.set_variable(reference, name, self.evaluate(value, self._current_frame))

    # Navigation and goto functionality

    def get_goto_targets(self, filename: str, line: int) -> list[dict]:
        """Return the labels that can be jumped to."""
        targets = []
        current = normalize_path(filename)

        for path, nodes in get_index().files.items():
            for node in nodes:
                # Skip statements without a label, and internal labels.
                if not isinstance(node.name, str) or node.name.startswith("_"):
                    continue

                target = {
                    "id": hash(node.name) & 0x7FFFFFFF,  # Positive int ID
                    "label": node.name,
                    "line": node.linenumber,
                    "column": 0,
                }

                # Include source if it's a different file
                if path != current:
                    target["instructionPointerReference"] = path

                targets.append(target)

        # Labels of this file come first.
        targets.sort(key=lambda t: ("instructionPointerReference" in t, t["line"]))

        return targets

    def _track_show_statement(self, node: Any) -> None:
        """Remember which statement showed an image, for the Scene Inspector."""
        import renpy

        imspec = node.imspec

        if imspec is None:
            tag = None
            layer = node.layer
        else:
            tag = renpy.ast.get_imspec_tag(imspec)
            layer = imspec[2] if len(imspec) == 3 else imspec[4]

        layer = layer or "master"
        statement_type = type(node).__name__.lower()

        # For Scene statements, clear existing tracked shows for this layer
        if statement_type == "scene":
            for key in [k for k in self.show_statements if k[0] == layer]:
                del self.show_statements[key]

        if tag is not None:
            self.show_statements[(layer, tag)] = {
                "file": normalize_path(node.filename),
                "line": node.linenumber,
                "statement_type": statement_type,
            }
