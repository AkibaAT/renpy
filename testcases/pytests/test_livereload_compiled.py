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

"""Tests the .rpyc files written for edited scripts."""

import renpy
from renpy.livereload import compiled

SCRIPT = """\
label start:
    "One."
    menu:
        "Two.":
            "Three."
    "Four."
    return
"""


def test_loading_the_written_file_gives_the_same_names(load_script):
    live = load_script(SCRIPT)
    live.swap('    "One."\n', '    "Zero."\n    "One."\n')
    live.swap('"Three."', '"Three!"\n            "And more."')

    names = [(type(i), i.linenumber, i.name) for i in live.statements]
    source = live.path.read_text()
    compiled.write_files()

    again = load_script(source, compiled=True)
    assert [(type(i), i.linenumber, i.name) for i in again.statements] == names


def test_writing_leaves_the_running_script_alone(load_script):
    live = load_script(SCRIPT)
    live.swap('"One."', '"Uno."')
    statements = [id(i) for i in live.statements]
    known = dict(live.script.namemap)

    compiled.write_files()

    assert [id(i) for i in live.statements] == statements
    assert live.script.namemap == known
    assert renpy.parser.get_parse_errors() == []


def test_write_file_skips_forgotten_source(load_script):
    import os

    live = load_script(SCRIPT)
    rpyc = compiled.compiled_filename(live.fn)
    if os.path.exists(rpyc):
        os.unlink(rpyc)
    renpy.livereload.edit.forget_source(live.fn)
    compiled.write_file(live.fn)
    assert not os.path.exists(rpyc)


def test_write_file_does_not_leak_all_pycode(load_script):
    live = load_script(SCRIPT)
    live.swap('"One."', '"Uno."')
    before = list(live.script.all_pycode)
    compiled.write_file(live.fn)
    assert live.script.all_pycode == before


def test_write_files_drops_deleted_stale_file(load_script):
    live = load_script(SCRIPT)
    live.swap('"One."', '"Uno."')
    assert live.fn in renpy.livereload.edit.stale_files
    live.path.unlink()
    compiled.write_files()
    assert live.fn not in renpy.livereload.edit.stale_files


def test_write_file_rejects_active_deferred_parse_errors(load_script, mocker):
    """write_file() returns False and skips writing .rpyc when parsing triggers an active deferred parse error."""

    import os

    live = load_script(SCRIPT)
    rpyc = compiled.compiled_filename(live.fn)
    if os.path.exists(rpyc):
        os.unlink(rpyc)

    mocker.patch.object(renpy.config, "check_conflicting_properties", True)
    mocker.patch.object(
        renpy.livereload.edit,
        "running_source",
        return_value='screen conflict():\n    text "hi" xpos 0 xalign 0.5\n',
    )

    assert compiled.write_file(live.fn) is False
    assert not os.path.exists(rpyc)
