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


"""Tests that edited definitions run, with what depends on them."""

import pytest

import renpy
from renpy.livereload import definitions
from renpy.livereload.edit import EditError, NeedsReload

SCRIPT = """\
define base = 10
define doubled = base * 2
define unrelated = object()

style first:
    size base

style second is first:
    bold True

init python:
    '''
    A string

    with a blank line.
    '''

    def helper(n):
        return n + 1

    class Thing(object):
        def value(self):
            return helper(1)

    made = helper(5)

image dot = Solid("#f00")

screen show_it():
    null

default hp = 3

label start:
    "Hello."
    return
"""


def test_a_changed_variable_updates_what_uses_it(load_script):
    """Unedited defines run only when they use the edited one."""

    live = load_script(SCRIPT)
    unrelated = live.store["unrelated"]

    live.edit("base = 10", "base = 20")

    assert live.store["doubled"] == 40
    assert renpy.style.get_style("first").size == 20
    assert live.store["unrelated"] is unrelated


def test_functions_and_classes_change_in_place(load_script):
    """A running game holds references to functions and instances."""

    live = load_script(SCRIPT)
    helper = live.store["helper"]
    thing = live.store["Thing"]()

    live.edit("return n + 1", "return n + 100")

    assert live.store["helper"] is helper
    assert thing.value() == 101
    assert live.store["made"] == 105

    live.edit("return helper(1)", "return -1")

    assert thing.value() == -1


def test_an_error_is_reported_until_it_is_fixed(load_script):
    """Fixing the error elsewhere runs the failed definition again."""

    live = load_script(SCRIPT)

    with pytest.raises(EditError) as e:
        live.edit("doubled = base * 2", "doubled = base * factor")

    assert "'factor' is not defined" in e.value.messages[0]

    live.edit("define base = 10\n", "define factor = 3\ndefine base = 10\n")

    assert live.store["doubled"] == 30


@pytest.mark.parametrize(
    "old, new, name",
    [
        ("define unrelated = object()\n", "", "unrelated"),
        ("define unrelated = ", "define renamed = ", "unrelated"),
        ("    made = helper(5)\n", "", "made"),
        ("default hp = 3\n", "", "hp"),
    ],
)
def test_removed_variables_are_gone(load_script, old, new, name):
    """Using a removed variable is an error, like after starting."""

    live = load_script(SCRIPT)
    live.edit(old, new)

    assert name not in live.store
    assert name not in renpy.python.clean_store_backup.store["store"]


def test_removing_a_variable_reports_what_uses_it(load_script):
    """Definitions that use a removed variable run, and fail."""

    live = load_script(SCRIPT)

    with pytest.raises(EditError) as e:
        live.edit("define base = 10\n", "")

    assert "'base' is not defined" in e.value.messages[0]


def test_a_define_can_become_a_default(load_script):
    """Defaults are set last, so a define can't use them."""

    live = load_script(SCRIPT)
    renpy.exports.execute_default_statement(True)

    live.edit("define unrelated = object()", "default unrelated = 6")
    assert live.store["unrelated"] == 6

    with pytest.raises(EditError) as e:
        live.edit("define base = 10", "default base = 10")

    assert "'base' is not defined" in e.value.messages[0]


def test_removed_images_and_screens_are_gone(load_script, mocker):
    """An image and a screen can be renamed."""

    mocker.patch.dict(renpy.python.store_dicts["store"], _scan_images_directory=lambda: None)
    live = load_script(SCRIPT)

    live.edit("image dot = ", "image spot = ")
    live.edit("screen show_it():", "screen hide_it():")

    assert not renpy.display.image.image_exists(("dot",), exact=True)
    assert renpy.display.image.image_exists(("spot",), exact=True)
    assert not renpy.display.screen.has_screen("show_it")
    assert renpy.display.screen.has_screen("hide_it")


def test_screens_that_use_each_other_are_reported(load_script, mocker):
    """A game with these screens doesn't start."""

    mocker.patch.object(renpy.config, "developer", True)
    live = load_script(SCRIPT + "\nscreen outer():\n    use show_it\n")

    with pytest.raises(EditError) as e:
        live.edit("screen show_it():\n    null\n", "screen show_it():\n    use outer\n")

    assert "use each other in a loop" in e.value.messages[0]


def test_a_variable_defined_twice_needs_a_reload(load_script):
    """The other definition only runs when the game starts."""

    live = load_script(SCRIPT + "\ndefine unrelated = 5\n")

    with pytest.raises(NeedsReload):
        live.edit("define unrelated = object()\n", "")


def test_style_edits_start_from_nothing(load_script):
    """Removing a property brings back the inherited value."""

    live = load_script(SCRIPT)

    live.edit("    bold True\n", "    bold True\n    size 5\n")
    assert renpy.style.get_style("second").size == 5

    live.edit("    bold True\n    size 5\n", "    bold True\n")
    renpy.style.build_styles()
    assert renpy.style.get_style("second").size == 10


def test_a_style_changed_by_python_needs_a_reload(load_script):
    """Python's changes to a style can't be repeated in order."""

    live = load_script(SCRIPT + "\ninit 1 python:\n    style.first.size = 99\n")

    live.edit("    bold True\n", "    bold False\n")

    with pytest.raises(NeedsReload):
        live.edit("    size base\n", "    size base + 1\n")


@pytest.mark.parametrize(
    "old, new",
    [
        ("label start:", "define config.window_title = 'x'\n\nlabel start:"),
        ("    made = helper(5)\n", "    made = helper(5)\n    print()\n"),
        ("define base = 10\n", "define base = 10\ndefine base += 1\n"),
    ],
    ids=["config", "side effect", "in place"],
)
def test_edits_that_set_up_the_game_need_a_reload(load_script, old, new):
    """These can't be repeated or undone in a running game."""

    live = load_script(SCRIPT)

    with pytest.raises(NeedsReload):
        live.edit(old, new)


def test_defaults_do_not_change_variables_the_game_changed(load_script):
    """Only variables still holding the previous default are set."""

    live = load_script(SCRIPT)
    renpy.exports.execute_default_statement(True)

    live.edit("default hp = 3", "default hp = 4")
    assert live.store["hp"] == 4

    live.store["hp"] = 77
    live.edit("default hp = 4", "default hp = 5")
    assert live.store["hp"] == 77


def test_new_defaults_are_set_in_a_running_game(load_script):
    """The next line can use the variable without a rollback."""

    live = load_script(SCRIPT)
    renpy.exports.execute_default_statement(True)

    live.edit("default hp = 3\n", "default hp = 3\ndefault mp = 9\n")

    assert live.store["mp"] == 9


@pytest.mark.parametrize(
    "line, name, used",
    [
        ("define a = gui.size", "gui.size", True),
        ("define a = store.size", "size", True),
        ("define a = gui.size.x", "gui.size", True),
        ("define a = resize", "size", False),
        ("define a = other.size", "size", False),
        ("    # size", "size", False),
        ('text "[size]"', "size", True),
        ('properties gui.button_properties("x")', "gui.x_button_width", True),
        ('properties gui.button_properties("x")', "width", False),
    ],
)
def test_words_find_the_variables_a_line_uses(line, name, used):
    """Words in a line, including gui functions, show its variables."""

    found = definitions.words([line])

    assert (not found.isdisjoint(definitions.wanted_words([name]))) is used
