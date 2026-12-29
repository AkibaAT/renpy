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

"""Tests that edited definitions run, with what depends on them."""

import pytest

import renpy
from renpy.livereload import definitions
from renpy.livereload.edit import EditError, NeedsReload

SCRIPT = """\
define base = 10
define unrelated = object()

init python:
    def read_base():
        return base + 1

image dot = Solid("#f00")

transform shift:
    xpos 10

transform shifted:
    shift
    ypos 20

screen show_it():
    null

default hp = 3

label start:
    "Hello."
    return
"""


def test_changed_transform_updates_users(load_script):
    live = load_script(SCRIPT)
    unrelated = live.store["unrelated"]

    live.edit("xpos 10", "xpos 42")

    updated = live.store["shift"]
    updated.update_state()
    assert updated.xpos == 42

    dependent = live.store["shifted"]
    assert dependent.atl.compiled_block is not None
    assert live.store["unrelated"] is unrelated


def test_error_persists_until_fixed(load_script):
    live = load_script("image dot = Solid('#f00')\nlabel start:\n    return\n")

    with pytest.raises(EditError) as e:
        live.edit("Solid('#f00')", "Solid(missing_color)")

    assert "'missing_color' is not defined" in e.value.messages[0]

    live.edit("Solid(missing_color)", "Solid('#0f0')")

    assert renpy.display.image.images[("dot",)].color == renpy.color.Color("#0f0")


def test_failed_edit_does_not_desync_clean_store_backup(load_script):
    """
    A failed definition batch still syncs earlier completed definition edits
    into clean_store_backup so New Game / clean_stores() stays consistent.
    """

    live = load_script(
        "transform a:\n    xpos 1\n"
        "image b = Solid('#f00')\n"
        "label start:\n    return\n"
    )

    with pytest.raises(EditError):
        live.edit(
            "transform a:\n    xpos 1\nimage b = Solid('#f00')\n",
            "transform a:\n    xpos 2\nimage b = Solid(missing_var)\n",
        )

    updated = live.store["a"]
    updated.update_state()
    assert updated.xpos == 2
    assert renpy.python.clean_store_backup.store["store"]["a"] is updated

    live.edit("Solid(missing_var)", "Solid('#0f0')")
    reloaded = live.store["a"]
    reloaded.update_state()
    assert reloaded.xpos == 2
    assert renpy.python.clean_store_backup.store["store"]["a"] is reloaded
    assert renpy.display.image.images[("b",)].color == renpy.color.Color("#0f0")


def test_transform_edit_invalidates_atl_compiled_block(load_script):
    """
    Editing a transform referenced by another constant ATL transform forgets
    the cached compiled_block so the dependent transform recompiles.
    """

    live = load_script(
        "transform inner:\n    xpos 10\n"
        "transform outer:\n    inner\n"
        "label start:\n    return\n"
    )
    transforms = [n for n in live.statements if isinstance(n, renpy.ast.Transform)]
    for t in transforms:
        t.analyze()
    outer = live.store["outer"]
    outer.compile()
    old_block = outer.atl.compiled_block
    assert old_block is not None

    live.edit("xpos 10", "xpos 42")

    assert live.store["outer"].atl.compiled_block is not old_block


@pytest.mark.parametrize(
    "old, new",
    [
        ("define base = 10", "define base = 20"),
        ("define unrelated = object()\n", ""),
        ("define unrelated = ", "define renamed = "),
        ("default hp = 3\n", ""),
        ("image dot = ", "image spot = "),
        ("transform shift:", "transform nudge:"),
        ("screen show_it():", "screen hide_it():"),
        ("define unrelated = object()", "default unrelated = 6"),
        ("        return base + 1", "        return base + 2"),
    ],
    ids=[
        "edit define",
        "delete define",
        "rename define",
        "delete default",
        "rename image",
        "rename transform",
        "rename screen",
        "change kind",
        "edit init python",
    ],
)
def test_removed_renamed_define_or_init_python_edits_need_reload(load_script, old, new):
    live = load_script(SCRIPT)

    with pytest.raises(NeedsReload):
        live.edit(old, new)


def test_define_edits_and_dependents_need_reload(load_script):
    """Editing, adding, or invalidating a define statement falls back to a full reload."""

    live = load_script(SCRIPT)
    with pytest.raises(NeedsReload):
        live.edit("define base = 10\n", "define base = 10\ndefine extra = 9\n")

    live2 = load_script("transform move:\n    xpos 10\ndefine ref = move\nlabel start:\n    return\n")
    with pytest.raises(NeedsReload):
        live2.edit("xpos 10", "xpos 20")


def test_style_edits_and_style_dependents_need_reload(load_script):
    live = load_script("define base = 10\nstyle first:\n    size base\nlabel start:\n    return\n")

    with pytest.raises(NeedsReload):
        live.edit("    size base\n", "    size 20\n")

    live2 = load_script(
        "transform move:\n    xpos 10\nstyle first:\n    background At(Solid('#f00'), move)\nlabel start:\n    return\n"
    )
    with pytest.raises(NeedsReload):
        live2.edit("xpos 10", "xpos 20")


def test_init_python_dependent_needs_reload(load_script):
    live = load_script("transform move:\n    xpos 10\ninit python:\n    saved = move\nlabel start:\n    return\n")

    with pytest.raises(NeedsReload):
        live.edit("xpos 10", "xpos 20")


def test_screens_that_use_each_other_are_reported(load_script, mocker):
    mocker.patch.object(renpy.config, "developer", True)
    live = load_script(SCRIPT + "\nscreen outer():\n    use show_it\n")

    with pytest.raises(EditError) as e:
        live.edit("screen show_it():\n    null\n", "screen show_it():\n    use outer\n")

    assert "use each other in a loop" in e.value.messages[0]


@pytest.mark.parametrize(
    "old, new",
    [
        ("label start:", "define config.window_title = 'x'\n\nlabel start:"),
        ("label start:", "transform config.move:\n    xpos 1\n\nlabel start:"),
    ],
    ids=["config define", "config transform"],
)
def test_edits_that_set_up_the_game_need_a_reload(load_script, old, new):
    live = load_script(SCRIPT)

    with pytest.raises(NeedsReload):
        live.edit(old, new)


def test_default_edits_and_dependents_need_reload(load_script):
    """Editing, adding, or invalidating a default statement falls back to a full reload."""

    live = load_script(SCRIPT)
    with pytest.raises(NeedsReload):
        live.edit("default hp = 3", "default hp = 4")

    live2 = load_script(SCRIPT)
    with pytest.raises(NeedsReload):
        live2.edit("default hp = 3\n", "default hp = 3\ndefault mp = 9\n")

    live3 = load_script("transform move:\n    xpos 10\ndefault current = move\nlabel start:\n    return\n")
    with pytest.raises(NeedsReload):
        live3.edit("xpos 10", "xpos 20")


@pytest.mark.parametrize(
    "line, name, used",
    [
        ("show a at gui.size", "gui.size", True),
        ("show a at store.size", "size", True),
        ("show a at gui.size.x", "gui.size", True),
        ("show a at resize", "size", False),
        ("show a at other.size", "size", False),
        ("    # size", "size", False),
        ('text "[size]"', "size", True),
    ],
)
def test_words_find_the_variables_a_line_uses(line, name, used):
    found = definitions.words([line])

    assert (not found.isdisjoint(definitions.wanted_words([name]))) is used


def test_translate_block_body_words_are_indexed(load_script):
    load_script(
        "transform accent:\n    xpos 10\n"
        "translate french style my_style:\n"
        "    background At(Solid('#f00'), accent)\n"
        "label start:\n"
        "    return\n"
    )
    entries = definitions.indexed_statements("game/script.rpy")
    block_words = next(w for n, w in entries if isinstance(n, renpy.ast.TranslateBlock))
    assert "accent" in block_words


def test_statement_lines_reads_full_python_source_at_column_zero(mocker):
    """statement_lines() handles column-0 Python blocks such as those from _ren.py files."""

    from types import SimpleNamespace

    mocker.patch.object(renpy.game, "script", SimpleNamespace(record_pycode=False))
    node = renpy.ast.Python(("game/script_ren.py", 3), "x = base + 1\ny = other + 2\n")
    assert definitions.statement_lines(node, ['"""renpy', "init python:", "x = base + 1", "y = other + 2"]) == [
        "x = base + 1",
        "y = other + 2",
    ]


def test_refresh_texts_invalidates_shown_text_language(load_script, mocker):
    """Editing a string translation invalidates shown Text displayables so they re-translate."""

    load_script(SCRIPT)
    txt = renpy.text.text.Text("Hello")
    txt.language = None
    renpy.game.contexts[0].scene_lists.add("master", txt, key="t")
    free_mem = mocker.spy(renpy.display.render, "free_memory")

    definitions.refresh_texts()

    assert txt.language is not None
    assert free_mem.called


def test_repoint_screens_updates_entry_zorder(load_script):
    live = load_script(
        "screen hud:\n    zorder 5\n    text 'hi'\nscreen other:\n    zorder 10\n    text 'yo'\nlabel start:\n    return\n"
    )
    renpy.display.screen.show_screen("hud")
    renpy.display.screen.show_screen("other")

    live.edit("zorder 5", "zorder 20")

    layers = renpy.game.contexts[0].scene_lists.layers["screens"]
    names = [
        e.displayable.screen_name[0]
        for e in layers
        if isinstance(e.displayable, renpy.display.screen.ScreenDisplayable)
    ]
    assert names == ["other", "hud"]
    hud_entry = next(e for e in layers if getattr(e.displayable, "screen_name", None) == ("hud",))
    assert hud_entry.zorder == 20
    assert hud_entry.displayable.zorder == 20


def test_repoint_screens_allows_varargs_and_kwargs(load_script):
    """Repointing a shown screen with *args and **kwargs succeeds without triggering a full reload."""

    live = load_script(
        "screen flexible(title='old', *args, **kwargs):\n"
        "    text title\n"
        "label start:\n"
        "    return\n"
    )
    renpy.display.screen.show_screen("flexible")

    live.edit("text title", "text title + '!'")
    assert renpy.display.screen.get_screen("flexible") is not None


def test_named_store_transform_does_not_collide_with_global_style_property(load_script):
    """Editing `transform mymod.size:` does not match `style my_text: size 20`."""

    live = load_script(
        "init python in mymod:\n    pass\n"
        "transform mymod.size:\n    xpos 10\n"
        "style my_text:\n    size 20\n"
        "label start:\n    return\n"
    )
    live.edit("xpos 10", "xpos 30")
    updated = renpy.python.store_dicts["store.mymod"]["size"]
    updated.update_state()
    assert updated.xpos == 30


def test_index_next_stops_scanning_once_all_files_indexed(load_script, mocker):
    """Once all scripts are indexed, index_next() returns without re-checking every script each frame."""

    load_script(SCRIPT)
    definitions.all_indexed = False
    definitions.unindexed.clear()

    while not definitions.all_indexed:
        definitions.index_next()

    spy = mocker.spy(definitions, "is_indexed")
    definitions.index_next()
    definitions.index_next()
    spy.assert_not_called()


def test_edited_atl_transform_reanalyzes_as_constant(load_script, mocker):
    """Live-reloaded ATL transforms re-run analyze() so they remain optimizable as constant."""

    mocker.patch.object(renpy, "autoreload", True)
    mocker.patch.object(renpy.config, "live_reload", True)
    live = load_script(SCRIPT)

    live.edit("    xpos 10\n", "    xpos 123\n")

    shift = live.store["shift"]
    assert shift.atl.is_constant()


def test_edit_inside_init_if_is_not_silently_ignored(load_script):
    """Editing a statement inside an `init: if ...:` block escalates to NeedsReload instead of doing nothing."""

    live = load_script("init:\n    if True:\n        $ flag = 1\nlabel start:\n    return\n")

    with pytest.raises(NeedsReload):
        live.edit("$ flag = 1", "$ flag = 2")


def test_repoint_screens_reloads_when_parameter_removed(load_script):
    """Removing a parameter from a currently shown screen triggers a full reload instead of crashing next frame."""

    live = load_script(
        "screen panel(title='hi', subtitle='there'):\n"
        "    text title\n"
        "label start:\n"
        "    return\n"
    )
    renpy.display.screen.show_screen("panel", "A", "B")

    with pytest.raises(NeedsReload, match="removed parameter"):
        live.edit("screen panel(title='hi', subtitle='there'):", "screen panel(title='hi'):")
