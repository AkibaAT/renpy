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


"""Writes .rpyc files with the names the running script uses."""

import collections
import hashlib
import time
from typing import Any

import renpy
from renpy.livereload import edit
from renpy.livereload.edit import Name


def compiled_filename(fn: str) -> str:
    return fn.removesuffix("_ren.py") + ".rpyc" if fn.endswith("_ren.py") else fn + "c"


def write_files() -> None:
    """Writes the scripts edited since they were last written."""

    if renpy.macapp:
        return

    for fn in sorted(edit.stale_files):
        start = time.perf_counter()

        try:
            write_file(fn)
        except Exception:
            renpy.display.log.write("Live reload: couldn't write %s.", compiled_filename(fn))
            renpy.display.log.exception()
        else:
            renpy.livereload.log("wrote %s in %.1f ms.", compiled_filename(fn), 1000 * (time.perf_counter() - start))

    edit.stale_files.clear()


def write_file(fn: str) -> None:
    script = renpy.game.script
    elided = renpy.lexer.elide_filename(fn)
    running = renpy.script.collapse_stmts(script.file_stmts[elided])
    text = edit.running_source(fn)
    assert text is not None

    all_pycode = script.all_pycode
    deferred = renpy.parser.deferred_parse_errors
    renpy.parser.deferred_parse_errors = collections.defaultdict(list)

    try:
        stmts = renpy.parser.parse(fn, text)

        if renpy.parser.get_parse_errors() or not stmts:
            return

        name_statements(running, stmts, elided)
        script.write_rpyc(compiled_filename(fn), script.rpyc_metadata(), stmts, digest(fn, text), running)
        renpy.livereload.scripts.wrote_compiled(fn)

    finally:
        script.all_pycode = all_pycode
        renpy.parser.deferred_parse_errors = deferred
        renpy.parser.parsed_expressions = []


def digest(fn: str, text: str) -> bytes:
    """The file's digest, or that of text if they differ."""

    with open(fn, "rb") as f:
        data = f.read()

    if edit.read_source(fn) != text:
        data = text.encode("utf-8")

    return hashlib.md5(data + renpy.script.RPYC_MAGIC).digest()


def place(node: Any) -> tuple[Any, int]:
    """Identifies a statement within a file."""
    return (renpy.ast.Say if isinstance(node, renpy.ast.Say) else type(node)), node.linenumber


def name_statements(running: list[Any], stmts: list[Any], elided: str) -> None:
    """Names parsed statements like those in the running script."""

    copy_names(running, stmts)
    renpy.game.script.assign_names(stmts, elided)


def copy_names(running: list[Any], stmts: list[Any]) -> None:
    """Copies the names of statements parsed from the same text."""

    names: dict[Any, collections.deque[Name]] = collections.defaultdict(collections.deque)

    for n in running:
        if not edit.is_wrapper(n):
            names[place(n)].append(n.name)

    for n in renpy.script.collapse_stmts(stmts):
        if n.name is None and (choices := names[place(n)]):
            n.name = choices.popleft()
