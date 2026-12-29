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

import re
import reprlib

import renpy

ADDRESS = re.compile(r" at 0x[0-9a-fA-F]+")


class Formatter(reprlib.Repr):
    """
    Also shortens the containers that support rollback.
    """

    def __init__(self, size: int):
        super().__init__(maxstring=size, maxother=size, maxlong=size, maxlist=20, maxtuple=20, maxset=20, maxdict=20)

    repr_RevertableList = reprlib.Repr.repr_list
    repr_RevertableSet = reprlib.Repr.repr_set
    repr_RevertableDict = reprlib.Repr.repr_dict
    repr_RevertableDefaultDict = reprlib.Repr.repr_dict

    def repr_instance(self, x, level: int) -> str:
        try:
            text = ADDRESS.sub("", repr(x))
        except (*renpy.game.CONTROL_EXCEPTIONS, renpy.display.core.EndInteraction):
            raise
        except Exception:
            return f"<{type(x).__name__}>"

        if len(text) > self.maxother:
            i = max(0, (self.maxother - 3) // 2)
            j = max(0, self.maxother - 3 - i)
            text = text[:i] + "..." + text[len(text) - j :]
        return text


_FORMATTERS = {100: Formatter(100)}


def format_value(value, size: int = 100) -> str:
    """
    Returns a short text for a value, without memory addresses.
    """

    try:
        formatter = _FORMATTERS.get(size)
        if formatter is None:
            formatter = _FORMATTERS.setdefault(size, Formatter(size))
        text = formatter.repr(value)
    except (*renpy.game.CONTROL_EXCEPTIONS, renpy.display.core.EndInteraction):
        raise
    except Exception:
        return f"<{type(value).__name__}>"

    return text if len(text) <= size else text[:size] + "..."


def _imspec_name(node) -> str:
    """
    Returns a display name for a Show, Scene, or Hide node.
    """

    imspec = node.imspec
    if not imspec:
        return ""

    if len(imspec) >= 6 and bool(imspec[1]):
        return f"expression {imspec[1]}"

    return " ".join(imspec[0]) if imspec[0] else ""


def get_statement_text(node) -> str:
    """
    Returns a statement roughly as the script has it.
    """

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
        name = _imspec_name(node)
        return f"{type(node).__name__.lower()} {name}".strip()

    if isinstance(node, ast.With):
        return f"with {node.expr}"

    if isinstance(node, ast.UserStatement):
        return node.line

    return type(node).__name__.lower()
