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


"""Tests that unchanged scripts are kept for a full reload."""

import pytest

import renpy
from renpy import livereload
from renpy.livereload import scripts

SCRIPT = """\
define a = 1

transform mover(x=0):
    pause 1.0
    xpos x

image dot:
    Solid("#f00")
    xpos 100

screen inner(n):
    text "[n]" size 20

screen hud():
    default items = [1, 2]
    vbox:
        for i in items:
            use inner(i)
        if a:
            text "a" at mover

label start:
    "One."
    menu:
        "Two.":
            "Three."
    return
"""


@pytest.fixture
def running(load_script, mocker):
    """A script that was loaded with live reload on."""

    mocker.patch.object(livereload, "failed_files", set())
    mocker.patch.object(livereload, "deferred", [])
    mocker.patch.object(renpy.config, "always_shown_screens", [])
    mocker.patch.object(renpy.sl2.slast, "scache", renpy.sl2.slast.ScreenCache())
    mocker.patch.dict(renpy.session)

    def running(source=SCRIPT):
        live = load_script(source)
        mocker.patch.object(renpy, "autoreload", True)
        return live

    return running


def reload(live, fn="script"):
    """Loads a script the way a full reload does."""

    livereload.before_reload()

    script = renpy.script.Script()
    renpy.game.script = script
    initcode = []
    script.load_appropriate_file(".rpyc", ["_ren.py", ".rpy"], str(live.path.parent), fn, initcode)
    script.initcode = initcode

    live.script = script
    return script


def test_unchanged_statements_are_loaded_again(running):
    """The new script has the statements, in the same places."""

    live = running()
    old = live.script
    root = old.file_stmts["game/script.rpy"]
    names = [i.name for i in old.namemap]
    initcode = [(priority, node.name) for priority, node in old.initcode]

    new = reload(live)

    assert new.file_stmts["game/script.rpy"] is root
    assert [i.name for i in new.namemap] == names
    assert sorted((p, n.name) for p, n in new.initcode) == sorted(initcode)
    assert new.lookup("start") is live.find(renpy.ast.Label)
    assert new.digest.digest() == old.digest.digest()


def test_changed_files_are_read_again(running):
    """Only the statements that a file still has are used."""

    live = running()
    root = live.script.file_stmts["game/script.rpy"]
    live.write('"One."', '"Uno."')

    new = reload(live)

    assert new.file_stmts["game/script.rpy"] is not root
    assert live.find(renpy.ast.Say, "Uno.")


def test_the_analysis_of_transforms_is_forgotten(running):
    """Constants can be different after a reload."""

    live = running()
    mover = live.find(renpy.ast.Transform)
    mover.analyze()
    assert not mover.atl.is_constant()

    reload(live)

    assert mover.atl.constant is None


def screen_ast(name):
    return renpy.display.screen.get_screen_variant(name).ast


def fields(screen):
    return [(i, dict(i.__dict__)) for i in livereload.screens.parts(screen)]


def rename_constants(mocker, *names):
    """Gives analysis new sets, as a reload does."""

    for i in ("constants", "not_constants", "always_constants", "local_constants", "pure_functions"):
        mocker.patch.object(renpy.pyanalysis, i, set(getattr(renpy.pyanalysis, i)))

    renpy.pyanalysis.constants.update(names)


def test_screens_are_analyzed_once(running, mocker):
    """A reload keeps what analysis found, and takes the constants again."""

    source = SCRIPT.replace("size 20", "size a * 20")
    live = running(source)
    hud, inner = screen_ast("hud"), screen_ast("inner")
    hud.prepare_screen()

    analysis = inner.const_ast.analysis
    code = inner.children[0].positional_exprs
    assert inner.children[0].keyword_values == {"size": 20}

    reload(live)
    assert not hud.prepared

    rename_constants(mocker)
    live.store["a"] = 2
    hud.prepare_screen()

    assert inner.const_ast.analysis is analysis
    assert analysis.global_constant.base is renpy.pyanalysis.constants
    assert inner.children[0].positional_exprs is code
    assert inner.children[0].keyword_values == {"size": 40}


def test_screens_are_analyzed_again_when_constants_change(running, mocker):
    """Screens then start from how they were loaded."""

    live = running()
    hud = screen_ast("hud")
    before = fields(hud)
    hud.prepare_screen()

    reload(live)
    rename_constants(mocker, "items")
    livereload.screens.after_reload()

    assert not hud.prepared
    assert fields(hud) == before


def test_screens_are_analyzed_again_when_they_use_a_changed_screen(running, mocker):
    """Constants are taken from used screens."""

    live = running(SCRIPT + "\nscreen other():\n    text 'x'\n")
    hud, inner, other = [screen_ast(i) for i in ("hud", "inner", "other")]
    hud.prepare_screen()
    other.prepare_screen()

    reload(live)
    renpy.display.screen.get_screen_variant("inner").ast = inner.copy(renpy.pyanalysis.NOT_CONST)
    livereload.screens.after_reload()

    assert hud.const_ast is None
    assert inner.const_ast is None
    assert other.const_ast is other


def test_an_analysis_that_failed_is_not_kept(running, mocker):
    """The error is shown again after a reload."""

    live = running()
    inner = screen_ast("inner")
    mocker.patch.object(renpy.sl2.slast.SLDisplayable, "analyze", side_effect=ValueError)

    for _ in range(2):
        with pytest.raises(ValueError):
            inner.prepare_screen()

        reload(live)


def test_values_are_restored_without_copying_statements():
    """Running a statement can change what was parsed."""

    label = renpy.ast.Label(("game/script.rpy", 1), "start", [], None)
    value = {"names": ["a"], "block": [label]}

    data, shared = scripts.dump_values([value])
    value["names"].append("b")

    (restored,) = scripts.load_values(data, shared)
    assert restored["names"] == ["a"]
    assert restored["block"][0] is label


@pytest.mark.parametrize(
    "source",
    ["init python:\n    renpy.ast.Say\n", "init python:\n    renpy.game.script.namemap\n"],
)
def test_scripts_that_can_change_statements_are_all_read(running, source):
    """There's no telling which statements were changed."""

    live = running(source + SCRIPT)
    root = live.script.file_stmts["game/script.rpy"]

    assert reload(live).file_stmts["game/script.rpy"] is not root


def test_nothing_is_kept_while_live_reload_is_off(running, mocker):
    """A reload then starts over."""

    live = running()
    root = live.script.file_stmts["game/script.rpy"]
    mocker.patch.object(renpy.config, "live_reload", False)

    assert reload(live).file_stmts["game/script.rpy"] is not root
    assert scripts.PREVIOUS not in renpy.session


def test_edits_apply_to_kept_scripts(running):
    """An edit is compared with the text that was loaded."""

    live = running()
    reload(live)
    live.write('"One."', '"Uno."')

    assert livereload.update([live.fn])
    assert live.find(renpy.ast.Say, "Uno.")


def test_edited_scripts_are_kept(running):
    """The statements stay in memory, with their names and new lines."""

    live = running()
    live.write('    "One."\n', '    "Zero."\n    "One."\n')
    assert livereload.update([live.fn])

    statements = live.statements
    before = [(i, i.name, i.linenumber) for i in statements]
    new = reload(live)

    assert [(i, i.name, i.linenumber) for i in live.statements] == before
    assert live.statements[0] is statements[0]
    assert live.find(renpy.ast.Say, "Zero.").name in new.namemap
    assert new.digest.digest() != b""


def test_edited_scripts_match_what_reading_them_gives(running, load_script):
    """Only the names of statements are different."""

    live = running()
    live.write('    "One."\n', '\n\n    "Zero."\n    "One."\n')
    assert livereload.update([live.fn])
    script = reload(live)
    kept = [(type(i), i.linenumber) for i in live.statements]

    again = load_script(live.path.read_text())
    assert [(type(i), i.linenumber) for i in again.statements] == kept
    assert again.script.digest.digest() == script.digest.digest()


def test_parsed_values_move_with_an_edited_script(running, mocker):
    """What a creator-defined statement parsed has lines, too."""

    mocker.patch.dict(renpy.statements.registry)
    mocker.patch.dict(renpy.statements.parsers.words)
    renpy.statements.register("note", parse=lambda l: {"text": l.simple_expression(), "seen": []})

    live = running('label start:\n    "One."\n    note "a"\n    return\n')
    note = live.find(renpy.ast.UserStatement)
    note.parsed[1]["seen"].append("a")
    line = note.linenumber

    live.write('    "One."\n', '    "Zero."\n    "One."\n')
    assert livereload.update([live.fn])
    reload(live)

    note = live.find(renpy.ast.UserStatement)
    assert note.linenumber == line + 1
    assert note.parsed[1]["text"].linenumber == line + 1
    assert note.parsed[1]["seen"] == []


def test_a_file_that_changes_after_an_edit_gets_the_running_names(running):
    """The .rpyc is older than the statements that ran."""

    live = running()
    live.write('    "One."\n', '    "Zero."\n    "One."\n')
    assert livereload.update([live.fn])
    names = {i.what: i.name for i in live.statements if isinstance(i, renpy.ast.Say)}

    live.write('"Three."', '"Drei."')
    reload(live)

    after = {i.what: i.name for i in live.statements if isinstance(i, renpy.ast.Say)}
    assert after["Zero."] == names["Zero."]
    assert after["One."] == names["One."]
    assert not renpy.session[scripts.EDITED]


def test_a_file_that_is_reverted_gets_the_running_names(running):
    """Its text matches the .rpyc again, but the names are newer."""

    live = running()
    first = live.find(renpy.ast.Say, "One.").name

    for old, new in (('    "One."\n    menu', "    menu"), ("    menu", '    "One."\n    menu')):
        live.write(old, new)
        assert livereload.update([live.fn])

    name = live.find(renpy.ast.Say, "One.").name
    assert name != first

    defer_an_error()
    reload(live)

    assert live.find(renpy.ast.Say, "One.").name == name


def defer_an_error():
    (kept,) = renpy.session[scripts.KEPT].values()
    kept.deferred_parse_errors = {"duplicate_id": ["game/script.rpy:1"]}


def test_edited_scripts_with_deferred_errors_are_read_again(running):
    """The lines of these errors don't follow edits."""

    live = running()
    defer_an_error()
    live.write('"One."', '"Uno."')
    assert livereload.update([live.fn])
    root = live.script.file_stmts["game/script.rpy"]

    assert reload(live).file_stmts["game/script.rpy"] is not root


def test_a_label_added_to_another_file_is_reported(running):
    """Kept and changed files share one set of names."""

    live = running()
    reload(live)
    other = live.path.parent / "other.rpy"
    other.write_text("label start:\n    return\n")

    script = renpy.game.script
    script.load_appropriate_file(".rpyc", ["_ren.py", ".rpy"], str(other.parent), "other", [])

    assert len(script.duplicate_labels) == 1
    assert "The label start is defined twice" in script.duplicate_labels[0]


def test_screens_that_use_each_other_are_reported(running, mocker):
    """Each screen is prepared by itself, when it's shown."""

    mocker.patch.object(renpy.config, "developer", True)
    running("screen one():\n    use two\n\nscreen two():\n    use one\n\nlabel start:\n    return\n")

    with pytest.raises(Exception, match="use each other in a loop: one, two"):
        renpy.display.screen.get_screen_variant("one").ast.prepare_screen()


def test_edits_reload_a_game_that_did_not_start(running):
    """Definitions can be missing after an exception."""

    live = running()
    renpy.game.contexts[0].init_phase = True
    live.write('"One."', '"Uno."')

    assert not livereload.update([live.fn])


def test_the_analysis_cache_can_be_emptied():
    """A reload with live reload off starts over."""

    cache = renpy.pyanalysis.CompilerCache()
    cache.ast_eval_cache["a"] = cache.ast_exec_cache["b"] = object()
    cache.clear()

    assert not cache.ast_eval_cache
    assert not cache.ast_exec_cache


def test_each_store_is_created_once(running):
    """Only the first statement in a store has to run early."""

    live = running(
        "define gui.a = 1\ndefault b.c = 1\ndefault b.d = 1\n\ninit python in b:\n    e = 1\n\n"
        "init python in f:\n    g = 1\n\nlabel start:\n    return\n"
    )
    loaded = renpy.script.LoadedStatements(live.script.file_stmts["game/script.rpy"])

    assert [(type(i), i.store) for i in loaded.early] == [
        (renpy.ast.Define, "store.gui"),
        (renpy.ast.Default, "store.b"),
        (renpy.ast.Python, "store.f"),
    ]
    assert len(loaded.init) == 5


def test_strings_to_translate_follow_edits(running):
    """Menu choices are looked up when translations are generated."""

    live = running()
    translator = live.script.translator
    fn = str(live.path)
    assert translator.get_additional_strings(fn) == [(25, "Two.")]

    live.swap('"Two."', '"Zwei."')
    assert translator.get_additional_strings(fn) == [(25, "Zwei.")]
    assert translator.get_additional_strings("other.rpy") == []
