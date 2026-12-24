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


"""Shortens values and statements for display."""

from __future__ import annotations

import re
import reprlib
from typing import Any

import renpy

ADDRESS = re.compile(r" at 0x[0-9a-fA-F]+")


class Formatter(reprlib.Repr):
    """Also shortens the containers that support rollback."""

    def __init__(self, size: int):
        super().__init__(maxstring=size, maxother=size, maxlong=size, maxlist=20, maxtuple=20, maxset=20, maxdict=20)

    repr_RevertableList = reprlib.Repr.repr_list
    repr_RevertableSet = reprlib.Repr.repr_set
    repr_RevertableDict = reprlib.Repr.repr_dict

    def repr_instance(self, x: Any, level: int) -> str:
        text = ADDRESS.sub("", repr(x))
        return text if len(text) <= self.maxother else text[: self.maxother] + "..."


def format_value(value: Any, size: int = 100) -> str:
    """Return a short text for a value, without memory addresses."""
    try:
        text = Formatter(size).repr(value)
    except Exception:
        return f"<{type(value).__name__}>"

    return text if len(text) <= size else text[:size] + "..."


def get_statement_text(node: Any) -> str:
    """Return a statement roughly as the script has it."""
    ast = renpy.ast

    if isinstance(node, ast.Say):
        what = node.what if len(node.what) <= 50 else node.what[:50] + "..."
        return f'{node.who or "narrator"}: "{what}"'

    if isinstance(node, ast.Label):
        return f"label {node.name}:"

    if isinstance(node, ast.Jump):
        return f"jump {node.target}"

    if isinstance(node, ast.Call):
        return f"call {node.label}"

    if isinstance(node, (ast.Show, ast.Scene, ast.Hide)):
        name = " ".join(node.imspec[0]) if node.imspec else ""
        return f"{type(node).__name__.lower()} {name}".strip()

    if isinstance(node, ast.With):
        return f"with {node.expr}"

    if isinstance(node, ast.UserStatement):
        return node.line

    return type(node).__name__.lower()
