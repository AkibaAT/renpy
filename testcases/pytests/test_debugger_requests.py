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


# ruff: noqa: F811

"""Tests for the requests behind an editor's views."""

import types

import pytest

import renpy
from renpy.debugger import live_edit, persistent_data, player, recorder, recordings, requests, rollback_history, saves

from .debugger_harness import SCRIPT, game, line  # noqa: F401


def at(text, number=1, label="start"):
    """Return the location of a statement."""
    return {"label": label, "file": "game/script.rpy", "line": number, "statement": text, "dialogue": text}


@pytest.fixture
def folder(mocker, tmp_path):
    mocker.patch.object(renpy.config, "basedir", str(tmp_path))
    return tmp_path


def test_requests_answer_with_a_body(game):
    assert requests.handle(game.debugger, "getRecordingStatus", {}) == {"isRecording": False}
    assert requests.handle(game.debugger, "getImageDefinition", {"tag": "nobody"}) == {"found": False}


@pytest.mark.parametrize(
    "name, arguments, message",
    [
        ("getSaveDetails", {}, "Missing argument: slotName"),
        ("stopRecording", {}, "Nothing is being recorded"),
        ("playRecording", {"name": "../secret"}, "can only have letters"),
        ("exportRecording", {"name": "missing"}, "Recording not found: missing"),
        ("getLayeredImageDetails", {"imageName": "nobody"}, "Layered image not found: nobody"),
        ("gotoCheckpoint", {"index": 99}, "Checkpoint 99 not found"),
    ],
)
def test_requests_explain_what_is_wrong(game, folder, name, arguments, message):
    with pytest.raises(ValueError, match=message):
        requests.handle(game.debugger, name, arguments)


def test_values_from_saves_are_compared_by_their_contents():
    class Item:
        def __init__(self, name):
            self.name = name
            self.owner = self

    assert saves.is_equal({"a": [Item("rope")]}, {"a": [Item("rope")]})
    assert not saves.is_equal({"a": [Item("rope")]}, {"a": [Item("lamp")]})
    assert not saves.is_equal([1], [1, 2])
    assert not saves.is_equal(1, True)


@pytest.mark.parametrize(
    "text, kind, value",
    [("7", "eval", 7), ("7", "string", "7"), ("7", "int", 7), ("0.5", "float", 0.5), ("true", "bool", True)],
)
def test_persistent_values_are_parsed(mocker, text, kind, value):
    persistent = types.SimpleNamespace()
    mocker.patch.object(renpy.game, "persistent", persistent)
    mocker.patch.object(persistent_data, "save")

    persistent_data.set_value("level", text, kind)

    assert persistent.level == value
    assert type(persistent.level) is type(value)


def test_persistent_names_are_checked():
    with pytest.raises(ValueError, match="can't be a persistent field"):
        persistent_data.set_value("_preferences", "1")


def test_rollback_history_shows_changes(game):
    renpy.game.context().rollback = True
    renpy.python.store_dicts["store"]["_begin_rollback"] = True
    game.set_breakpoints(line("$ after = count"))
    history = []
    game.actions.append(lambda: history.extend(rollback_history.find_changes("count", "store")))
    game.run("start")

    assert history[-1]["newValue"] == "1"


# Live editing


@pytest.fixture
def manager(game):
    manager = live_edit.LiveEditManager(game.debugger)
    manager.texts[game.path] = SCRIPT
    return manager


def get_changes(manager, game, text):
    nodes, errors = live_edit.parse(game.path, text)
    assert errors == []
    return manager.get_changed_dialogue(game.path, text, nodes)


def test_edited_dialogue_changes_in_place(manager, game):
    changes = get_changes(manager, game, SCRIPT.replace("Hello.", "Good [time]."))

    assert [(node.linenumber, what) for node, what in changes] == [(line("Hello."), "Good [time].")]


@pytest.mark.parametrize(
    "old, new",
    [
        ('"Hello."', '"Hello."\n    "Again."'),
        ('"Hello."', 'extend "Hello."'),
        ('"Hello."', '"Hello." with dissolve'),
        ("$ count = 0", "$ count = 1"),
    ],
)
def test_other_edits_need_a_reload(manager, game, old, new):
    assert get_changes(manager, game, SCRIPT.replace(old, new)) is None


@pytest.mark.parametrize("old, new", [('"Hello."', '"Hello." oops'), ("$ count = 0", "$ count = ")])
def test_errors_leave_the_game_running(game, old, new):
    _, [error] = live_edit.parse(game.path, SCRIPT.replace(old, new, 1))

    assert int(live_edit.ERROR.match(error)["line"]) == line(old)
    assert renpy.parser.parse_errors == []


# Recordings


def make_recording(*events, **options):
    return {
        "name": "one",
        "description": "",
        "start": "save",
        "start_location": at("One."),
        "events": list(events),
        "end": at("End.", 9),
        **options,
    }


def test_recordings_survive_edits():
    event = {"type": "advance", "location": at("One.", 3)}

    assert recordings.is_at(event, at("One.", 8))
    assert recordings.is_at(event, at("Eins.", 3))
    assert not recordings.is_at(event, at("Two.", 4))
    assert not recordings.is_at(event, at("One.", 3, label="other"))


def test_player_passes_over_removed_dialogue(game):
    events = [{"type": "advance", "location": at(i, n)} for n, i in enumerate(["One.", "Two.", "Three."])]
    found = player.Player(game.debugger, make_recording(*events), "verify").find_event

    assert found(at("One.", 0)) == 0
    assert found(at("Three.", 20)) == 2
    assert found(at("New.", 30)) is None


def test_recordings_become_test_cases(game, tmp_path):
    say = {"location": at("One.")}
    menu = {"location": at("menu")}

    text = recordings.to_testcase(
        make_recording(
            {"type": "advance", **say},
            {"type": "click", "text": "Buy", "screen": "shop", "x": 1, "y": 2, **say},
            {"type": "assertion", "store": "store", "variable": "coins", "comparison": "ge", "expected": 5, **say},
            {
                "type": "assertion",
                "store": "store.a",
                "variable": "b",
                "comparison": "contains",
                "expected": "x",
                **say,
            },
            {"type": "screenshot", "name": "shot", "threshold": 1.0, **say},
            {"type": "choice", "text": "Go", "index": 0, **menu},
            {"type": "input", "text": 'Kim "K"', "screen": "input", "location": {**at("input"), "dialogue": None}},
            {"type": "key", "key": "K_RETURN", "location": {**at("input"), "dialogue": None}},
        )
    )

    assert text.splitlines() == [
        "testcase one:",
        '    run Jump("start")',
        '    advance until eval (renpy.last_say().what == "One.")',
        '    click "Buy"',
        "    assert eval (coins >= 5)",
        "    assert eval ('x' in a.b)",
        '    screenshot "one/shot.png" max_pixel_difference 0.01',
        "    move pos (0, 0)",
        '    advance until "Go"',
        '    click "Go"',
        '    advance until screen "input"',
        '    type "Kim \\"K\\""',
        '    keysym "K_RETURN"',
        '    advance until eval (renpy.last_say().what == "End.")',
    ]

    assert live_edit.parse(str(tmp_path / "test.rpy"), text)[1] == []


def test_recordings_are_stored(folder):
    recording = make_recording(created="2026-01-02", duration_ms=5)
    (folder / "recordings" / "one").mkdir(parents=True)
    recordings.write(recording)

    assert recordings.read("one") == recording
    assert [i["name"] for i in recordings.list_all()] == ["one"]

    recordings.delete("one")

    assert recordings.list_all() == []


def test_assertions_compare_values(game):
    renpy.python.store_dicts["store"]["items"] = renpy.revertable.RevertableList([1, (2, 3)])

    def check(comparison, expected):
        return recordings.check_assertion(recorder.create_assertion("store", "items", comparison, expected))

    assert check("eq", [1, [2, 3]]) is None
    assert check("contains", 1) is None
    assert check("ne", [1, [2, 3]]) == "items is [1, [2, 3]], expected ne [1, [2, 3]]"

    with pytest.raises(ValueError, match="Unknown comparison"):
        check("like", 1)
