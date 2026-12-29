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

import collections
import hashlib
import os
import time
from typing import Any

import renpy
from renpy.livereload import edit
from renpy.livereload.edit import Name


def compiled_filename(fn: str) -> str:
    return fn.removesuffix("_ren.py") + ".rpyc" if fn.endswith("_ren.py") else fn + "c"


def write_files() -> None:
    """
    Writes the scripts edited since they were last written.
    """

    if renpy.macapp:
        return

    written = set()

    for fn in sorted(edit.stale_files):
        start = time.perf_counter()

        if not os.path.exists(fn):
            written.add(fn)
            continue

        try:
            ok = write_file(fn)
        except FileNotFoundError:
            written.add(fn)
        except renpy.game.CONTROL_EXCEPTIONS:
            raise
        except Exception:
            renpy.livereload.log("couldn't write %s.", compiled_filename(fn))
            renpy.display.log.exception()
        else:
            written.add(fn)
            if ok:
                renpy.livereload.log(
                    "wrote %s in %.1f ms.", compiled_filename(fn), 1000 * (time.perf_counter() - start)
                )

    edit.stale_files -= written


def write_file(fn: str) -> bool:
    fn = fn.replace("\\", "/")
    script = renpy.game.script
    elided = renpy.lexer.elide_filename(fn)
    file_stmts = script.file_stmts.get(elided)
    if file_stmts is None:
        return True
    running = renpy.script.collapse_stmts(file_stmts)
    text = edit.running_source(fn)
    if text is None:
        return False

    all_pycode = script.all_pycode
    script.all_pycode = []
    parse_errors = renpy.parser.parse_errors
    renpy.parser.parse_errors = []
    deferred = renpy.parser.deferred_parse_errors
    renpy.parser.deferred_parse_errors = collections.defaultdict(list)
    parsed_expressions = renpy.parser.parsed_expressions
    renpy.parser.parsed_expressions = []
    compiler_flags = renpy.python.file_compiler_flags.copy()

    try:
        stmts = renpy.parser.parse(fn, text)

        saved_deferred = {k: list(v) for k, v in renpy.parser.deferred_parse_errors.items()}
        if renpy.parser.get_parse_errors() or not stmts:
            return False
        renpy.parser.deferred_parse_errors.update(saved_deferred)

        name_statements(running, stmts, elided)
        return bool(script.write_rpyc(compiled_filename(fn), script.rpyc_metadata(), stmts, digest(fn, text), running))

    finally:
        script.all_pycode = all_pycode
        renpy.parser.parse_errors = parse_errors
        renpy.parser.deferred_parse_errors = deferred
        renpy.parser.parsed_expressions = parsed_expressions
        renpy.python.file_compiler_flags.clear()
        renpy.python.file_compiler_flags.update(compiler_flags)


def digest(fn: str, text: str) -> bytes:
    """
    The file's digest, or that of text if they differ.
    """

    with open(fn, "rb") as f:
        data = f.read()

    try:
        matches = edit.decode(data) == text
    except UnicodeDecodeError:
        matches = False

    if not matches:
        data = text.encode("utf-8")

    return hashlib.md5(data + renpy.script.RPYC_MAGIC, usedforsecurity=False).digest()


def place(node):
    """
    Identifies a statement within a file.
    """
    return (renpy.ast.Say if isinstance(node, renpy.ast.Say) else type(node)), node.linenumber


def name_statements(running, stmts, elided: str) -> None:
    """
    Names parsed statements like those in the running script.
    """

    copy_names(running, stmts)
    renpy.game.script.assign_names(stmts, elided)


def copy_names(running, stmts) -> None:
    """
    Copies the names of statements parsed from the same text.
    """

    names: dict[Any, collections.deque[Name]] = collections.defaultdict(collections.deque)

    for n in running:
        if not edit.is_wrapper(n):
            names[place(n)].append(n.name)

    for n in renpy.script.collapse_stmts(stmts):
        if n.name is None and (choices := names[place(n)]):
            n.name = choices.popleft()
