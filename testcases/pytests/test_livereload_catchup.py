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

"""Tests that the game follows edits with the same choices."""

import threading
from types import SimpleNamespace

import pytest

import renpy
from renpy import livereload
from renpy.livereload import catchup

SCRIPT = """\
label start:
    $ score = 0
    $ items = []
    $ first = ask("First?")
    $ score += 1
    call add
    $ second = ask("Second?")
    $ items.append(second)
    $ third = ask("Third?")
    $ ask("Fourth?")
    return

label add:
    $ score += 10
    return
"""


class Player:
    """
    Answers questions, and edits the script at some of them.
    """

    def __init__(self, live, edits):
        self.live = live
        self.edits = edits
        self.asked = []

    def ask(self, question):
        """
        Does what an interaction does with recorded answers and edits.
        """

        renpy.game.context().info._current_interact_type = "menu"
        given = catchup.answer(renpy.exports.roll_forward_info(), False)

        if given is not None:
            answer = given[0]
        else:
            self.asked.append(question)

            if question in self.edits:
                self.live.write(*self.edits.pop(question))
                assert livereload.update([self.live.fn])

            answer = f"answer {len(self.asked)}"

        renpy.exports.checkpoint(answer)
        return answer


@pytest.fixture
def play(load_script, mocker):
    """
    Runs the script, making edits when questions are asked.
    """

    mocker.patch.object(renpy.game, "interface", SimpleNamespace())
    mocker.patch.object(
        renpy.display,
        "interface",
        SimpleNamespace(invoke_queue=[], invoke_lock=threading.Lock(), restart_interaction=False),
    )
    mocker.patch.object(renpy.config, "context_callback", None)
    mocker.patch.object(renpy.config, "always_shown_screens", [])
    mocker.patch.object(livereload, "failed_files", set())
    mocker.patch.object(catchup, "current", None)
    mocker.patch.object(catchup, "pending", None)
    mocker.patch.object(catchup, "warp_entry", None)
    mocker.patch.object(renpy.config, "developer", True)
    mocker.patch.dict(renpy.session)

    def play(edits, source=SCRIPT):
        live = load_script(source)
        player = Player(live, dict(edits))
        live.store["ask"] = player.ask
        live.store["_rollback"] = True
        renpy.python.make_clean_stores()

        mocker.patch.object(renpy, "autoreload", True)
        renpy.game.log = renpy.rollback.RollbackLog()
        renpy.game.contexts = [renpy.execution.Context(True)]
        renpy.game.context().goto_label("start")
        renpy.execution.run_context(True)

        return player

    yield play
    livereload.finish()


def test_edit_to_earlier_line_keeps_answers(play):
    player = play({"Third?": ("$ score += 1\n", "$ score += 100\n")})

    store = player.live.store
    assert store["score"] == 110
    assert (store["first"], store["second"]) == ("answer 1", "answer 2")
    assert store["items"] == ["answer 2"]
    assert player.asked == ["First?", "Second?", "Third?", "Third?", "Fourth?"]


def test_edit_in_called_label_is_followed(play):
    player = play({"Third?": ("    $ score += 10\n", "    $ score += 5\n    $ score += 6\n")})

    assert player.live.store["score"] == 12
    assert player.asked.count("Second?") == 1


def test_edit_to_later_line_does_not_rerun(play):
    player = play({"First?": ("$ items.append(second)", "$ items.append('new')")})

    assert player.live.store["items"] == ["new"]
    assert player.asked == ["First?", "Second?", "Third?", "Fourth?"]


def test_new_question_is_asked(play):
    player = play({"Third?": ('$ first = ask("First?")\n', '$ first = ask("First?")\n    $ new = ask("New?")\n')})

    assert player.asked.index("New?") > player.asked.index("Third?")
    assert player.live.store["new"] == f"answer {player.asked.index('New?') + 1}"
    assert player.live.store["first"] == "answer 1"


def test_removing_the_current_line_continues_after_it(play):
    player = play({"Third?": ('    $ third = ask("Third?")\n', "")})

    assert player.asked == ["First?", "Second?", "Third?", "Fourth?"]
    assert "third" not in player.live.store


def test_several_edits_in_a_row(play):
    player = play({
        "Second?": ("$ score += 1\n", "$ score += 2\n"),
        "Third?": ("$ score += 2\n", "$ score += 3\n"),
        "Fourth?": ("    $ score += 10\n", "    $ score += 20\n"),
    })

    assert player.live.store["score"] == 23
    assert player.live.store["items"] == [player.live.store["second"]]


WARP_SCRIPT = """\
label start:
    $ warp()

label story:
    scene one
    "Skipped."
    $ first = ask("First?")
    $ ask("Second?")
    return

label _after_warp:
    return

label _warp_end:
    return
"""


def test_edit_before_warp_reruns_warp(play, mocker):
    ran = []

    def warp():
        if not ran:
            renpy.warp.warp_to(next(i for i in renpy.game.script.namemap.values() if i.linenumber == 7))

        renpy.warp.warp()

    mocker.patch.object(renpy.warp, "reconstruct", lambda nodes, _: ran.append([type(i).__name__ for i in nodes]))
    mocker.patch.object(renpy.warp, "finish_animations")
    mocker.patch.dict(renpy.python.store_dicts["store"], warp=warp)
    searches = mocker.spy(renpy.warp, "find_path")
    player = play({"Second?": ("    scene one\n", "    scene one\n    scene two\n")}, WARP_SCRIPT)

    assert [i.count("Scene") for i in ran] == [1, 2]
    assert searches.call_count == 1
    assert player.asked == ["First?", "Second?", "Second?"]


def test_entry_without_trace_is_followed(play, mocker):
    edits = {"Second?": ("    $ items = []\n", "    $ items = [0]\n")}
    update = livereload.update

    def without_traces(filenames):
        renpy.session.pop("_live_reload_traces")
        return update(filenames)

    mocker.patch.object(livereload, "update", without_traces)
    player = play(edits)

    assert player.asked == ["First?", "Second?", "Second?", "Third?", "Fourth?"]
    assert player.live.store["items"] == [0, "answer 3"]


def test_statements_after_a_long_warp_are_recorded(play, mocker):
    traces = []

    def warp():
        nodes = list(renpy.game.script.namemap.values())
        catchup.record_warp(nodes, nodes[-1])
        catchup.before_statement(renpy.game.context(), nodes[0])
        traces.append(list(catchup.get_traces()[renpy.game.log.current.identifier]))

    mocker.patch.object(catchup, "TRACE_LENGTH", 2)
    mocker.patch.dict(renpy.python.store_dicts["store"], warp=warp)
    play({}, "label start:\n    $ warp()\n    return\n")

    nodes = list(renpy.game.script.namemap.values())
    assert len(nodes) > 2
    assert traces[0][-1] == nodes[0].name
    assert len(traces[0]) == len(nodes) + 2


def test_rename_clears_incompatible_forward_data(load_script, mocker):
    """Renaming a deleted statement onto a different statement drops its stale roll-forward payload."""

    load_script('label start:\n    "Line."\n    call helper\n    menu:\n        "A":\n            pass\n    return\nlabel helper:\n    return\n')
    say_node = next(n for n in renpy.game.script.namemap.values() if isinstance(n, renpy.ast.Say))
    call_node = next(n for n in renpy.game.script.namemap.values() if isinstance(n, renpy.ast.Call))
    menu_node = next(n for n in renpy.game.script.namemap.values() if isinstance(n, renpy.ast.Menu))
    old_menu_name = ("game/script.rpy", 99, 1)
    old_screen_name = ("game/script.rpy", 100, 1)

    rb_say = renpy.rollback.Rollback()
    rb_say.context = renpy.game.context().rollback_copy()
    rb_say.context.current = old_menu_name
    rb_say.forward = 1

    rb_screen = renpy.rollback.Rollback()
    rb_screen.context = renpy.game.context().rollback_copy()
    rb_screen.context.current = old_screen_name
    rb_screen.forward = 42

    rb_kept_menu = renpy.rollback.Rollback()
    rb_kept_menu.context = renpy.game.context().rollback_copy()
    rb_kept_menu.context.current = menu_node.name
    rb_kept_menu.forward = 0

    log = renpy.rollback.RollbackLog()
    log.log = [rb_say, rb_screen, rb_kept_menu]
    log.current = rb_kept_menu
    log.forward = [
        SimpleNamespace(name=old_menu_name, data=1),
        SimpleNamespace(name=old_screen_name, data=42),
        SimpleNamespace(name=menu_node.name, data=0),
    ]

    mocker.patch.object(renpy.game, "log", log)
    update = renpy.livereload.edit.Update(moved={old_menu_name: say_node.name, old_screen_name: call_node.name})
    catchup.rename(update)

    assert rb_say.context.current == say_node.name
    assert rb_say.forward is None
    assert rb_screen.context.current == call_node.name
    assert rb_screen.forward is None
    assert rb_kept_menu.forward == 0
    assert [(i.name, i.data) for i in log.forward] == [(menu_node.name, 0)]


def test_catchup_answer_does_not_abort_before_arriving_in_loop(load_script, mocker):
    """catchup.answer() replays recorded forward input when passing the anchor on an earlier loop iteration."""

    load_script('label start:\n    "Loop."\n    return\n')
    say_node = next(n for n in renpy.game.script.namemap.values() if isinstance(n, renpy.ast.Say))
    ctx = renpy.game.context()
    ctx.current = say_node.name
    ctx.rollback = True

    log = renpy.rollback.RollbackLog()
    log.forward = [SimpleNamespace(name=say_node.name, data=True), SimpleNamespace(name=say_node.name, data=True)]
    mocker.patch.object(renpy.game, "log", log)
    mocker.patch.object(renpy.exports, "roll_forward_core", side_effect=lambda v: v)

    # Anchor equals current node, but forward still has more entries than target (1), so arriving is False.
    mocker.patch.object(catchup, "current", catchup.CatchUp(say_node.name, 1, {say_node.name}, set()))
    assert catchup.answer(True, False) == (True,)
    assert catchup.current is not None

    # Once forward shrinks to target, arriving is True and catchup stops at anchor.
    log.forward.pop()
    assert catchup.answer(True, False) is None
    assert catchup.current is None


def test_rename_clears_forward_for_deleted_say_and_edited_menu(load_script, mocker):
    """
    Deleting an earlier Say clears its remapped forward entry so the anchor Say
    is not skipped, and editing a Menu's choices clears its stale choice index.
    """

    load_script(
        'label start:\n'
        '    "First."\n'
        '    "Second."\n'
        '    menu:\n'
        '        "A":\n'
        '            pass\n'
        '    return\n'
    )
    says = [n for n in renpy.game.script.namemap.values() if isinstance(n, renpy.ast.Say)]
    menu_node = next(n for n in renpy.game.script.namemap.values() if isinstance(n, renpy.ast.Menu))
    deleted_say = ("game/script.rpy", 99, 1)

    rb_deleted = renpy.rollback.Rollback()
    rb_deleted.context = renpy.game.context().rollback_copy()
    rb_deleted.context.current = deleted_say
    rb_deleted.forward = False

    rb_kept = renpy.rollback.Rollback()
    rb_kept.context = renpy.game.context().rollback_copy()
    rb_kept.context.current = says[0].name
    rb_kept.forward = False

    rb_menu = renpy.rollback.Rollback()
    rb_menu.context = renpy.game.context().rollback_copy()
    rb_menu.context.current = menu_node.name
    rb_menu.forward = 0

    log = renpy.rollback.RollbackLog()
    log.log = [rb_deleted, rb_kept, rb_menu]
    log.current = rb_menu
    log.forward = [
        SimpleNamespace(name=deleted_say, data=False),
        SimpleNamespace(name=says[0].name, data=False),
        SimpleNamespace(name=menu_node.name, data=0),
    ]
    mocker.patch.object(renpy.game, "log", log)

    update = renpy.livereload.edit.Update(
        moved={deleted_say: says[0].name},
        changed_menus={menu_node.name},
    )
    catchup.rename(update)

    assert rb_deleted.forward is None
    assert rb_kept.forward is False
    assert rb_menu.forward is None
    assert [(i.name, i.data) for i in log.forward] == [(says[0].name, False)]


def test_failed_rollback_clears_catchup_current(load_script, mocker):
    """If rollback_core cannot find the target entry, catchup state is cleared."""

    load_script("label start:\n    return\n")
    log = renpy.rollback.RollbackLog()
    log.current = renpy.rollback.Rollback()
    mocker.patch.object(renpy.game, "log", log)
    mocker.patch.object(catchup, "current", catchup.CatchUp("start", 0, set(), set()))
    mocker.patch.object(catchup, "warp_entry", 123)

    log.rollback_core(0, greedy=False, entry=object())

    assert catchup.current is None
    assert catchup.warp_entry is None


def test_take_warp_with_nonzero_start_rolls_back_to_start_zero(load_script, mocker):
    """An unmendable mid-warp checkpoint (start > 0) rolls back to start == 0 instead of double-replaying."""

    load_script('label start:\n    "One."\n    "Two."\n    return\n')
    nodes = [n for n in renpy.game.script.namemap.values() if isinstance(n, renpy.ast.Say)]
    log = renpy.rollback.RollbackLog()
    mocker.patch.object(renpy.game, "log", log)
    mocker.patch.object(renpy.config, "developer", True)
    mocker.patch.object(renpy, "autoreload", True)

    ctx = renpy.game.context()
    ctx.current = "start"
    log.begin(force=True)
    entry0 = log.current
    catchup.record_warp(nodes, nodes[-1], 0)

    log.begin(force=True)
    entry1 = log.current
    catchup.record_warp(nodes, nodes[-1], 1)

    mocker.patch.object(renpy.warp, "mend_path", return_value=None)
    mocker.patch.object(catchup, "current", catchup.CatchUp(None, 0, set(), set()))
    mocker.patch.object(catchup, "warp_entry", entry1.identifier)

    with pytest.raises(renpy.rollback.RollbackException) as exc:
        catchup.take_warp()

    assert exc.value.entry is entry0
    assert catchup.warp_entry == entry0.identifier
