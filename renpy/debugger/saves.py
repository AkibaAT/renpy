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


"""Inspects save files, without loading them into the game."""

from __future__ import annotations

import time
import types
from typing import Any

import renpy
from renpy import remote
from .formatting import format_value, get_statement_text
from .script_index import get_index, normalize_path

# Maps slots to their time of change and label.
labels: dict[str, tuple[float, str | None]] = {}


def read(slot: str) -> tuple[dict[str, Any], Any]:
    """Return the variables and rollback log of a slot."""
    if not renpy.loadsave.can_load(slot):
        raise ValueError(f"Save not found: {slot}")

    data, signatures = renpy.loadsave.location.load(slot)
    savetoken = renpy.savetoken
    is_checked = savetoken.token_dir is not None and (savetoken.signing_keys or savetoken.mldsa_signing_keys)

    # Unpickling can run any code that the file contains.
    if is_checked and not savetoken.verify_data(data, signatures):
        raise ValueError(f"Save {slot} comes from another computer. Load it in the game once to trust it.")

    # Unpickled objects would otherwise end up in the game's log.
    game_log = renpy.game.log
    mutate_flag = renpy.revertable.mutate_flag
    renpy.game.log = types.SimpleNamespace(mutated={})

    try:
        roots, log = renpy.loadsave.loads(data)
    finally:
        renpy.game.log = game_log
        renpy.revertable.mutate_flag = mutate_flag

    variables = {}

    for name, value in roots.items():
        if name.startswith("store.") and "._" not in name and value is not renpy.rollback.deleted:
            variables[name.removeprefix("store.")] = value

    return variables, log


def get_node(log: Any) -> Any:
    """Return the statement that a save is at."""
    return renpy.game.script.namemap.get(log.log[-1].context.current) if log.log else None


def get_label(slot: str) -> str | None:
    """Return the label that a save is at."""
    mtime = renpy.loadsave.slot_mtime(slot)

    if slot not in labels or labels[slot][0] != mtime:
        try:
            node = get_node(read(slot)[1])
            label = get_index().get_label(node.filename, node.linenumber) if node else None
        except Exception:
            label = None

        labels[slot] = (mtime, label)

    return labels[slot][1]


def describe_slot(slot: str) -> dict[str, Any]:
    metadata = renpy.loadsave.slot_json(slot) or {}
    mtime = renpy.loadsave.slot_mtime(slot) or 0
    number = slot.rpartition("-")[2]

    return {
        "slotName": slot,
        "slotNumber": int(number) if number.isdecimal() else None,
        "isAuto": slot.startswith("auto-"),
        "isQuick": slot.startswith("quick-"),
        "timestamp": mtime,
        "formattedTime": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(mtime)),
        "saveName": metadata.get("_save_name"),
        "currentLabel": get_label(slot),
        "playtime": metadata.get("_game_runtime"),
    }


def list_saves() -> list[dict[str, Any]]:
    """Describe the saves, letting the game run in between."""
    slots = [i for i in remote.run(renpy.loadsave.list_slots) if not i.startswith("_")]
    return [remote.run(lambda slot=slot: describe_slot(slot)) for slot in slots]


def get_details(slot: str) -> dict[str, Any]:
    variables, log = read(slot)
    metadata = renpy.loadsave.slot_json(slot) or {}
    node = get_node(log)

    return {
        "slotInfo": describe_slot(slot),
        "variables": [describe_variable(name, value) for name, value in sorted(variables.items())],
        "currentNode": f"{node.filename}:{node.linenumber}" if node else None,
        "currentLabel": get_label(slot),
        "returnStack": [str(i) for i in log.log[-1].context.return_stack] if log.log else [],
        "rollbackCount": len(log.log),
        "rollbackHistory": [describe_entry(index, entry) for index, entry in enumerate(log.log)],
        "gameVersion": metadata.get("_version"),
        "renpyVersion": metadata.get("_renpy_version"),
    }


def describe_variable(name: str, value: Any) -> dict[str, Any]:
    store, _, name = ("store." + name).rpartition(".")
    return {"name": name, "store": store, "value": format_value(value, 200), "valueType": type(value).__name__}


def describe_entry(index: int, entry: Any) -> dict[str, Any]:
    node = renpy.game.script.namemap.get(entry.context.current)

    return {
        "index": index,
        "isHardCheckpoint": entry.hard_checkpoint,
        "filename": normalize_path(node.filename) if node else None,
        "line": node.linenumber if node else 0,
        "statementText": get_statement_text(node) if node else None,
    }


def compare(slot_a: str, slot_b: str) -> dict[str, Any]:
    (a, log_a), (b, log_b) = read(slot_a), read(slot_b)
    changed = []

    for name in sorted(a.keys() & b.keys()):
        if not is_equal(a[name], b[name]):
            old, new = describe_variable(name, a[name]), describe_variable(name, b[name])
            changed.append({
                "name": old["name"],
                "store": old["store"],
                "oldValue": old["value"],
                "newValue": new["value"],
                "oldType": old["valueType"],
                "newType": new["valueType"],
            })

    positions = [f"{i.filename}:{i.linenumber}" if i else None for i in (get_node(log_a), get_node(log_b))]

    return {
        "slotA": slot_a,
        "slotB": slot_b,
        "addedVariables": [describe_variable(i, b[i]) for i in sorted(b.keys() - a.keys())],
        "removedVariables": [describe_variable(i, a[i]) for i in sorted(a.keys() - b.keys())],
        "changedVariables": changed,
        "positionChanged": positions[0] != positions[1],
        "oldPosition": positions[0],
        "newPosition": positions[1],
    }


def is_equal(a: Any, b: Any, seen: set[tuple[int, int]] | None = None) -> bool:
    """Compare values from two saves, which never share objects."""
    if a is b:
        return True

    if type(a) is not type(b):
        return False

    seen = set() if seen is None else seen

    # Containers can contain themselves.
    if (id(a), id(b)) in seen:
        return True

    seen.add((id(a), id(b)))

    if isinstance(a, (list, tuple)):
        if len(a) != len(b) or not all(is_equal(i, j, seen) for i, j in zip(a, b)):
            return False
    elif isinstance(a, dict):
        if a.keys() != b.keys() or not all(is_equal(a[i], b[i], seen) for i in a):
            return False
    elif isinstance(a, (set, frozenset)) or not hasattr(a, "__dict__"):
        return bool(a == b)

    return is_equal(getattr(a, "__dict__", None), getattr(b, "__dict__", None), seen)
