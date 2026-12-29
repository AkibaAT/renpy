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

"""Tests for showing the line that an editor's cursor is on."""

import threading
from types import SimpleNamespace

import pytest

import renpy
from renpy import livereload, warp
from renpy.livereload import catchup

SCRIPT = """\
define before = 1

label start:

    "One."

    if before:
        "Two."
    else:
        "Three."

    menu:

        "Four."

        "Choice":
            "Five."

        # Comment.
        "Other choice":
            "Six."

    return

screen after():
    text "Seven."
"""


@pytest.mark.parametrize(
    "line, expected",
    [
        (4, ("Label", 3)),
        (5, ("Say", 5)),
        (6, ("Say", 5)),
        (7, ("If", 7)),
        (9, ("Say", 10)),
        (12, ("Menu", 12)),
        (16, ("Menu", 12)),
        (17, ("Say", 17)),
        (19, ("Menu", 12)),
        (20, ("Menu", 12)),
        (21, ("Say", 21)),
        (23, ("Return", 23)),
        (26, ("Init", 25)),
    ],
)
def test_lines_without_statements_belong_to_one_nearby(load_script, line, expected):
    """
    Blank lines and comments resolve to the nearest enclosing or preceding statement.
    """

    load_script(SCRIPT)
    node = warp.find_statement("game/script.rpy", line)
    actual = type(node).__name__.replace("TranslateSay", "Say"), node.linenumber
    assert actual == expected


def test_nothing_is_above_the_first_statement(load_script):
    load_script("# Comment.\n" + SCRIPT)
    assert warp.find_statement("game/script.rpy", 1) is None
    assert warp.find_statement("game/other.rpy", 1) is None


@pytest.mark.parametrize("line", [1, 26])
def test_definitions_are_not_followed(load_script, line):
    load_script(SCRIPT)
    assert warp.follow("game/script.rpy", line) is False


STORY = """\
label begin:
    $ warp()
    return
label start:
    $ one = 1
    $ stop()
    $ two = 2
    $ stop()
    $ three = 3
    return

label other:
    $ four = 4
    $ stop()
    return

label _after_warp:
    return

label _warp_end:
    $ stop()
    return
"""


class Follower:
    """
    Moves a cursor each time the game waits for the player.
    """

    def __init__(self, live, lines):
        self.live = live
        self.lines = lines
        self.ran = []
        self.restarts = 0
        self.stops = []

    def reconstruct(self, nodes, checkpoint):
        for i, _node in enumerate(nodes):
            if checkpoint is not None:
                checkpoint(i)

        self.ran.append([i.linenumber for i in nodes])

    def stop(self):
        context = renpy.game.context()
        self.stops.append(renpy.game.script.namemap[context.current].linenumber)

        if self.lines:
            line = self.lines.pop(0)

            if callable(line):
                line(self)
            else:
                warp.follow("game/script.rpy", line)
                self.stops.append("stayed")

        raise renpy.game.QuitException()

    def full_restart(self):
        self.restarts += 1
        raise renpy.game.FullRestartException()


@pytest.fixture
def follow(load_script, mocker):
    """
    Runs the story, moving the cursor from line to line.
    """

    mocker.patch.object(renpy.game, "interface", SimpleNamespace())
    mocker.patch.object(
        renpy.display,
        "interface",
        SimpleNamespace(invoke_queue=[], invoke_lock=threading.Lock(), restart_interaction=False),
    )
    mocker.patch.object(renpy.config, "context_callback", None)
    mocker.patch.object(renpy.config, "always_shown_screens", [])
    mocker.patch.object(renpy.config, "developer", True)
    mocker.patch.object(livereload, "deferred", [])
    mocker.patch.object(livereload, "errors", [])
    mocker.patch.object(livereload, "failed_files", set())
    mocker.patch.object(livereload, "last_update", None)
    mocker.patch.object(catchup, "current", None)
    mocker.patch.object(catchup, "pending", None)
    mocker.patch.object(catchup, "warp_entry", None)
    mocker.patch.object(warp, "followed", None)
    mocker.patch.object(warp, "predecessors", {})
    mocker.patch.object(warp, "predecessors_script", None)
    mocker.patch.object(warp, "saved_preview_persistent", {})
    mocker.patch.object(warp, "finish_animations")
    mocker.patch.dict(renpy.session)

    def follow(*lines):
        live = load_script(STORY)
        follower = Follower(live, list(lines))
        live.store["warp"] = warp.warp
        live.store["stop"] = follower.stop
        live.store["_rollback"] = True
        renpy.python.make_clean_stores()

        mocker.patch.object(renpy, "autoreload", True)
        mocker.patch.object(renpy.exports, "full_restart", follower.full_restart)
        mocker.patch.object(warp, "reconstruct", follower.reconstruct)

        while True:
            renpy.game.log = renpy.rollback.RollbackLog()
            renpy.game.contexts = [renpy.execution.Context(True)]
            renpy.game.context().goto_label("begin" if follower.restarts else "other")

            try:
                renpy.execution.run_context(True)
            except renpy.game.FullRestartException:
                continue
            except renpy.game.QuitException:
                return follower

    return follow


def test_only_new_statements_run_for_the_next_line(follow):
    follower = follow(6, 8, 9)

    assert follower.restarts == 1
    assert follower.ran == [[4, 5], [5, 6, 7], [7, 8]]


def test_line_above_continues_from_own_statements(follow):
    follower = follow(8, 6, 14)

    assert follower.restarts == 1
    assert follower.ran[1:] == [[], [12, 13]]


def test_line_of_last_warp_is_already_shown(follow):
    follower = follow(7, 7, 8)

    assert len(follower.ran) == 1
    assert follower.stops == [14, 8, "stayed"]


def test_returning_from_the_followed_label_shows_its_end(follow):
    assert follow(10).stops == [14, 21]


def test_open_menu_restarts_game(follow):
    def open_menu(follower):
        renpy.game.contexts.append(renpy.execution.Context(False))
        warp.follow("game/script.rpy", 8)

    follower = follow(7, open_menu)

    assert follower.restarts == 2
    assert follower.ran[-1] == [4, 5, 6, 7]


def test_edit_repeats_end_of_warp(follow):
    def edit(follower):
        follower.live.write("    $ two = 2\n", "    $ two = 2\n    $ five = 5\n")
        livereload.update([follower.live.fn])

    follower = follow(9, edit)

    assert follower.restarts == 1
    assert follower.ran[1] == [7, 8, 9]


def test_paths_match_the_script_after_an_edit(load_script, mocker):
    live = load_script(SCRIPT)
    renpy.game.script.file_stmts["game/other.rpy"] = []
    mocker.patch.object(renpy, "autoreload", True)
    mocker.patch.object(livereload, "deferred", [])
    mocker.patch.object(livereload, "errors", [])
    mocker.patch.object(livereload, "failed_files", set())
    mocker.patch.object(livereload, "last_update", None)
    mocker.patch.object(warp, "predecessors", {})
    mocker.patch.object(warp, "predecessors_script", None)
    other = warp.get_predecessors()["game/other.rpy"]

    def paths():
        return [[i.name for i in warp.find_path(n)] for n in live.statements]

    paths()
    live.write('        "Three."\n', '        "Three."\n        jump start\n')
    livereload.update([live.fn])
    edited = paths()
    assert warp.predecessors["game/other.rpy"] is other

    warp.forget_paths()
    assert paths() == edited

    live.write("    return\n", "    return\n\nlabel later:\n    return\n")
    livereload.update([live.fn])
    assert not warp.predecessors


def test_without_preview_persistent_preserves_updates(mocker):
    p = renpy.persistent.Persistent()
    p.flag = "preview"
    mocker.patch.object(renpy.game, "persistent", p)
    mocker.patch.dict(warp.saved_preview_persistent, {"flag": "orig"}, clear=True)

    with warp.without_preview_persistent():
        assert p.flag == "orig"
        p.flag = "merged"

    assert p.flag == "preview"
    warp.restore_preview_persistent()
    assert p.flag == "merged"


def test_context_warped_preserved_across_rollback_copy():
    """Context.rollback_copy preserves the warped flag."""

    ctx = renpy.execution.Context(True)
    ctx.warped = True
    assert ctx.rollback_copy().warped is True


def test_path_leads_through_other_scripts(mocker):
    mocker.patch.object(warp, "predecessors", {})
    mocker.patch.object(warp, "predecessors_script", None)

    def label(filename, name, target):
        rv = renpy.ast.Label((filename, 1), name, [], None)
        rv.next = renpy.ast.Jump((filename, 2), target, False)
        rv.next.name = f"{name} jump"
        return [rv, rv.next]

    scripts = {
        "game/a.rpy": label("game/a.rpy", "a", "b"),
        "game/b.rpy": label("game/b.rpy", "b", "c"),
        "game/c.rpy": [*label("game/c.rpy", "c", "end"), *label("game/c.rpy", "other", "c")],
    }
    namemap = {i.name: i for nodes in scripts.values() for i in nodes}
    mocker.patch.object(renpy.game, "script", SimpleNamespace(namemap=namemap, file_stmts=scripts))

    assert [i.name for i in warp.find_path(namemap["b jump"])] == ["a", "a jump", "b"]
    assert [i.name for i in warp.find_path(namemap["c jump"])] == ["other", "other jump", "c"]


def test_warped_state_belongs_to_context(mocker):
    legacy = renpy.execution.Context.__new__(renpy.execution.Context)
    mocker.patch.object(renpy.game, "contexts", [legacy])
    mocker.patch.object(warp, "warping", False)

    assert warp.is_warped() is False

    fresh = renpy.execution.Context(True)
    mocker.patch.object(renpy.game, "contexts", [fresh])
    assert warp.is_warped() is False

    fresh.warped = True
    assert warp.is_warped() is True

    mocker.patch.object(renpy.game, "contexts", [renpy.execution.Context(True)])
    assert warp.is_warped() is False


def test_follow_marks_context_warped(follow):
    follow(6)
    assert warp.is_warped() is True


def test_dynamic_character_keeps_missing_name_when_warped(mocker):
    """
    Missing dynamic character names raise normally and fall back to literal
    brackets when warped.
    """

    mocker.patch.object(renpy.config, "new_substitutions", True)
    mocker.patch.object(renpy.config, "interpolate_exprs", True)
    mocker.patch.object(
        renpy,
        "store",
        SimpleNamespace(_side_image_attributes=None, _side_image_attributes_reset=False),
    )
    mocker.patch.dict(renpy.python.store_dicts, {"store": {}}, clear=True)
    mocker.patch.object(renpy.translation, "translate_string", side_effect=lambda s, *args, **kwargs: s)

    speaker = renpy.character.ADVCharacter("missing_name", kind=renpy.defaultstore.adv, dynamic=True)

    mocker.patch.object(warp, "is_warped", return_value=False)
    with pytest.raises(NameError):
        str(speaker)

    mocker.patch.object(warp, "is_warped", return_value=True)
    assert str(speaker) == "[missing_name]"
    assert speaker.eval_dynamic_name(lambda: renpy.store.missing_name) == ("<Dynamic>", True)

    displayed = []
    mocker.patch.object(renpy.config, "new_substitutions", False)
    mocker.patch.object(renpy.exports, "mode")
    mocker.patch.object(renpy.exports, "log")
    mocker.patch.object(speaker, "do_add")
    mocker.patch.object(speaker, "do_done")
    mocker.patch.object(speaker, "do_display", side_effect=lambda who, what, **kw: displayed.append(who))
    mocker.patch.object(renpy.game, "contexts", [renpy.execution.Context(False)])

    speaker("Hello", interact=False)
    assert displayed == ["[missing_name]"]


def test_preview_variables_set_store_values(mocker):
    """
    Preview variables apply store, persistent, and substore values and restore
    persistent values when cleared.
    """

    store = SimpleNamespace()
    persistent = renpy.persistent.Persistent()
    persistent.existing = "orig"
    substore = {}
    mocker.patch.object(renpy, "store", store)
    mocker.patch.object(renpy.game, "persistent", persistent)
    mocker.patch.dict(renpy.python.store_dicts, {"store.ui_state": substore}, clear=True)
    mocker.patch.dict(warp.saved_preview_persistent, {}, clear=True)

    warp.apply_preview_variables(
        {
            "route": "Eileen",
            "persistent.existing": "preview",
            "persistent.unlocked": True,
            "persistent._internal": "nope",
            "ui_state.page": 2,
            "__bad": 1,
            "not valid": 2,
        }
    )

    assert store.route == "Eileen"
    assert persistent.existing == "preview"
    assert persistent.unlocked is True
    assert not persistent._hasattr("_internal")
    assert substore["page"] == 2
    assert not hasattr(store, "__bad")

    warp.clear_preview_variables()
    assert persistent.existing == "orig"
    assert not persistent._hasattr("unlocked")
    assert "unlocked" not in persistent.__dict__


def test_changing_preview_variables_warps_again(follow, mocker):
    """
    Following the same line with different preview variables triggers a new warp.
    """

    mocker.patch.object(warp, "last_preview_variables", None)
    follower = follow(
        7,
        lambda f: warp.follow("game/script.rpy", 7, {"route": "Eileen"}),
        lambda f: warp.follow("game/script.rpy", 7, {"route": "Lucy"}),
    )

    assert len(follower.ran) == 3
    assert warp.last_preview_variables == {"route": "Lucy"}

    warp.clear_preview_variables()
    assert warp.last_preview_variables is None


def test_forget_paths_preserves_preview_variables(mocker):
    """Live-editing a label invalidates cached paths without wiping active preview overrides."""

    persistent = renpy.persistent.Persistent()
    persistent.existing = "preview"
    mocker.patch.object(renpy.game, "persistent", persistent)
    mocker.patch.object(warp, "last_preview_variables", {"persistent.existing": "preview"})
    mocker.patch.dict(warp.saved_preview_persistent, {"existing": "orig"}, clear=True)

    warp.forget_paths()

    assert warp.last_preview_variables == {"persistent.existing": "preview"}
    assert persistent.existing == "preview"
    warp.clear_preview_variables()
    assert persistent.existing == "orig"


def test_follow_resets_start_when_entry_is_invalidated(follow, mocker):
    """If a matched rollback entry is no longer valid, follow() restarts from start=0."""

    restarts = []

    def fake_restart():
        restarts.append(warp.followed)
        raise renpy.game.FullRestartException()

    follow(7)
    mocker.patch.object(renpy.exports, "full_restart", side_effect=fake_restart)
    stale_entry = SimpleNamespace(context=SimpleNamespace(current="missing_label"))
    mocker.patch.object(renpy.livereload.catchup, "find_warp", return_value=(stale_entry, 2, 2))
    mocker.patch.object(warp, "last_preview_variables", None)

    with pytest.raises(renpy.game.FullRestartException):
        warp.follow("game/script.rpy", 9)

    assert len(restarts) == 1
    _node, _path, start, _vars = restarts[0]
    assert start == 0


def test_take_warp_preserves_preview_variables_and_flags(mocker):
    """Repeating a recorded warp keeps its original preview variables, keep_scene, and allow_fallback."""

    mocker.patch.object(renpy.config, "developer", True)
    mocker.patch.object(renpy, "autoreload", True)
    log = renpy.rollback.RollbackLog()
    ctx = renpy.execution.Context(True)
    ctx.current = "start"
    mocker.patch.object(renpy.game, "log", log)
    mocker.patch.object(renpy.game, "contexts", [ctx])
    mocker.patch.object(renpy, "session", {})

    node = renpy.ast.Pass(("game/script.rpy", 1))
    node.name = "target"
    mocker.patch.object(renpy.game, "script", SimpleNamespace(namemap={"target": node}))

    log.begin(force=True)
    renpy.livereload.catchup.record_warp([node], node, 0, variables={"route": "Eileen"}, keep_scene=True, allow_fallback=True)
    renpy.livereload.catchup.current = renpy.livereload.catchup.CatchUp(
        anchor=None, forward=0, changed=set(), known=set()
    )
    renpy.livereload.catchup.warp_entry = log.current.identifier

    seen = []
    mocker.patch.object(warp, "warp_to", side_effect=lambda *a, **kw: seen.append((a, kw)))
    mocker.patch.object(warp, "followed", None)
    mocker.patch.object(warp, "warp_spec", None)

    warp.warp()
    assert len(seen) == 1
    assert seen[0][1] == {"variables": {"route": "Eileen"}, "keep_scene": True, "allow_fallback": True}


def test_context_warped_is_excluded_from_saves():
    """Context.warped is in Context.nosave so cursor-follow fallback never leaks into saved games."""

    assert "warped" in renpy.execution.Context.nosave


def test_cli_warp_does_not_enable_cursor_follow_fallback(mocker):
    """CLI warp_to leaves is_warped() False, while allow_fallback=True enables it for cursor-follow."""

    ctx = renpy.execution.Context(True)
    ctx.goto_label = mocker.Mock()
    ctx.call = mocker.Mock()
    ctx.come_from = mocker.Mock()
    mocker.patch.object(renpy.game, "contexts", [ctx])
    mocker.patch.object(warp, "find_path", return_value=[])
    mocker.patch.object(warp, "finish_animations")
    mocker.patch.object(renpy.exports, "block_rollback")
    mocker.patch.object(renpy.livereload.catchup, "record_warp", return_value=None)

    seen_warped = []
    mocker.patch.object(warp, "reconstruct", side_effect=lambda *_args: seen_warped.append(warp.is_warped()))

    node = renpy.ast.Pass(("game/script.rpy", 1))
    node.name = "target"

    with pytest.raises(renpy.execution.RestartContext):
        warp.warp_to(node)

    assert seen_warped == [False]
    assert ctx.warped is False
    assert warp.is_warped() is False

    with pytest.raises(renpy.execution.RestartContext):
        warp.warp_to(node, allow_fallback=True)

    assert seen_warped == [False, True]
    assert ctx.warped is True
    assert warp.is_warped() is True


def test_follow_rejects_foreign_translate_blocks(mocker):
    """follow() refuses foreign-language translations, string translations, and rpy directives."""

    mocker.patch.object(renpy.config, "developer", True)
    nodes = [
        renpy.ast.Translate(("game/tl/es/script.rpy", 1), "id_1", "spanish", []),
        renpy.ast.TranslateSay(("game/tl/es/script.rpy", 2), None, "Hola", None, language="spanish"),
        renpy.ast.TranslateString(("game/tl/es/script.rpy", 3), "spanish", "Hi", "Hola", ("game/tl/es/script.rpy", 3)),
        renpy.ast.RPY(("game/script.rpy", 1), ("python", "early")),
    ]
    for node in nodes:
        mocker.patch.object(warp, "find_statement", return_value=node)
        assert warp.follow(node.filename, node.linenumber) is False


def test_warp_to_restores_previous_preview_persistent_before_reconstruct(mocker):
    """warp_to restores prior preview persistent overrides before reconstruct() replays statements."""

    persistent = renpy.persistent.Persistent()
    persistent.flag = "stale_preview"
    mocker.patch.object(renpy.game, "persistent", persistent)
    mocker.patch.dict(warp.saved_preview_persistent, {"flag": "real"}, clear=True)

    ctx = renpy.execution.Context(True)
    ctx.goto_label = mocker.Mock()
    ctx.call = mocker.Mock()
    ctx.come_from = mocker.Mock()
    mocker.patch.object(renpy.game, "contexts", [ctx])
    mocker.patch.object(warp, "find_path", return_value=[])
    mocker.patch.object(warp, "finish_animations")
    mocker.patch.object(renpy.exports, "block_rollback")
    mocker.patch.object(renpy.livereload.catchup, "record_warp", return_value=None)

    seen_during_reconstruct = []
    mocker.patch.object(warp, "reconstruct", side_effect=lambda *_args: seen_during_reconstruct.append(persistent.flag))

    node = renpy.ast.Pass(("game/script.rpy", 1))
    node.name = "target"

    with pytest.raises(renpy.execution.RestartContext):
        warp.warp_to(node, variables={"persistent.flag": "new_preview"}, allow_fallback=True)

    assert seen_during_reconstruct == ["real"]
    assert persistent.flag == "new_preview"
    warp.restore_preview_persistent()


def test_foreign_translate_block_children_do_not_leak_into_predecessors():
    """Child statements inside foreign-language Translate blocks are excluded from warp predecessor maps."""

    jump_node = renpy.ast.Jump(("game/tl/fr/script.rpy", 2), "after", False)
    jump_node.name = ("game/tl/fr/script.rpy", 2, 1)
    tl_node = renpy.ast.Translate(("game/tl/fr/script.rpy", 1), "id_1", "french", [jump_node])
    tl_node.name = ("game/tl/fr/script.rpy", 1, 1)

    preds, jumps = warp._find_predecessors_and_jumps([tl_node])

    assert preds == {}
    assert jumps == set()


def test_follow_skips_rollback_when_rollback_disabled_and_rejects_empty_param_label(mocker):
    """follow() refuses empty parameterized labels and falls back to full_restart when rollback is disabled."""

    mocker.patch.object(renpy.config, "developer", True)

    empty_param = renpy.ast.Label(
        ("game/script.rpy", 1),
        "empty",
        [],
        renpy.parameter.Signature([renpy.parameter.Parameter("x", renpy.parameter.Parameter.POSITIONAL_OR_KEYWORD)]),
    )
    empty_param.next = None
    mocker.patch.object(warp, "find_statement", return_value=empty_param)
    mocker.patch.object(warp, "find_path", return_value=[])
    assert warp.follow("game/script.rpy", 1) is False

    node = renpy.ast.Pass(("game/script.rpy", 2))
    node.name = "target"
    lbl = renpy.ast.Label(("game/script.rpy", 1), "start", [node], None)
    mocker.patch.object(warp, "find_statement", return_value=node)
    mocker.patch.object(warp, "find_path", return_value=[lbl])

    ctx = renpy.execution.Context(False)
    mocker.patch.object(renpy.game, "contexts", [ctx])
    restarted = []
    mocker.patch.object(renpy.exports, "full_restart", side_effect=lambda: (restarted.append(True), (_ for _ in ()).throw(renpy.game.FullRestartException())))

    with pytest.raises(renpy.game.FullRestartException):
        warp.follow("game/script.rpy", 2)

    assert restarted == [True]
    warp.followed = None


def test_warp_consumes_pending_follow_after_reload(load_script, mocker):
    """warp() warps to FOLLOW_AFTER_RELOAD, applies preview variables, and clears reload state."""

    load_script(STORY)
    mocker.patch.object(renpy.config, "developer", True)
    mocker.patch.object(warp, "followed", None)
    mocker.patch.object(warp, "_restart_warp", None)
    mocker.patch.object(warp, "warp_spec", None)
    mocker.patch.object(warp, "last_preview_variables", None)
    mocker.patch.object(warp, "predecessors", {})
    mocker.patch.object(warp, "predecessors_script", None)
    mocker.patch.object(warp, "finish_animations")
    mocker.patch.object(warp, "saved_preview_persistent", {})
    ctx = renpy.execution.Context(True)
    ctx.goto_label("begin")
    mocker.patch.object(renpy.game, "contexts", [ctx])
    mocker.patch.object(renpy.game, "log", renpy.rollback.RollbackLog())
    mocker.patch.object(renpy.game, "interface", SimpleNamespace())
    mocker.patch.dict(
        renpy.session,
        {
            warp.FOLLOW_AFTER_RELOAD: ("game/script.rpy", 8, {"preview_flag": 42}),
            "_live_reload_saved_game": b"stale",
            "_reload_slot": "_reload-1",
            "_reload_screen": "preferences",
        },
        clear=True,
    )

    debugger = SimpleNamespace(begin_follow=mocker.Mock(), _following=False)
    mocker.patch("renpy.debugger.get_debugger", return_value=debugger)

    with pytest.raises(renpy.execution.RestartContext):
        warp.warp()

    assert warp.FOLLOW_AFTER_RELOAD not in renpy.session
    assert "_live_reload_saved_game" not in renpy.session
    assert "_reload_slot" not in renpy.session
    assert "_reload_screen" not in renpy.session
    assert renpy.store.preview_flag == 42
    assert warp.last_preview_variables == {"preview_flag": 42}
    assert renpy.game.context().warped is True
    assert renpy.game.context().return_stack == ["_warp_end"]
    debugger.begin_follow.assert_called_once()
    warp.clear_preview_variables()


def test_warp_keeps_reload_state_when_pending_follow_is_not_in_label(load_script, mocker):
    """When FOLLOW_AFTER_RELOAD points outside a label, warp() leaves reload session keys for _load_reload_game."""

    load_script(SCRIPT)
    mocker.patch.object(renpy.config, "developer", True)
    mocker.patch.object(warp, "followed", None)
    mocker.patch.object(warp, "_restart_warp", None)
    mocker.patch.object(warp, "warp_spec", None)
    mocker.patch.object(warp, "predecessors", {})
    mocker.patch.object(warp, "predecessors_script", None)
    mocker.patch.dict(
        renpy.session,
        {
            warp.FOLLOW_AFTER_RELOAD: ("game/script.rpy", 1, None),
            "_live_reload_saved_game": b"keep-me",
        },
        clear=True,
    )

    warp.warp()

    assert warp.FOLLOW_AFTER_RELOAD not in renpy.session
    assert renpy.session["_live_reload_saved_game"] == b"keep-me"


def test_iter_story_stmts_linear_on_deep_nesting():
    """_iter_story_stmts visits each AST node once instead of recursing exponentially on nested blocks."""

    leaf = renpy.ast.Pass(("game/script.rpy", 20))
    leaf.name = ("game/script.rpy", 20)
    node = leaf
    for depth in range(15, 0, -1):
        parent = renpy.ast.If(("game/script.rpy", depth), [("True", [node])])
        parent.name = ("game/script.rpy", depth)
        node = parent

    yielded = list(warp._iter_story_stmts([node]))
    assert len(yielded) == 16
    assert yielded[-1] is leaf


def test_warp_to_keeps_warping_true_during_finish_animations(mocker):
    """finish_animations() runs while warping and following_warp are still active."""

    ctx = renpy.execution.Context(True)
    ctx.goto_label = mocker.Mock()
    ctx.come_from = mocker.Mock()
    mocker.patch.object(renpy.game, "contexts", [ctx])
    mocker.patch.object(warp, "find_path", return_value=[])
    mocker.patch.object(warp, "reconstruct")
    mocker.patch.object(renpy.exports, "block_rollback")
    mocker.patch.object(renpy.livereload.catchup, "record_warp", return_value=None)

    observed = []
    mocker.patch.object(
        warp,
        "finish_animations",
        side_effect=lambda: observed.append((warp.warping, warp.is_warped())),
    )

    node = renpy.ast.Pass(("game/script.rpy", 1))
    node.name = "target"

    with pytest.raises(renpy.execution.RestartContext):
        warp.warp_to(node, allow_fallback=True)

    assert observed == [(True, True)]
    assert warp.warping is False
    assert warp.following_warp is False


def test_dynamic_character_str_fallback_escapes_braces(mocker):
    """ADVCharacter.__str__ escapes braces on fallback so dict literals do not break text tag parsing."""

    mocker.patch.dict(renpy.python.store_dicts, {"store": {}}, clear=True)
    mocker.patch.object(warp, "is_warped", return_value=True)

    speaker = renpy.character.ADVCharacter('missing_dict[{"a": 1}]', kind=renpy.defaultstore.adv, dynamic=True)
    text = str(speaker)
    assert text == '[missing_dict[{{"a": 1}]]'
    assert renpy.exports.check_text_tags(f"Hello {text}!") is None


def test_record_warp_gates_plain_cli_warp(mocker):
    """record_warp skips checkpointing on plain CLI --warp but records when live reload or debugger is active."""

    mocker.patch.object(renpy.config, "developer", True)
    mocker.patch.object(renpy, "autoreload", False)
    mocker.patch("renpy.debugger.get_debugger", return_value=None)
    log = renpy.rollback.RollbackLog()
    ctx = renpy.execution.Context(True)
    ctx.current = "start"
    mocker.patch.object(renpy.game, "log", log)
    mocker.patch.object(renpy.game, "contexts", [ctx])
    mocker.patch.object(renpy, "session", {})

    node = renpy.ast.Pass(("game/script.rpy", 1))
    node.name = "target"
    log.begin(force=True)

    assert renpy.livereload.catchup.record_warp([node], node, 0) is None
    assert renpy.session == {}

    mocker.patch("renpy.debugger.get_debugger", return_value=SimpleNamespace())
    assert renpy.livereload.catchup.record_warp([node], node, 0) is not None
    assert renpy.livereload.catchup.WARPS in renpy.session


def test_preview_persistent_preserves_real_writes_and_clear(mocker):
    """Real game writes and persistent._clear() are not lost or resurrected by preview persistent tracking."""

    p = renpy.persistent.Persistent()
    p.flag = "orig"
    p.items = ["base"]
    mocker.patch.object(renpy.game, "persistent", p)
    mocker.patch.dict(warp.saved_preview_persistent, {}, clear=True)
    mocker.patch.dict(warp.applied_preview_persistent, {}, clear=True)
    mocker.patch.object(renpy.exports, "execute_default_statement")

    warp.apply_preview_variables({"persistent.flag": "preview", "persistent.items": ["p"]})
    assert p.flag == "preview"

    # Real game code writes to flag and mutates items in place.
    p.flag = "real"
    p.items.append("added")

    with warp.without_preview_persistent():
        assert p.flag == "real"
        assert p.items == ["p", "added"]

    warp.restore_preview_persistent()
    assert p.flag == "real"
    assert p.items == ["p", "added"]

    # _clear() drops tracked preview overrides so restore_preview_persistent cannot resurrect them.
    warp.apply_preview_variables({"persistent.cleared_key": "preview"})
    p._clear()
    warp.restore_preview_persistent()
    assert "cleared_key" not in p.__dict__
