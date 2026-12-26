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


"""Tests that the game follows edits with the same choices."""

import types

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
    """Answers questions, and edits the script at some of them."""

    def __init__(self, live, edits):
        self.live = live
        self.edits = edits
        self.asked = []

    def ask(self, question):
        """Does what an interaction does with recorded answers and edits."""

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
    """Runs the script, making edits when questions are asked."""

    mocker.patch.object(renpy.game, "interface", types.SimpleNamespace())
    mocker.patch.object(renpy.display, "interface", types.SimpleNamespace(invoke_queue=[], restart_interaction=False))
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


def test_an_edit_to_an_earlier_line_keeps_the_answers(play):
    """
    Lines before the edit only count once, without asking again.
    """

    player = play({"Third?": ("$ score += 1\n", "$ score += 100\n")})

    store = player.live.store
    assert store["score"] == 110
    assert (store["first"], store["second"]) == ("answer 1", "answer 2")
    assert store["items"] == ["answer 2"]
    assert player.asked == ["First?", "Second?", "Third?", "Third?", "Fourth?"]


def test_an_edit_in_a_called_label_is_followed(play):
    """Return addresses have to survive the second call."""

    player = play({"Third?": ("    $ score += 10\n", "    $ score += 5\n    $ score += 6\n")})

    assert player.live.store["score"] == 12
    assert player.asked.count("Second?") == 1


def test_an_edit_to_a_later_line_does_not_run_anything_again(play):
    """The game hasn't reached the edited line."""

    player = play({"First?": ("$ items.append(second)", "$ items.append('new')")})

    assert player.live.store["items"] == ["new"]
    assert player.asked == ["First?", "Second?", "Third?", "Fourth?"]


def test_a_new_question_is_asked(play):
    """The catch up stops at an unanswered question."""

    player = play({"Third?": ('$ first = ask("First?")\n', '$ first = ask("First?")\n    $ new = ask("New?")\n')})

    assert player.asked.index("New?") > player.asked.index("Third?")
    assert player.live.store["new"].startswith("answer")
    assert player.live.store["first"] == "answer 1"


def test_removing_the_current_line_continues_after_it(play):
    """The game can't stay at a line that's gone."""

    player = play({"Third?": ('    $ third = ask("Third?")\n', "")})

    assert player.asked == ["First?", "Second?", "Third?", "Fourth?"]
    assert "third" not in player.live.store


def test_several_edits_in_a_row(play):
    """Each edit starts from where the last one led."""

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
"""


def test_an_edit_before_a_warp_runs_the_warp_again(play, mocker):
    """Statements run by a warp share one entry."""

    ran = []

    def warp():
        if not ran:
            renpy.warp.warp_to(next(i for i in renpy.game.script.namemap.values() if i.linenumber == 7))

        renpy.warp.warp()

    mocker.patch.object(renpy.warp, "reconstruct", lambda nodes: ran.append([type(i).__name__ for i in nodes]))
    mocker.patch.dict(renpy.python.store_dicts["store"], warp=warp)
    searches = mocker.spy(renpy.warp, "find_path")
    player = play({"Second?": ("    scene one\n", "    scene one\n    scene two\n")}, WARP_SCRIPT)

    assert [i.count("Scene") for i in ran] == [1, 2]
    assert searches.call_count == 1
    assert player.asked == ["First?", "Second?", "Second?"]


def test_an_entry_without_a_trace_is_followed(play, mocker):
    """A save from another session has no traces."""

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
    """The statements a warp runs don't count towards the limit."""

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
