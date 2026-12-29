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

"""Tests which edits are applied, and what waits until idle."""

import pytest

import renpy
from renpy import debugger, livereload
from renpy.debugger.core import DebuggerCore

SCRIPT = """\
transform a:
    xpos 1

label start:
    "Hello."
    return
"""


@pytest.fixture
def running(mocker, load_script):
    """
    Loads a script with live reload active.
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


def _xpos(transform):
    transform.update_state()
    return transform.xpos


def test_edits_are_applied(running):
    live = running(SCRIPT)
    live.write("xpos 1", "xpos 2")

    assert livereload.update([live.fn])
    assert _xpos(live.store["a"]) == 2


def test_define_edits_reload_the_game(running):
    live = running("define a = 1\n\nlabel start:\n    'Hello.'\n    return\n")
    live.write("a = 1", "a = 2")

    assert not livereload.update([live.fn])


def test_other_edits_reload_the_game(running):
    live = running(SCRIPT)
    live.write("label start:", "define config.window_title = 'x'\n\nlabel start:")

    assert not livereload.update([live.fn])


def test_errors_are_shown_until_they_are_fixed(running):
    live = running(SCRIPT)

    live.write("xpos 1", "xpos (1")
    assert livereload.update([live.fn])
    assert livereload.errors
    assert _xpos(live.store["a"]) == 1

    live.write("xpos (1", "xpos 3")
    assert livereload.update([live.fn])
    assert not livereload.errors
    assert _xpos(live.store["a"]) == 3


def test_error_in_one_file_preserves_edits_in_another(running, tmp_path):
    live = running(SCRIPT)
    other = tmp_path / "game" / "other.rpy"
    other.write_text("transform b:\n    xpos 1\n")
    initcode = []
    live.script.load_appropriate_file(".rpyc", [".rpy"], str(other.parent), "other", initcode)
    live.script.initcode.extend(initcode)

    live.write("xpos 1", "xpos 2")
    other.write_text("transform b:\n    xpos (2\n")
    assert livereload.update([live.fn, str(other)])
    assert _xpos(live.store["a"]) == 1

    other.write_text("transform b:\n    xpos 2\n")
    assert livereload.update([str(other)])
    assert (_xpos(live.store["a"]), _xpos(live.store["b"])) == (2, 2)


def test_deferred_work_is_done_when_autoreload_ends(running):
    live = running(SCRIPT)
    live.write("xpos 1", "xpos 2")
    livereload.update([live.fn])

    saved = []
    livereload.defer(lambda: saved.append("cache"))
    renpy.exports.set_autoreload(False)

    assert saved == ["cache"]
    assert live.path.with_suffix(".rpyc").exists()


def test_breakpoints_move_to_lines_that_can_run(running, mocker):
    live = running('label start:\n    "One."\n    "Two."\n\n    "Three."\n')
    core = DebuggerCore()
    try:
        mocker.patch.dict(renpy.session, {debugger._SESSION_KEY_DEBUGGER: core})
        [breakpoint] = core.set_breakpoints(live.fn, [{"line": 3}])
        assert breakpoint.line == 3

        live.write('    "Two."\n', "")
        livereload.update([live.fn])
        livereload.finish()

        assert core.breakpoint_manager.check_breakpoints(live.fn, 4)
        assert not core.breakpoint_manager.check_breakpoints(live.fn, 3)
    finally:
        core.shutdown()


def test_work_is_not_deferred_without_autoreload(running, mocker):
    running(SCRIPT)
    mocker.patch.object(renpy, "autoreload", False)

    saved = []
    livereload.defer(lambda: saved.append("cache"))
    assert saved == ["cache"]


def test_games_that_cannot_be_saved_start_again(running, mocker):
    mocker.patch.dict(renpy.session)
    mocker.patch.object(renpy.config, "save", False)
    livereload.save_game()

    assert not livereload.has_saved_game()


def test_definition_edit_preserves_ever_been_changed_for_save(running):
    live = running(SCRIPT)
    sd = renpy.python.store_dicts["store"]
    sd.begin()
    sd["runtime_var"] = 42
    assert "runtime_var" not in sd.ever_been_changed

    live.write("xpos 1", "xpos 2")
    assert livereload.update([live.fn])
    assert "runtime_var" in sd.ever_been_changed
    assert _xpos(live.store["a"]) == 2
    assert live.store["runtime_var"] == 42


def test_removing_definition_triggers_full_reload(running):
    live = running("default score = 0\nlabel start:\n    return\n")
    live.write("default score = 0\n", "")
    assert not livereload.update([live.fn])


def test_check_pending_waits_while_errors_are_active(running, mocker):
    """check_pending() does not run catch-up while unresolved live-reload errors are displayed."""

    running(SCRIPT)
    pending_update = renpy.livereload.edit.Update(changed={"start"})
    mocker.patch.object(renpy.livereload.catchup, "pending", pending_update)
    mocker.patch.object(livereload, "errors", ["NameError: broken"])
    start_mock = mocker.patch.object(renpy.livereload.catchup, "start")

    livereload.check_pending()

    assert renpy.livereload.catchup.pending is pending_update
    start_mock.assert_not_called()


def test_needs_reload_after_commit_still_renames_context(running):
    """When definitions.apply() raises NeedsReload after commit(), deleted active statements are still renamed."""

    live = running('define a = 1\nlabel start:\n    "One."\n    "Two."\n    return\n')
    one = live.find(renpy.ast.Say, "One.")
    two = live.find(renpy.ast.Say, "Two.")
    renpy.game.contexts[0].current = one.name

    live.write('define a = 1\nlabel start:\n    "One."\n', 'label start:\n')
    assert not livereload.update([live.fn])
    assert renpy.game.contexts[0].current == two.name


def test_before_reload_flushes_compiled_files(running, mocker):
    """before_reload() flushes edited .rpyc files while active and clears screen snapshots."""

    live = running(SCRIPT)
    live.write("xpos 1", "xpos 2")
    assert livereload.update([live.fn])
    assert live.fn.replace("\\", "/") in renpy.livereload.edit.stale_files

    livereload.before_reload()

    assert not renpy.livereload.edit.stale_files
    assert not renpy.livereload.screens.loaded
