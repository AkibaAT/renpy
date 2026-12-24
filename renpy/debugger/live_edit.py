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


"""Applies edited scripts to the running game."""

from __future__ import annotations

import os
import re
from typing import Any, TYPE_CHECKING

import renpy
from .script_index import get_index, normalize_path

if TYPE_CHECKING:
    from .core import DebuggerCore

FILES = r"(\.rpym?|_ren\.py)$"
ERROR = re.compile(r'File "(?P<file>.*?)", line (?P<line>\d+): (?P<message>.*)', re.DOTALL)

# What two versions of a line have to share.
SAY_FIELDS = ("who", "with_", "interact", "attributes", "arguments", "temporary_attributes")


class LiveEditManager:
    """Shows edited dialogue in place, or reloads for other edits."""

    def __init__(self, debugger: DebuggerCore):
        self.debugger = debugger
        self.is_enabled = False
        self.had_autoreload = False

        # Maps paths to the text that the game runs.
        self.texts: dict[str, str] = {}

        # The files with errors.
        self.broken: set[str] = set()

    def enable(self) -> None:
        if not self.is_enabled:
            self.had_autoreload = renpy.autoreload
            self.is_enabled = True

        self.start()

    def disable(self) -> None:
        if not self.is_enabled:
            return

        self.is_enabled = False
        renpy.autoreload = self.had_autoreload
        functions = renpy.config.autoreload_functions
        functions[:] = [i for i in functions if i != (FILES, self.on_change)]

    def start(self) -> None:
        """Watch the scripts. This is repeated after reloads."""
        if not self.is_enabled:
            return

        renpy.autoreload = True
        self.broken.clear()
        self.texts = {}

        for path in get_index().files:
            if os.path.isfile(path) and path.startswith(os.path.realpath(renpy.config.gamedir) + os.sep):
                self.texts[path] = read(path)
                renpy.loader.add_auto(path)

        if (FILES, self.on_change) not in renpy.config.autoreload_functions:
            renpy.config.autoreload_functions.insert(0, (FILES, self.on_change))

        if renpy.loader.auto_thread is None or not renpy.loader.auto_thread.is_alive():
            renpy.loader.auto_init()

    def on_change(self, name: str) -> None:
        """Apply a changed file, given relative to the game directory."""
        path = normalize_path(os.path.join(renpy.config.gamedir, name))

        if not os.path.isfile(path):
            self.reload()

        text = read(path)
        nodes, errors = parse(path, text)

        for error in errors:
            self.show_error(path, error)

        if errors:
            self.broken.add(path)
            return

        if path in self.broken:
            self.broken.remove(path)
            self.debugger.show_output(f"{name} has no errors")

        changed = self.get_changed_dialogue(path, text, nodes)

        if changed is None:
            self.reload()

        self.texts[path] = text
        self.apply(path, changed)

    def reload(self) -> None:
        # Saving the game for the reload would check files again.
        renpy.loader.reloading = True
        renpy.exports.reload_script()

    def show_error(self, path: str, error: str) -> None:
        match = ERROR.match(error)
        line = int(match["line"]) if match else 1
        self.debugger.show_output(error, category="stderr", source={"path": path}, line=line)

    def get_changed_dialogue(self, path: str, text: str, nodes: list[Any]) -> list[tuple[Any, str]] | None:
        """Return lines with new text, or None after other changes."""
        if path not in self.texts:
            return None

        old_lines = get_lines(path, self.texts[path])
        new_lines = get_lines(path, text)

        if old_lines.keys() != new_lines.keys():
            return None

        numbers = {i for i in old_lines if old_lines[i] != new_lines[i]}
        live = get_dialogue(get_index().files.get(path, ()), numbers)
        edited = get_dialogue(flatten(nodes), numbers)
        changed = []

        for number in numbers:
            old, new = live.get(number, ()), edited.get(number, ())

            if len(old) != 1 or len(new) != 1 or get_fields(old[0]) != get_fields(new[0]):
                return None

            changed.append((old[0], new[0].what))

        return changed

    def apply(self, path: str, changed: list[tuple[Any, str]]) -> None:
        current = renpy.game.script.namemap.get(renpy.game.context().current)

        for node, what in changed:
            node.what = what

        # The offsets that other editors use have moved.
        name = renpy.lexer.elide_filename(path)
        renpy.scriptedit.files.discard(name)

        for i in [i for i in renpy.scriptedit.lines if i[0] == name]:
            del renpy.scriptedit.lines[i]

        if len(renpy.game.contexts) == 1 and any(node is current for node, _ in changed):
            renpy.exports.rollback(checkpoints=0, force=True, greedy=True)


def read(path: str) -> str:
    with open(path, encoding="utf-8") as f:
        return f.read()


def get_lines(path: str, text: str) -> dict[int, str]:
    return {number: line for _, number, line in renpy.lexer.list_logical_lines(path, text)}


def parse(path: str, text: str) -> tuple[list[Any], list[str]]:
    """Return a file's statements and errors, without running it."""
    script = renpy.game.script
    parser = renpy.parser
    exception_info = renpy.game.exception_info
    recording = script.record_pycode

    script.all_pycode = []
    script.record_pycode = True
    parser.parsed_expressions.clear()

    try:
        nodes = parser.parse(path, text)
        script.update_bytecode(parser.parsed_expressions)
        # Python code can report the same line twice.
        errors = {error.partition("\n")[0]: error for error in reversed(parser.get_parse_errors())}
        return nodes or [], list(errors.values())[::-1]
    finally:
        parser.parsed_expressions.clear()
        script.record_pycode = recording
        renpy.game.exception_info = exception_info


def flatten(nodes: list[Any]) -> list[Any]:
    rv: list[Any] = []

    for node in nodes:
        node.get_children(rv.append)

    return rv


def get_dialogue(nodes: Any, numbers: set[int]) -> dict[int, list[Any]]:
    """Return the lines of dialogue by their number."""
    rv: dict[int, list[Any]] = {}

    for node in nodes:
        if node.linenumber in numbers and isinstance(node, renpy.ast.Say):
            rv.setdefault(node.linenumber, []).append(node)

    return rv


def get_fields(node: Any) -> list[Any]:
    fields = [getattr(node, i) for i in SAY_FIELDS]
    fields.append(node.identifier if node.explicit_identifier else None)
    return [vars(i) if hasattr(i, "__dict__") else i for i in fields]
