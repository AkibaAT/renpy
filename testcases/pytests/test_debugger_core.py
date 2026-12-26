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


# ruff: noqa: F811

"""Tests for stopping, stepping and changing values."""

import pytest

import renpy
from renpy.debugger.core import StepMode

from .debugger_harness import SCRIPT, game, line  # noqa: F401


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
    """The interface stops the game when no statement runs."""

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
    """Each exception stops the game once."""

    game.debugger.set_exception_breakpoints(True, True)

    with pytest.raises(ZeroDivisionError):
        game.run("broken")

    assert game.stops == [("exception", line("raise KeyError")), ("exception", line("$ 1 / 0"))]


def test_condition_and_hit_count(game):
    """Only hits that meet the condition are counted."""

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
    """A breakpoint that no code can reach isn't verified."""

    last_line = len(SCRIPT.splitlines()) + 1
    bps = game.set_breakpoints(line("label add") - 1, line("def increase"), last_line + 1)

    assert [(i.line, i.verified) for i in bps] == [
        (line("label add"), True),
        (line("step = 1"), True),
        (last_line + 1, False),
    ]


def test_run_to_line_keeps_settings(game, mocker):
    """The game skips on the way, keeping its breakpoints."""

    mocker.patch.object(renpy.config, "skip_delay", 75)
    mocker.patch.object(renpy.game.preferences, "skip_unseen", False)
    game.set_breakpoints(line("call add"))
    game.actions.append(lambda: game.debugger.run_to_line(game.path, line("$ after = count")))
    game.actions.append(lambda: None)
    renpy.display.interface.timeout = lambda time: None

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
    game.debugger.detach()
    game.debugger.attach(game)

    assert game.run("start") == []


def test_no_python_is_watched_without_breakpoints(game):
    """Python only slows down when it can stop the game."""

    monitoring = renpy.debugger.monitor.monitoring

    assert monitoring.get_tool(renpy.debugger.monitor.TOOL_ID) is None
    game.set_breakpoints(line("call add"))
    assert monitoring.get_events(renpy.debugger.monitor.TOOL_ID) == monitoring.events.LINE
    game.set_breakpoints()
    assert monitoring.get_events(renpy.debugger.monitor.TOOL_ID) == 0
