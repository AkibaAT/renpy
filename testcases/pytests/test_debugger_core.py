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

"""
Tests for DebuggerCore: stepping, breakpoints, watchpoints, and mutation.
"""

from types import SimpleNamespace

import pytest

import renpy
from renpy.debugger.core import StepMode

from .debugger_harness import SCRIPT, line


def test_step_into_over_and_out(game):
    game.set_breakpoints(line("$ count = increase"))
    game.step(StepMode.INTO)
    game.step(StepMode.OVER)
    game.step(StepMode.OUT)
    game.step(StepMode.OUT)

    assert game.run("start") == [
        ("breakpoint", line("$ count = increase")),
        ("step", line("step = 1")),
        ("step", line("value += step")),
        ("step", line("$ items.append")),
        ("step", line("$ after = count")),
    ]


def test_step_over_call(game):
    game.set_breakpoints(line("call add"))
    game.step(StepMode.OVER)

    assert game.run("start") == [("breakpoint", line("call add")), ("step", line("$ after = count"))]


def test_pause_without_breakpoints(game):
    game.debugger.pause()

    assert game.run("start") == [("pause", line("label start"))]


def test_pause_while_waiting(game):
    """
    When paused outside a statement, the interface invoke queue triggers the
    stop.
    """

    renpy.game.context().current = "add"
    game.debugger.pause()
    [(function, _, _)] = renpy.display.interface.invoke_queue
    function()

    assert game.stops == [("pause", line("label add"))]


def test_only_uncaught_exceptions(game):
    with pytest.raises(ZeroDivisionError):
        game.run("broken")

    assert game.stops == [("exception", line("$ 1 / 0"))]


def test_raised_exceptions(game):
    """
    Each exception stops the game once when raised breakpoints are enabled.
    """

    game.debugger.set_exception_breakpoints(True, True)

    with pytest.raises(ZeroDivisionError):
        game.run("broken")

    assert game.stops == [("exception", line("raise KeyError")), ("exception", line("$ 1 / 0"))]


def test_condition_and_hit_count(game):
    """
    Hit count only increments for breakpoint hits where the condition is true.
    """

    game.set_breakpoints(line("$ count += 1"), condition="count > 0", hitCondition="2")
    values = []
    game.actions.append(lambda: values.append(game.debugger.evaluate("count")))
    game.run("loop")

    assert values == [2]


def test_condition_uses_local_variables(game):
    game.set_breakpoints(line("value += step"), condition="step == 1 and value == 0")

    assert game.run("start") == [("breakpoint", line("value += step"))]
    assert game.output == []


def test_function_breakpoint_condition(game):
    game.debugger.set_function_breakpoints([{"name": "again", "condition": "count == 3"}])

    assert game.run("loop") == [("function breakpoint", line("label again"))]


def test_breakpoints_move_to_code(game):
    """
    Breakpoints snap forward to the next reachable statement, or remain
    unverified if none exists.
    """

    last_line = len(SCRIPT.splitlines()) + 1
    bps = game.set_breakpoints(line("label add") - 1, line("def increase"), last_line + 1)

    assert [(i.line, i.verified) for i in bps] == [
        (line("label add"), True),
        (line("step = 1"), True),
        (last_line + 1, False),
    ]


def test_run_to_line_keeps_settings(game, mocker):
    """
    Run-to-line restores skip settings and preserves active breakpoints.
    """

    mocker.patch.object(renpy.config, "skip_delay", 75)
    mocker.patch.object(renpy.game.preferences, "skip_unseen", False)
    game.set_breakpoints(line("call add"))
    game.actions.append(lambda: game.debugger.run_to_line(game.path, line("$ after = count")))
    mocker.patch.object(renpy.display.interface, "timeout", return_value=None, create=True)

    assert game.run("start") == [("breakpoint", line("call add")), ("goto", line("$ after = count"))]
    assert (renpy.config.skip_delay, renpy.game.preferences.skip_unseen) == (75, False)
    assert game.debugger.breakpoint_manager.has_breakpoints()


def test_jump_to_label(game):
    game.set_breakpoints(line("$ count = 0"))
    game.actions.append(lambda: game.debugger.jump_to_label("loop"))

    assert game.run("start") == [("breakpoint", line("$ count = 0")), ("goto", line("label loop"))]


def test_changed_list_stops_at_watchpoint(game):
    game.debugger.set_data_breakpoints([{"dataId": "items"}])

    assert [i[0] for i in game.run("start")] == ["data breakpoint"]


def test_assignment_changes_the_store(game, mocker):
    mocker.patch.object(renpy.exports, "restart_interaction")
    game.set_breakpoints(line("$ after = count"))
    game.actions.append(lambda: game.debugger.execute("count = 40"))
    game.run("start")

    assert renpy.store.after == 40


def test_local_variables_of_functions_change(game, mocker):
    mocker.patch.object(renpy.exports, "restart_interaction")
    game.set_breakpoints(line("value += step"))
    game.actions.append(lambda: game.debugger.execute("value = 7", game.debugger.get_frame(1)))
    game.run("start")

    assert renpy.store.after == 8


def test_closure_variables_change(game, mocker):
    mocker.patch.object(renpy.exports, "restart_interaction")
    game.set_breakpoints(line("return total"))
    game.actions.append(lambda: game.debugger.execute("total = 7", game.debugger.get_frame(1)))
    game.run("closure")

    assert renpy.store.closed == 7


def test_detaching_removes_breakpoints(game):
    game.set_breakpoints(line("call add"))
    game.debugger.set_function_breakpoints([{"name": "add"}])
    game.debugger.set_data_breakpoints([{"dataId": "items"}])
    assert renpy.execution._debugger_pre_statement is not None
    game.debugger.detach()
    assert renpy.execution._debugger_pre_statement is None
    assert renpy.execution._debugger_uncaught_exception is None
    assert renpy.display.core._debugger_start_interact is None
    game.debugger.attach(game)

    assert game.run("start") == []


def test_no_python_is_watched_without_breakpoints(game):
    """
    Python monitoring stays off unless breakpoints or stepping require it.
    """

    monitoring = renpy.debugger.monitor.monitoring

    assert monitoring.get_tool(renpy.debugger.monitor.TOOL_ID) is None
    game.set_breakpoints(line("call add"))
    assert monitoring.get_events(renpy.debugger.monitor.TOOL_ID) == monitoring.events.LINE
    game.set_breakpoints()
    assert monitoring.get_events(renpy.debugger.monitor.TOOL_ID) == 0


def test_detach_clears_transient_state_and_references(game):
    game.debugger._following = True
    game.debugger._last_exception = RuntimeError("boom")
    game.debugger.variable_inspector._get_reference({"a": 1})
    game.debugger.detach()

    assert game.debugger._following is False
    assert game.debugger._last_exception is None
    assert game.debugger.variable_inspector._references == {}


def test_execute_in_function_does_not_leak_temp_to_store(game, mocker):
    mocker.patch.object(renpy.exports, "restart_interaction")
    game.set_breakpoints(line("return total"))
    game.actions.append(lambda: game.debugger.execute("for _dap_tmp in range(2): pass", game.debugger.get_frame(1)))
    game.run("closure")

    assert "_dap_tmp" not in renpy.store.__dict__


def test_adding_breakpoint_while_active_restarts_python_monitoring(game):
    """Adding a breakpoint while another is active still stops on previously executed Python lines."""

    game.set_breakpoints(line("$ count = increase"))
    game.actions.append(lambda: game.set_breakpoints(line("$ count = increase"), line("value += step")))

    assert game.run("start") == [
        ("breakpoint", line("$ count = increase")),
        ("breakpoint", line("value += step")),
    ]


def test_script_index_resolves_real_sl2_screen_and_following_label(load_script):
    """ScriptIndex resolves compiled SL2 screen lines and falls through to labels after the screen."""

    load_script(
        "screen hud():\n"
        "    default y = 2\n"
        "    $ x = 1\n"
        "    if y > 0:\n"
        "        for i in range(y):\n"
        '            text "[i]"\n'
        "\n"
        "label after:\n"
        "    $ done = True\n"
        "    return\n"
    )
    renpy.display.screen.prepare_screens()
    renpy.debugger.script_index.forget_index()
    try:
        idx = renpy.debugger.script_index.get_index()
        assert idx.resolve_line("game/script.rpy", 2) == 2
        assert idx.resolve_line("game/script.rpy", 3) == 3
        assert idx.resolve_line("game/script.rpy", 4) == 4
        assert idx.resolve_line("game/script.rpy", 5) == 5
        assert idx.resolve_line("game/script.rpy", 7) == 8
        assert idx.resolve_line("game/script.rpy", 9) == 9
    finally:
        renpy.debugger.script_index.forget_index()


def test_monitor_disables_non_game_code_on_background_threads():
    """PythonMonitor._line disables non-game code immediately even from background threads."""

    import threading

    from renpy.debugger.monitor import PythonMonitor, monitoring

    monitor = PythonMonitor(lambda _fn: False, lambda _f, _l: True, lambda _f, _e: None)
    results = []

    def worker():
        results.append(monitor._line(worker.__code__, 1))

    t = threading.Thread(target=worker)
    t.start()
    t.join()
    assert results == [monitoring.DISABLE]


def test_detach_clears_debugger_skip_from_any_thread(game):
    """Detaching from a background thread clears debugger_skip immediately without invoke_queue."""

    import threading

    game.debugger._start_skipping()
    assert renpy.display.behavior.debugger_skip is True

    t = threading.Thread(target=game.debugger.detach)
    t.start()
    t.join()

    assert renpy.display.behavior.debugger_skip is False
    assert game.debugger._skipping is False


def test_before_reload_blocks_monitoring_rearm_until_on_reload(game):
    """set_exception_breakpoints and pause cannot re-arm sys.monitoring during Shift+R reload."""

    monitoring = renpy.debugger.monitor.monitoring

    game.debugger._before_reload()
    try:
        game.debugger.set_exception_breakpoints(True, True)
        game.debugger.pause()
        assert monitoring.get_tool(renpy.debugger.monitor.TOOL_ID) is None
        assert game.debugger._step is None
    finally:
        game.debugger._on_reload()


def test_set_expression_evaluates_container_once_and_blocks_config(game, mocker):
    """set_expression evaluates container expressions once and still blocks config mutations."""

    mocker.patch.object(renpy.exports, "restart_interaction")
    calls = []
    box = SimpleNamespace(x=0)

    def get_box():
        calls.append(1)
        return box

    renpy.store.get_box = get_box
    renpy.store.cfg_alias = renpy.store.config

    assert game.debugger.set_expression("get_box().x", "42") == 42
    assert box.x == 42
    assert len(calls) == 1

    with pytest.raises(ValueError, match="Cannot modify config"):
        game.debugger.set_expression("config.developer", "False")

    with pytest.raises(ValueError, match="Cannot modify config"):
        game.debugger.set_expression("cfg_alias.developer", "False")

    assert game.debugger.variable_inspector.set_variable(
        game.debugger.variable_inspector.SCOPE_STORE, "config", object()
    )["success"] is False


def test_normalize_path_prefers_basedir_over_gamedir(mocker, tmp_path):
    """Relative AST paths like 'game/script.rpy' resolve against basedir before gamedir."""

    from renpy.debugger.script_index import normalize_path

    real = tmp_path / "game" / "script.rpy"
    nested = tmp_path / "game" / "game" / "script.rpy"
    real.parent.mkdir(parents=True)
    nested.parent.mkdir(parents=True)
    real.write_text("label start:\n    return\n")
    nested.write_text("label nested:\n    return\n")

    mocker.patch.object(renpy.config, "basedir", str(tmp_path))
    mocker.patch.object(renpy.config, "gamedir", str(tmp_path / "game"))
    normalize_path.cache_clear()
    try:
        assert normalize_path("game/script.rpy") == str(real.resolve())
    finally:
        normalize_path.cache_clear()


def test_detach_preserves_reloading_flag(game):
    """Disconnecting mid-reload keeps _reloading True so a new client cannot arm hooks during init."""

    game.debugger._before_reload()
    game.debugger.detach()
    assert game.debugger._reloading is True

    game.debugger._on_reload()
    assert game.debugger._reloading is False


def test_run_to_line_inside_python_function_does_not_jump_to_preceding_label(game, mocker):
    """run_to_line targeting an init python function runs to the line without jumping to an unrelated label."""

    jump_spy = mocker.spy(game.debugger, "_jump")
    mocker.patch.object(renpy.display.interface, "timeout", mocker.Mock(), create=True)
    game.set_breakpoints(line("step = 1"))
    game.actions.append(lambda: game.debugger.run_to_line(game.path, line("return value")))

    stops = game.run("start")

    jump_spy.assert_not_called()
    assert stops == [("breakpoint", line("step = 1")), ("goto", line("return value"))]
    assert renpy.display.behavior.debugger_skip is False


def test_resume_does_not_restart_monitoring_when_already_watching_lines(game, mocker):
    """Plain continue keeps existing monitoring DISABLE caches instead of calling restart_events()."""

    monitoring = renpy.debugger.monitor.monitoring
    game.set_breakpoints(line("$ count = 0"))
    restart_spy = mocker.spy(monitoring, "restart_events")
    game.debugger.resume(emit_event=False)
    restart_spy.assert_not_called()


def test_move_breakpoints_refreshes_function_breakpoints(game):
    """move_breakpoints() re-resolves function breakpoints after live edits."""

    game.debugger.set_function_breakpoints([{"name": "add"}])
    node = renpy.game.script.namemap["add"]
    node.linenumber = 999

    game.debugger.move_breakpoints()

    assert game.debugger._function_breakpoints["add"].line == 999


def test_handled_exception_does_not_fire_uncaught_debugger_hook(mocker):
    """Context.run_exception_handlers skips _debugger_uncaught_exception when config.exception_handler handles it."""

    hook = mocker.Mock()
    mocker.patch.object(renpy.execution, "_debugger_uncaught_exception", hook)
    mocker.patch.object(renpy.config, "exception_handler", lambda _te: True)

    ctx = renpy.execution.Context(False)
    try:
        raise ValueError("handled")
    except ValueError:
        ctx.handle_exception()

    hook.assert_not_called()


def test_on_statement_ignored_while_evaluating(game, mocker):
    """_on_statement does not stop while call_unstopped is active, avoiding REPL-eval deadlocks."""

    game.set_breakpoints(line("$ count = 0"))
    stop_spy = mocker.spy(game.debugger, "_stop")
    node = next(n for n in renpy.game.script.namemap.values() if n.linenumber == line("$ count = 0"))

    game.debugger.call_unstopped(game.debugger._on_statement, node)

    stop_spy.assert_not_called()


def test_take_snapshot_memoizes_shared_dag():
    """take_snapshot handles deep shared DAGs linearly instead of exponential copying."""

    from renpy.debugger.core import take_snapshot

    node = [1]
    for _ in range(30):
        node = [node, node]

    snap = take_snapshot(node)
    assert snap is not node
    assert snap[0] is snap[1]


def test_set_expression_and_set_variable_block_renpy_config_module(game):
    """Both tuple-target set_expression and set_variable reject mutating renpy.config."""

    with pytest.raises(ValueError, match="config"):
        game.debugger.set_expression("a, renpy.config.developer", "(1, False)")

    ref = game.debugger.variable_inspector._get_reference(renpy.config)
    result = game.debugger.variable_inspector.set_variable(ref, "developer", False)
    assert result["success"] is False
    assert "config" in result["message"]


def test_get_goto_targets_excludes_testcases(game, mocker):
    """get_goto_targets returns labels only and omits ast.Testcase nodes."""

    tc = renpy.ast.Testcase(("game/script.rpy", 99), mocker.Mock())
    tc.name = "my_testcase"
    renpy.game.script.namemap["my_testcase"] = tc
    renpy.debugger.script_index.forget_index()
    try:
        labels = {t["label"] for t in game.debugger.get_goto_targets(game.path)}
        assert "start" in labels
        assert "my_testcase" not in labels
    finally:
        renpy.game.script.namemap.pop("my_testcase", None)
        renpy.debugger.script_index.forget_index()


def test_watchpoint_eq_and_repr_run_unstopped(game):
    """Watchpoint equality checks and formatting execute inside call_unstopped so user hooks cannot re-enter."""

    observed = []

    class Watched:
        def __init__(self, n):
            self.n = n

        def __eq__(self, other):
            observed.append(("eq", game.debugger._evaluating))
            return isinstance(other, Watched) and self.n == other.n

        def __repr__(self):
            observed.append(("repr", game.debugger._evaluating))
            return f"Watched({self.n})"

    renpy.store.watched_obj = Watched(1)
    try:
        game.debugger.set_data_breakpoints([{"dataId": "watched_obj"}])
        renpy.store.watched_obj = Watched(2)

        hit = game.debugger._check_watchpoints()
        assert hit is not None
        assert ("eq", True) in observed
        assert ("repr", True) in observed
    finally:
        renpy.python.store_dicts["store"].pop("watched_obj", None)


def test_uncaught_exception_clears_run_to_line_skipping(game):
    """An uncaught exception clears run_to_line skipping even when break-on-uncaught is disabled."""

    game.debugger.set_exception_breakpoints(False, False)
    game.debugger._run_to = (game.path, 999, "start", (1, 0), False)
    game.debugger._start_skipping()
    assert renpy.display.behavior.debugger_skip is True

    game.debugger._on_uncaught_exception(RuntimeError("boom"))

    assert game.debugger._run_to is None
    assert renpy.display.behavior.debugger_skip is False


def test_stop_resets_infinite_loop_deadline(game, mocker):
    """Resuming from a debugger stop resets the infinite-loop timer so long pauses do not false-trigger."""

    import time

    def expire_deadline():
        renpy.execution.il_first_deadline = time.time() - 10
        renpy.execution.il_second_deadline = time.time() - 5

    game.debugger.current_node = renpy.game.script.namemap["start"]
    mocker.patch.object(game.debugger, "_wait_for_resume", side_effect=expire_deadline)
    game.debugger._stop("breakpoint")

    assert renpy.execution.il_first_deadline > time.time()
    assert renpy.execution.il_second_deadline == 0


def test_attach_during_reload_defers_hook_registration(game):
    """Attaching a client while a script reload is in progress does not arm hooks until _on_reload()."""

    game.debugger._before_reload()
    assert renpy.execution._debugger_pre_statement is None

    game.debugger.attach(game)
    assert renpy.execution._debugger_pre_statement is None

    game.debugger._on_reload()
    assert renpy.execution._debugger_pre_statement == game.debugger._on_statement


def test_reload_emits_breakpoint_events_for_function_breakpoints_and_watchpoints(game, mocker):
    """Reload notifies the client when function breakpoints move/disappear or watchpoints are cleared."""

    sent = []
    mocker.patch.object(game.debugger, "_send_event", side_effect=lambda ev, body: sent.append((ev, body)))

    game.debugger.set_function_breakpoints([{"name": "add"}])
    renpy.store.watched_var = 1
    try:
        game.debugger.set_data_breakpoints([{"dataId": "watched_var"}])
        wp_id = game.debugger._watchpoints["watched_var"]["id"]
        fn_id = game.debugger._function_breakpoints["add"].id

        renpy.game.script.namemap["add"].linenumber = 777
        game.debugger._on_reload()

        assert ("breakpoint", {"reason": "removed", "breakpoint": {"id": wp_id, "verified": False}}) in sent
        assert any(
            ev == "breakpoint"
            and body["reason"] == "changed"
            and body["breakpoint"]["id"] == fn_id
            and body["breakpoint"]["line"] == 777
            and body["breakpoint"]["verified"] is True
            for ev, body in sent
        )

        sent.clear()
        saved_node = renpy.game.script.namemap.pop("add")
        try:
            game.debugger.move_breakpoints()
        finally:
            renpy.game.script.namemap["add"] = saved_node

        assert any(
            ev == "breakpoint"
            and body["reason"] == "changed"
            and body["breakpoint"]["id"] == fn_id
            and body["breakpoint"]["verified"] is False
            for ev, body in sent
        )
    finally:
        renpy.python.store_dicts["store"].pop("watched_var", None)
