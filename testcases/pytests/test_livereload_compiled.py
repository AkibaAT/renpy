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
    """
    Saves made after an edit load once the game restarts.
    """

    live = load_script(SCRIPT)
    live.swap('    "One."\n', '    "Zero."\n    "One."\n')
    live.swap('"Three."', '"Three!"\n            "And more."')

    names = [(type(i), i.linenumber, i.name) for i in live.statements]
    source = live.path.read_text()
    compiled.write_files()

    again = load_script(source, compiled=True)
    assert [(type(i), i.linenumber, i.name) for i in again.statements] == names


def test_writing_leaves_the_running_script_alone(load_script):
    """Writing parses the file again, apart from the running script."""

    live = load_script(SCRIPT)
    live.swap('"One."', '"Uno."')
    statements = [id(i) for i in live.statements]
    known = dict(live.script.namemap)

    compiled.write_files()

    assert [id(i) for i in live.statements] == statements
    assert live.script.namemap == known
    assert renpy.parser.get_parse_errors() == []
