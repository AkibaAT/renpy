# Copyright 2004-2026 Tom Rothamel <pytom@bishoujo.us>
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


"""Tests which edits are applied, and what waits until idle."""

import gc

import pytest

import renpy
from renpy import debugger, livereload
from renpy.debugger.core import DebuggerCore

SCRIPT = """\
define a = 1

label start:
    "Hello."
    return
"""


@pytest.fixture
def running(mocker, load_script):
    """
    Loads a script with edits applied, then restores garbage collection.
    """

    def run(source):
        live = load_script(source)
        mocker.patch.object(renpy, "autoreload", True)
        return live

    for name, value in (("deferred", []), ("errors", []), ("failed_files", set()), ("idle_start", 0.0)):
        mocker.patch.object(livereload, name, value)

    mocker.patch.object(livereload, "last_update", 0.0)
    mocker.patch.object(renpy.config, "always_shown_screens", [])

    yield run

    gc.unfreeze()
    gc.enable()


def test_edits_are_applied(running):
    """An edit changes the running game, without a reload."""

    live = running(SCRIPT)
    live.write("a = 1", "a = 2")

    assert livereload.update([live.fn])
    assert live.store["a"] == 2


def test_other_edits_reload_the_game(running):
    """The caller reloads when an edit can't be applied."""

    live = running(SCRIPT)
    live.write("define a = 1\n", "define a = 1\ndefine config.window_title = 'x'\n")

    assert not livereload.update([live.fn])


def test_errors_are_shown_until_they_are_fixed(running):
    """A script with an error doesn't stop the game."""

    live = running(SCRIPT)

    live.write("a = 1", "a = (1")
    assert livereload.update([live.fn])
    assert livereload.errors
    assert live.store["a"] == 1

    live.write("a = (1", "a = 3")
    assert livereload.update([live.fn])
    assert not livereload.errors
    assert live.store["a"] == 3


def test_an_error_in_one_file_does_not_lose_edits_to_another(running, tmp_path):
    """Files saved together are applied together."""

    live = running(SCRIPT)
    other = tmp_path / "game" / "other.rpy"
    other.write_text("define b = 1\n")
    initcode = []
    live.script.load_appropriate_file(".rpyc", [".rpy"], str(other.parent), "other", initcode)
    live.script.initcode.extend(initcode)

    live.write("a = 1", "a = 2")
    other.write_text("define b = (2\n")
    assert livereload.update([live.fn, str(other)])
    assert live.store["a"] == 1

    other.write_text("define b = 2\n")
    assert livereload.update([str(other)])
    assert (live.store["a"], live.store["b"]) == (2, 2)


def test_garbage_is_collected_once_the_game_is_idle(running):
    """Collections are too slow to run before the edited frame."""

    live = running(SCRIPT)
    live.write("a = 1", "a = 2")
    livereload.update([live.fn])

    livereload.idle()
    assert not gc.isenabled()

    livereload.last_update -= livereload.IDLE_TIME

    for _i in range(5):
        livereload.idle()

    assert gc.isenabled()


def test_deferred_work_is_done_when_autoreload_ends(running, mocker):
    """The game stops calling idle once autoreload ends."""

    live = running(SCRIPT)
    live.write("a = 1", "a = 2")
    livereload.update([live.fn])

    saved = []
    livereload.defer(lambda: saved.append("cache"))
    renpy.exports.set_autoreload(False)

    assert saved == ["cache"]
    assert gc.isenabled()


def test_breakpoints_move_to_lines_that_can_run(running, mocker):
    """A breakpoint on a removed line moves down."""

    live = running('label start:\n    "One."\n    "Two."\n\n    "Three."\n')
    core = DebuggerCore()
    mocker.patch.dict(renpy.session, {debugger._SESSION_KEY_DEBUGGER: core})
    [breakpoint] = core.set_breakpoints(live.fn, [{"line": 3}])
    assert breakpoint.line == 3

    live.write('    "Two."\n', "")
    livereload.update([live.fn])
    livereload.finish()

    assert core.breakpoint_manager.check_breakpoint(live.fn, 4) is not None
    assert core.breakpoint_manager.check_breakpoint(live.fn, 3) is None


def test_work_is_not_deferred_without_autoreload(running, mocker):
    """Games that players run write their caches as they start."""

    running(SCRIPT)
    mocker.patch.object(renpy, "autoreload", False)

    saved = []
    livereload.defer(lambda: saved.append("cache"))
    assert saved == ["cache"]


def test_a_reload_keeps_the_game_in_memory(running, mocker):
    """The saved game is only loaded once."""

    mocker.patch.dict(renpy.session)
    mocker.patch.object(renpy.loadsave, "dump_log", return_value=b"state")
    mocker.patch.object(livereload, "start_display")
    load = mocker.patch.object(renpy.loadsave, "load_log")
    assert not livereload.has_saved_game()

    livereload.save_game()
    assert livereload.has_saved_game()

    livereload.load_game()
    load.assert_called_once_with(b"state")
    assert not livereload.has_saved_game()


def test_games_that_cannot_be_saved_start_again(running, mocker):
    """A reload doesn't save when config.save is false."""

    mocker.patch.dict(renpy.session)
    mocker.patch.object(renpy.config, "save", False)
    livereload.save_game()

    assert not livereload.has_saved_game()


def test_replaced_objects_are_freed_once_the_game_is_shown(running, mocker):
    """Freeing the previous run takes longer than a frame."""

    mocker.patch.dict(renpy.session, {livereload.REPLACED: [object()]})
    mocker.patch.object(livereload, "gc")
    livereload.collect_garbage()

    assert livereload.REPLACED not in renpy.session
