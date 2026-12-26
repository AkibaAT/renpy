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
from renpy.debugger import persistent_data, requests, rollback_history, saves

from .debugger_harness import game, line  # noqa: F401


def test_requests_answer_with_a_body(game):
    assert requests.handle(game.debugger, "getShownLayeredImages", {}) == {"images": [], "count": 0}


@pytest.mark.parametrize(
    "name, arguments, message",
    [
        ("getSaveDetails", {}, "Missing argument: slotName"),
        ("getLayeredImageDetails", {"imageName": "nobody"}, "Layered image not found: nobody"),
        ("gotoCheckpoint", {"index": 99}, "Checkpoint 99 not found"),
    ],
)
def test_requests_explain_what_is_wrong(game, name, arguments, message):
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
