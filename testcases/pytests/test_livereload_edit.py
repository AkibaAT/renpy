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

"""Tests that an edited script equals one that's loaded again."""

import pytest

import renpy
from renpy.livereload import edit

SCRIPT = """\
define e = Character("Eileen")

label start:
    scene black
    "One."
    e "Two."
    menu:
        "Three?"
        "Yes":
            "Four."
        "No":
            jump other
    if flag:
        "Five."
    else:
        "Six."
    "Seven."
    return

label other:
    "Eight."
    $ x = 1
    call sub from _call_sub
    "Nine."
    return

label sub:
    while x < 3:
        $ x += 1
    return
"""


def place(node):
    """
    Identifies a statement without using its name.
    """
    return None if node is None else (type(node).__name__, node.linenumber)


def shape(statements):
    """
    The kind, line, text and next statement of each statement.
    """
    return [
        (*place(i), getattr(i, "what", None), place(i.next), i.name if isinstance(i.name, str) else None)
        for i in statements
    ]


EDITS = {
    "text": ('"One."', '"Uno."'),
    "insert": ('    "One."\n', '    "One."\n    "New."\n    "Newer."\n'),
    "delete": ('    e "Two."\n', ""),
    "statement kind": ('    "One."\n', "    scene white\n"),
    "nested": ('"Four."', '"Four."\n            "And a half."'),
    "menu choice": ('        "No":\n            jump other\n', ""),
    "add a choice": ('        "No":', '        "Maybe":\n            pass\n        "No":'),
    "if condition": ("    if flag:\n", "    if flag and x:\n"),
    "add elif": ("    else:\n", '    elif other:\n        "Other."\n    else:\n'),
    "remove else": ('    else:\n        "Six."\n', ""),
    "indent": ('    "Seven."\n', '    if flag:\n        "Seven."\n'),
    "last statement": ('    "Seven."\n    return\n', '    "Seven."\n'),
    "add a label": ("label other:", 'label between:\n    "Between."\n\nlabel other:'),
    "rename a label": ("label sub:", "label subroutine:"),
    "remove a label": ("label sub:\n    while", "    while"),
    "comment": ("label other:", "# A comment.\nlabel other:"),
    "comment above the first statement": ("define e = ", "# A comment.\ndefine e = "),
    "loop body": ("        $ x += 1\n", '        $ x += 1\n        "Loop."\n'),
    "join lines": ('    "One."\n    e "Two."\n', '    "One.\n    Two."\n'),
}


@pytest.mark.parametrize("old, new", EDITS.values(), ids=EDITS)
def test_edit_matches_a_new_load(load_script, old, new):
    live = load_script(SCRIPT)
    first = shape(live.statements)

    live.swap(old, new)
    edited = shape(live.statements)

    if new:
        live.swap(new, old)
        assert shape(live.statements) == first

    assert edited == shape(load_script(SCRIPT.replace(old, new)).statements)


def test_comments_above_the_first_statement_preserve_name(load_script):
    live = load_script("# A comment.\n" + SCRIPT)
    first_name = live.statements[0].name
    live.swap("# A comment.\n", "")

    assert live.statements[0].name == first_name
    assert live.statements[0].linenumber == 1


def test_statements_that_did_not_change_keep_their_names(load_script):
    live = load_script(SCRIPT)
    names = {i.what: i.name for i in live.statements if isinstance(i, renpy.ast.Say)}

    live.swap('    "One."\n', '    "Zero."\n    "One."\n')

    after = {i.what: i.name for i in live.statements if isinstance(i, renpy.ast.Say)}
    assert after.pop("Zero.") not in names.values()
    assert after == names


def test_edited_text_keeps_the_name_of_the_statement(load_script):
    live = load_script(SCRIPT)
    name = live.find(renpy.ast.Say, "Two.").name

    update = live.swap('e "Two."', 'e "Two, but longer."')

    assert live.find(renpy.ast.Say, "Two, but longer.").name == name
    assert live.script.lookup(name).what == "Two, but longer."
    assert name in update.changed


def test_removed_statements_lead_to_the_next_one(load_script):
    live = load_script(SCRIPT)
    removed = live.find(renpy.ast.Say, "One.").name

    update = live.swap('    "One."\n', "")

    assert update.moved[removed] == live.find(renpy.ast.Say, "Two.").name


@pytest.mark.parametrize(
    "old, new, message",
    [
        ('e "Two."', 'e "Two.', "unterminated string"),
        ("    if flag:\n", "    if flag +:\n", "invalid syntax"),
        ("jump other", "jump", "expected"),
        ("label other:", "label start:", "start"),
    ],
)
def test_errors_leave_the_running_script_alone(load_script, old, new, message):
    live = load_script(SCRIPT)
    before = [(id(i), i.linenumber) for i in live.statements]
    live.write(old, new)
    text = live.path.read_text()

    with pytest.raises(edit.EditError) as e:
        edit.prepare(live.fn, text)

    assert message in "".join(e.value.messages)
    assert [(id(i), i.linenumber) for i in live.statements] == before


def test_byte_order_marks_are_only_skipped_at_the_start(load_script):
    live = load_script("\ufeff" + SCRIPT)
    live.write("\ufeff", "\n\ufeff")
    text = live.path.read_text()

    with pytest.raises(edit.EditError):
        edit.prepare(live.fn, text)


def test_moved_expressions_are_only_checked_once(load_script, mocker):
    screen = "screen long():\n    vbox:\n" + "".join(f"        text str({i} + 1) size {i} + 2\n" for i in range(200))
    live = load_script(SCRIPT + "\n" + screen)

    update_bytecode = mocker.spy(renpy.game.script, "update_bytecode")

    live.swap("    vbox:\n", "    vbox:\n        null\n")
    live.write("text str(150 + 1)", "text str(150 +)")
    text = live.path.read_text()
    update_bytecode.reset_mock()

    with pytest.raises(edit.EditError) as e:
        edit.prepare(live.fn, text)

    assert "str(150 +)" in "".join(e.value.messages)
    assert update_bytecode.call_count >= 1
    assert len(update_bytecode.call_args.args[0]) < 100


def test_python_in_moved_statements_reports_new_lines(load_script):
    live = load_script(SCRIPT)
    live.swap('    "One."\n', '    "One."\n    "New."\n')

    node = next(i for i in live.statements if isinstance(i, renpy.ast.Python))
    assert max(line for _, _, line in node.code.bytecode.co_lines()) == node.linenumber


def test_externally_changed_file_is_not_edited(load_script):
    live = load_script(SCRIPT)
    edit.forget_source(live.fn)

    with pytest.raises(edit.NeedsReload):
        edit.prepare(live.fn, SCRIPT + "\n")


def test_statement_list_follows_edits(load_script):
    live = load_script(SCRIPT)
    live.swap('    "One."\n', '    "Uno."\n')
    edit.replace_all_stmts()

    text = [i.what for i in live.script.all_stmts if isinstance(i, renpy.ast.Say)]
    assert "Uno." in text
    assert "One." not in text


def test_moving_an_analyzed_screen_moves_nothing_else(load_script, mocker):
    mocker.patch.object(renpy, "autoreload", True)
    live = load_script(
        """\
screen inner():
    text "in"

label start:
    return

screen outer():
    text "out"
    use inner
"""
    )

    def lines():
        rv = []

        for i in live.statements:
            if isinstance(i, renpy.ast.Screen):
                rv.append(sorted(part.location[1] for part in renpy.livereload.screens.parts(i.screen)))

        return rv

    outer = renpy.display.screen.get_screen_variant("outer").ast
    outer.prepare_screen()
    live.swap("    return\n", "    pass\n    return\n")

    assert lines() == [[1, 2], [8, 9, 10]]

    renpy.livereload.screens.reset(outer)
    assert lines() == [[1, 2], [8, 9, 10]]


def test_deleting_active_non_rollback_menu_requests_reload(load_script, mocker):
    """Deleting an active menu in a non-rollback context raises NeedsReload before mutating script state."""

    live = load_script(
        """\
label start:
    menu:
        "A":
            pass
    return
"""
    )
    menu_node = next(n for n in live.statements if isinstance(n, renpy.ast.Menu))
    ctx = renpy.execution.Context(False)
    ctx.current = menu_node.name
    mocker.patch.object(renpy.game, "contexts", [ctx])

    with pytest.raises(edit.NeedsReload, match="menu choices changed"):
        live.swap(
            """\
    menu:
        "A":
            pass
""",
            "    pass\n",
        )

    assert "menu:" in edit.sources[live.fn]
    assert renpy.game.script.namemap[menu_node.name] is menu_node


def test_active_changed_menu_keeps_choice_block_chained(load_script, mocker):
    """Editing an active menu's choices keeps old choice blocks chained to the live continuation."""

    live = load_script(
        """\
label start:
    menu:
        "A":
            $ x = 1
            $ y = 2
    $ after = 3
    return
"""
    )
    menu_node = next(n for n in live.statements if isinstance(n, renpy.ast.Menu))
    ctx = renpy.execution.Context(True)
    ctx.current = menu_node.name
    mocker.patch.object(renpy.game, "contexts", [ctx])

    live.swap(
        """\
        "A":
            $ x = 1
            $ y = 2
""",
        """\
        "B":
            $ x = 9
""",
    )

    choice_block = menu_node.items[0][2]
    assert choice_block[0].next is choice_block[1]
    assert choice_block[1].next is not None
    assert choice_block[1].next.name in renpy.game.script.namemap


def test_unchanged_say_statements_are_not_marked_changed(load_script):
    """Default-language TranslateSay nodes match newly parsed Say nodes so unchanged dialogue stays unchanged."""

    live = load_script(SCRIPT)
    one_name = live.find(renpy.ast.Say, "One.").name
    two_name = live.find(renpy.ast.Say, "Two.").name
    seven_name = live.find(renpy.ast.Say, "Seven.").name

    update = live.swap('e "Two."', 'e "Two edited."')

    assert two_name in update.changed
    assert one_name not in update.changed
    assert seven_name not in update.changed


def test_repeated_edits_keep_active_menu_choice_blocks_linked(load_script, mocker):
    """Multiple edits while suspended on an active Menu keep its choice blocks linked to live statements."""

    live = load_script(
        """\
label start:
    menu:
        "A":
            $ x = 1
            $ y = 2
    $ after = 3
    return
"""
    )
    menu_node = next(n for n in live.statements if isinstance(n, renpy.ast.Menu))
    ctx = renpy.execution.Context(True)
    ctx.current = menu_node.name
    mocker.patch.object(renpy.game, "contexts", [ctx])

    # Edit 1: touches line after menu (menu choices unchanged -> menu_node updated to Edit 1's blocks).
    live.swap("$ after = 3", "$ after = 4")
    # Edit 2: another edit while still suspended on the original menu_node instance.
    live.swap("$ after = 4", "$ after = 5")

    choice_block = menu_node.items[0][2]
    assert choice_block[0].next is choice_block[1]
    assert choice_block[1].next is not None
    assert choice_block[1].next.name in renpy.game.script.namemap
