# Copyright 2004-2025 Tom Rothamel <pytom@bishoujo.us>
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


"""
Finds statements, labels, images and screens in the loaded script.
"""

from __future__ import annotations

import functools
import inspect
import os
from bisect import bisect_left, bisect_right
from types import CodeType
from typing import Any, Iterator, Optional

import renpy


@functools.cache
def normalize_path(path: str) -> str:
    """Return the real path of a file."""
    for base in (renpy.config.basedir, renpy.config.renpy_base):
        full_path = os.path.join(base or "", path)

        if os.path.exists(full_path):
            return os.path.realpath(full_path)

    return os.path.normpath(path)


def get_python_lines(code: CodeType, functions_only: bool) -> Iterator[int]:
    """Yield the lines of `code` that Python can stop at."""
    is_function = bool(code.co_flags & inspect.CO_OPTIMIZED)

    if is_function or not functions_only:
        lines = {line for _, _, line in code.co_lines() if line}

        # Calling a function doesn't stop at its "def".
        if is_function and len(lines) > 1:
            lines.discard(code.co_firstlineno)

        yield from lines

    for i in code.co_consts:
        if isinstance(i, CodeType):
            yield from get_python_lines(i, functions_only)


class ScriptIndex:
    """Finds things in the script by their name or place."""

    def __init__(self):
        self.script = renpy.game.script
        self._lines: dict[str, list[int]] = {}

        self.files: dict[str, list[Any]] = {}
        self.images: dict[tuple[str, ...], Any] = {}
        self.screens: dict[str, Any] = {}

        # Statements that follow a call on the same line.
        self.call_returns: set[Any] = set()

        self._attribute_lines: dict[tuple, Optional[int]] = {}

        # Maps files to the lines and names of their labels.
        self._labels: dict[str, tuple[list[int], list[str]]] = {}

        for node in self.script.namemap.values():
            self.files.setdefault(normalize_path(node.filename), []).append(node)

            if isinstance(node, renpy.ast.Image):
                self.images[tuple(node.imgname)] = node
            elif isinstance(node, renpy.ast.Call):
                following = node.next
                while following is not None and following.linenumber == node.linenumber:
                    self.call_returns.add(following.name)
                    following = following.next
            elif isinstance(node, renpy.ast.Screen):
                self.screens.setdefault(node.screen.name, node)
            elif isinstance(node, renpy.ast.UserStatement):
                words = node.line.replace(":", " ").split()
                if len(words) > 1 and words[0] == "layeredimage":
                    self.images[tuple(words[1:])] = node

        for path, nodes in self.files.items():
            nodes.sort(key=lambda node: node.linenumber)

            labels = [node for node in nodes if isinstance(node.name, str) and not node.name.startswith("_")]
            self._labels[path] = ([node.linenumber for node in labels], [node.name for node in labels])

    def get_label(self, filename: str, line: int) -> Optional[str]:
        """Return the label that `line` belongs to."""
        lines, names = self._labels.get(normalize_path(filename), ([], []))
        i = bisect_right(lines, line)
        return names[i - 1] if i else None

    def find_image(self, tag: str, attributes: Any = ()) -> Optional[Any]:
        """Return the statement that best matches a shown image."""
        names = [name for name in self.images if name[0] == tag]

        if not names:
            return None

        shown = {tag, *attributes}
        return self.images[
            max(names, key=lambda name: (shown.issuperset(name), len(shown.intersection(name)), -len(name)))
        ]

    def find_attribute_line(self, image_name: tuple[str, ...], group: Optional[str], attribute: str) -> Optional[int]:
        """Return the line of an attribute in a layeredimage statement."""
        key = (image_name, group, attribute)

        if key not in self._attribute_lines:
            node = self.images.get(image_name)
            self._attribute_lines[key] = node and self._find_attribute_line(node, group, attribute)

        return self._attribute_lines[key]

    def _find_attribute_line(self, node: Any, group: Optional[str], attribute: str) -> Optional[int]:
        try:
            with open(normalize_path(node.filename), encoding="utf-8-sig") as f:
                lines = f.read().splitlines()[node.linenumber - 1 :]
        except OSError:
            return None

        image_indent = len(lines[0]) - len(lines[0].lstrip())
        current_group = None
        group_indent = 0

        for number, line in enumerate(lines[1:], node.linenumber + 1):
            words = line.split("#")[0].replace(":", " ").split()
            if not words:
                continue

            indent = len(line) - len(line.lstrip())
            if indent <= image_indent:
                break

            if current_group is not None and indent <= group_indent:
                current_group = None

            if words[0] == "group" and len(words) > 1:
                current_group = words[1]
                group_indent = indent
            elif words[:2] == ["attribute", attribute] and current_group == group:
                return number

        return None

    def resolve_line(self, filename: str, line: int) -> Optional[int]:
        """Return the first line from `line` on that can run."""
        path = normalize_path(filename)
        nodes = self.files.get(path, [])

        # Screens run line by line, without statements of their own.
        i = bisect_right(nodes, line, key=lambda node: node.linenumber)
        if i and isinstance(nodes[i - 1], renpy.ast.Screen):
            return line

        if path not in self._lines:
            self._lines[path] = sorted(self._find_lines(path, nodes))

        lines = self._lines[path]
        i = bisect_left(lines, line)
        return lines[i] if i < len(lines) else None

    def _find_lines(self, path: str, nodes: list[Any]) -> set[int]:
        """Find the lines that can run once the game starts."""
        if not nodes and path.endswith(".py"):
            with open(path, "rb") as f:
                return set(get_python_lines(compile(f.read(), path, "exec"), False))

        rv = set()
        init = set()

        for node in nodes:
            if isinstance(node, renpy.ast.Init):
                node.get_children(init.add)
            elif isinstance(node, renpy.ast.EarlyPython):
                init.add(node)

        for node in nodes:
            if node not in init:
                rv.add(node.linenumber)

            code = getattr(getattr(node, "code", None), "bytecode", None)
            if isinstance(code, CodeType):
                rv.update(get_python_lines(code, node in init))

        return rv


_index: Optional[ScriptIndex] = None


def forget_index() -> None:
    """Forget the index, as the script was edited while running."""
    global _index
    _index = None


def get_index() -> ScriptIndex:
    """Return the index of the loaded script."""
    global _index

    if _index is None or _index.script is not renpy.game.script:
        normalize_path.cache_clear()
        _index = ScriptIndex()

    return _index
