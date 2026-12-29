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

import functools
import inspect
import os
import stat
import threading
from bisect import bisect_left, bisect_right
from collections.abc import Iterator
from types import CodeType
from typing import Any

import renpy

ALLOWED_SCRIPT_EXTENSIONS = (".rpy", ".rpym", ".py")
MAX_SCRIPT_READ_BYTES = 10 * 1024 * 1024


def is_allowed_script_path(path: str) -> bool:
    resolved = normalize_path(path)
    try:
        real_path = os.path.realpath(resolved)
    except OSError:
        return False

    if not real_path.lower().endswith(ALLOWED_SCRIPT_EXTENSIONS):
        return False

    for root in (renpy.config.gamedir, renpy.config.basedir, renpy.config.renpy_base):
        if not root:
            continue
        try:
            real_root = os.path.normcase(os.path.realpath(root))
            if os.path.commonpath([real_root, os.path.normcase(real_path)]) == real_root:
                return True
        except ValueError:
            continue
    return False


def read_regular_file(path: str, max_bytes: int = MAX_SCRIPT_READ_BYTES) -> bytes | None:
    try:
        st = os.stat(path)
    except OSError:
        return None
    if not stat.S_ISREG(st.st_mode) or st.st_size > max_bytes:
        return None
    try:
        with open(path, "rb") as f:
            data = f.read(max_bytes + 1)
    except OSError:
        return None
    return None if len(data) > max_bytes else data


@functools.lru_cache(maxsize=4096)
def normalize_path(path: str) -> str:
    """
    Returns the real path of a file.
    """

    if not path:
        return ""

    for base in (renpy.config.basedir, renpy.config.gamedir, renpy.config.renpy_base):
        if not base:
            continue
        full_path = os.path.join(base, path)

        if os.path.exists(full_path):
            return os.path.realpath(full_path)

    return os.path.normpath(path)


def get_python_lines(code: CodeType, functions_only: bool) -> Iterator[int]:
    """
    Yields the lines of `code` that Python can stop at.
    """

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
    """
    Finds things in the script by their name or place.
    """

    def __init__(self):
        self.script = renpy.game.script
        self._lines: dict[str, list[int]] = {}
        self._init_only_lines: dict[str, set[int]] = {}
        self._screen_lines: dict[int, list[int]] = {}

        self.files: dict[str, list[Any]] = {}
        self.images: dict[tuple[str, ...], Any] = {}

        # Statements that follow a call on the same line.
        self.call_returns: set[Any] = set()

        # Maps files to the lines and names of their labels.
        self._labels: dict[str, tuple[list[int], list[str]]] = {}

        for node in list(self.script.namemap.values()):
            self._index_node(node)

        for path, nodes in self.files.items():
            # Sort ast.Screen after ast.Init at the same line so bisect_right finds the Screen node.
            nodes.sort(key=lambda node: (node.linenumber, isinstance(node, renpy.ast.Screen)))

            labels = [
                node
                for node in nodes
                if isinstance(node.name, str) and not isinstance(node, renpy.ast.Testcase)
            ]
            self._labels[path] = ([node.linenumber for node in labels], [node.name for node in labels])

    def _index_node(self, node) -> None:
        self.files.setdefault(os.path.normcase(normalize_path(node.filename)), []).append(node)

        if isinstance(node, renpy.ast.Image):
            self.images[tuple(node.imgname)] = node
        elif isinstance(node, renpy.ast.Call):
            following = node.next
            while following is not None and following.linenumber == node.linenumber:
                self.call_returns.add(following.name)
                following = following.next

    def get_label(self, filename: str, line: int) -> str | None:
        """
        Returns the label that `line` belongs to, or None for init/screen/Python-only lines.
        """

        path = os.path.normcase(normalize_path(filename))
        nodes = self.files.get(path)
        if not nodes:
            return None

        # Lines inside a screen do not belong to a preceding label.
        idx = bisect_right(nodes, line, key=lambda node: node.linenumber)
        if idx and isinstance(nodes[idx - 1], renpy.ast.Screen):
            screen_lines = self._collect_screen_lines(nodes[idx - 1].screen)
            if screen_lines and line <= screen_lines[-1]:
                return None

        # Lines inside init/early python functions do not belong to a preceding label.
        self._ensure_lines(path, nodes)
        if line in self._init_only_lines.get(path, ()):
            return None

        lines, names = self._labels.get(path, ([], []))
        i = bisect_right(lines, line)
        if not i:
            return None
        name = names[i - 1]
        return None if name.startswith("_") else name

    def find_image(self, tag: str, attributes=()):
        """
        Returns the statement that best matches a shown image.
        """

        names = [name for name in self.images if name[0] == tag]

        if not names:
            return None

        shown = {tag, *attributes}
        return self.images[
            max(names, key=lambda name: (shown.issuperset(name), len(shown.intersection(name)), -len(name)))
        ]

    def _collect_screen_lines(self, screen_ast) -> list[int]:
        if screen_ast is None:
            return []

        key = id(screen_ast)
        prepared = bool(getattr(screen_ast, "prepared", False))
        if prepared:
            with _index_lock:
                cached = self._screen_lines.get(key)
            if cached is not None:
                return cached

        lines: set[int] = set()
        seen: set[int] = set()

        def add_code(code) -> None:
            if isinstance(code, CodeType):
                lines.update(get_python_lines(code, False))

        def visit(node) -> None:
            if node is None or id(node) in seen:
                return
            seen.add(id(node))

            pycode = getattr(node, "code", None)
            bytecode = getattr(pycode, "bytecode", None)
            if isinstance(bytecode, CodeType):
                add_code(bytecode)
            elif not prepared and pycode is not None and isinstance(getattr(pycode, "linenumber", None), int):
                lines.add(pycode.linenumber)

            if not prepared and node is not screen_ast:
                loc = getattr(node, "location", None)
                if isinstance(loc, tuple) and len(loc) >= 2 and isinstance(loc[1], int) and loc[1] > 0:
                    lines.add(loc[1])

            for attr in ("expression_expr", "expr", "positional_exprs", "keyword_exprs"):
                add_code(getattr(node, attr, None))

            for entry in getattr(node, "prepared_entries", ()) or ():
                add_code(entry[0])
                visit(entry[1])

            for child in getattr(node, "children", ()) or ():
                visit(child)
            for _cond, block in getattr(node, "entries", ()) or ():
                visit(block)
            visit(getattr(node, "block", None))

        visit(screen_ast)
        visit(getattr(screen_ast, "const_ast", None))
        visit(getattr(screen_ast, "not_const_ast", None))
        result = sorted(lines)
        if prepared:
            with _index_lock:
                self._screen_lines[key] = result
        return result

    def _ensure_lines(self, path: str, nodes: list[Any]) -> list[int]:
        with _index_lock:
            lines = self._lines.get(path)
            if lines is None:
                all_lines, init_only = self._find_lines(path, nodes)
                lines = sorted(all_lines)
                self._lines[path] = lines
                self._init_only_lines[path] = init_only
            return lines

    def resolve_line(self, filename: str, line: int) -> int | None:
        """
        Returns the first line from `line` on that can run.
        """

        path = os.path.normcase(normalize_path(filename))
        nodes = self.files.get(path, [])

        # Screens run from their SL2 AST nodes.
        i = bisect_right(nodes, line, key=lambda node: node.linenumber)
        if i and isinstance(nodes[i - 1], renpy.ast.Screen):
            screen_node = nodes[i - 1]
            screen_lines = self._collect_screen_lines(screen_node.screen)
            if screen_lines and line <= screen_lines[-1]:
                j = bisect_left(screen_lines, line)
                return screen_lines[j] if j < len(screen_lines) else None

        lines = self._ensure_lines(path, nodes)
        i = bisect_left(lines, line)
        return lines[i] if i < len(lines) else None

    def _find_lines(self, path, nodes) -> tuple[set[int], set[int]]:
        if not nodes and path.lower().endswith(".py"):
            if not is_allowed_script_path(path):
                return set(), set()
            data = read_regular_file(path)
            if data is None:
                return set(), set()
            try:
                return set(get_python_lines(compile(data, path, "exec"), False)), set()
            except (SyntaxError, ValueError):
                return set(), set()

        script_lines: set[int] = set()
        init_lines: set[int] = set()
        init = set()

        for node in nodes:
            if isinstance(node, renpy.ast.Init):
                node.get_children(init.add)
            elif isinstance(node, renpy.ast.EarlyPython):
                init.add(node)

        for node in nodes:
            in_init = node in init
            target = init_lines if in_init else script_lines
            if not in_init:
                target.add(node.linenumber)

            code = getattr(getattr(node, "code", None), "bytecode", None)
            if isinstance(code, CodeType):
                target.update(get_python_lines(code, in_init))

        return script_lines | init_lines, init_lines - script_lines


_index_lock = threading.RLock()
_index: ScriptIndex | None = None


def forget_index() -> None:
    """
    Drops the cached index after a live script edit.
    """

    global _index
    with _index_lock:
        normalize_path.cache_clear()
        _index = None


def get_index() -> ScriptIndex:
    """
    Returns the index of the loaded script.
    """

    global _index

    with _index_lock:
        if _index is None or _index.script is not renpy.game.script:
            normalize_path.cache_clear()
            _index = ScriptIndex()

        return _index
