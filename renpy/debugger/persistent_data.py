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


"""Inspects and changes persistent data."""

from __future__ import annotations

from typing import Any

import renpy
from .formatting import format_value

PARSERS = {
    "eval": lambda text: renpy.python.py_eval(text),
    "string": str,
    "int": int,
    "float": float,
    "bool": lambda text: text.strip().lower() in ("true", "1", "yes"),
    "none": lambda text: None,
}


def describe(name: str, value: Any) -> dict[str, Any]:
    return {"name": name, "value": format_value(value, 200), "valueType": type(value).__name__}


def get_defaults() -> dict[str, Any]:
    """Return the values that default statements give."""
    return {
        i.varname: renpy.python.py_eval_bytecode(i.code.bytecode)
        for i in renpy.ast.default_statements
        if isinstance(i, renpy.ast.Default) and i.store == "store.persistent"
    }


def get_data() -> dict[str, Any]:
    defaults = get_defaults()

    persistent = [
        {**describe(name, value), "isDefault": value == defaults.get(name)}
        for name, value in sorted(vars(renpy.game.persistent).items())
        if not name.startswith("_")
    ]

    preferences = []

    for name, value in sorted(vars(renpy.game.preferences).items()):
        title = name.replace("_", " ").capitalize()

        if name in ("volumes", "mute"):
            kind = name.rstrip("s")
            preferences += [
                {**describe(f"{kind}_{mixer}", i), "displayName": f"{mixer.capitalize()} {kind}"}
                for mixer, i in sorted(value.items())
            ]
        elif not name.startswith("_") and (value is None or isinstance(value, (bool, int, float, str))):
            preferences.append({**describe(name, value), "displayName": title})

    return {
        "persistent": persistent,
        "preferences": preferences,
        "persistentCount": len(persistent),
        "preferencesCount": len(preferences),
    }


def set_value(name: str, text: str, kind: str = "string") -> None:
    """Parse a value and save it in a field."""
    if not name.isidentifier() or name.startswith("_"):
        raise ValueError(f"{name!r} can't be a persistent field")

    if kind not in PARSERS:
        raise ValueError(f"Unknown type: {kind}")

    setattr(renpy.game.persistent, name, PARSERS[kind](text))
    save()


def reset_value(name: str) -> None:
    """Give a field its default, or remove it without one."""
    if name.startswith("_") or name not in vars(renpy.game.persistent):
        raise ValueError(f"Persistent field not found: {name}")

    defaults = get_defaults()

    if name in defaults:
        setattr(renpy.game.persistent, name, defaults[name])
    else:
        delattr(renpy.game.persistent, name)

    save()


def save() -> None:
    renpy.exports.save_persistent()
    renpy.exports.restart_interaction()
