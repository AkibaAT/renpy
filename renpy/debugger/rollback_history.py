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


"""Shows how variables changed in the rollback log."""

from __future__ import annotations

from typing import Any, Iterator, NamedTuple, TYPE_CHECKING

import renpy
from .formatting import format_value, get_statement_text
from .script_index import get_index, normalize_path

if TYPE_CHECKING:
    from .core import DebuggerCore


class Change(NamedTuple):
    """The texts of a variable's value around a rollback entry."""

    old: str
    new: str


# Maps the stores and names of variables to their changes.
Changes = dict[tuple[str, str], Change]


def show(value: Any) -> str:
    return "(not set)" if value is renpy.rollback.deleted else format_value(value)


def copy_contents(value: Any) -> Any:
    """Copy what rollback restores in a value, if it's known."""
    if isinstance(value, renpy.revertable.MultiRevertable):
        return None

    for kind in (list, dict, set):
        if isinstance(value, kind):
            return kind(value)

    if isinstance(value, renpy.revertable.RevertableObject):
        return dict(vars(value))

    return None


class Walker:
    """Walks back through the log, undoing changes to current values."""

    def __init__(self):
        if renpy.game.log is None or renpy.game.log.current is None:
            raise ValueError("The game hasn't started")

        renpy.game.log.complete()
        self.entries = list(renpy.game.log.log)
        current = renpy.game.log.current.stores
        self.contents: dict[int, Any] = {}
        self.fields: dict[int, dict[str, Any]] = {}
        self.values: dict[tuple[str, str], Any] = {
            (store, name): variables.get(name, renpy.rollback.deleted)
            for store, variables in renpy.python.store_dicts.items()
            for name in variables.ever_been_changed.union(current.get(store, ()))
            if self.is_shown(store, name)
        }

    @staticmethod
    def is_shown(store: str, name: str) -> bool:
        return not name.startswith("_") and "._" not in store

    def show(self, value: Any) -> str:
        return show(self.contents.get(id(value), value))

    def walk(self) -> Iterator[tuple[int, Any, Changes]]:
        """Yield each entry with its changes, the latest first."""
        for index in reversed(range(len(self.entries))):
            yield index, self.entries[index], self.undo(self.entries[index])

    def undo(self, entry: Any) -> Changes:
        """Go back to before an entry, and return its changes."""
        new: dict[tuple[str, str], str] = {}
        changes: Changes = {}

        for store, variables in entry.stores.items():
            for name, value in variables.items():
                if self.is_shown(store, name):
                    new[store, name] = self.show(self.values.get((store, name), renpy.rollback.deleted))
                    self.values[store, name] = value

        owners = {id(value): key for key, value in self.values.items()} if entry.objects else {}

        for value, compressed in reversed(entry.objects):
            if compressed is None or id(value) not in owners:
                continue

            is_container = isinstance(value, (list, dict, set))
            earlier = self.contents if is_container else self.fields
            after = earlier[id(value)] if id(value) in earlier else copy_contents(value)

            if after is None:
                continue

            if isinstance(compressed, renpy.revertable.CompressedList):
                compressed = compressed.decompress(after)

            before = earlier[id(value)] = type(after)(compressed)
            store, name = owners[id(value)]

            if is_container:
                new.setdefault((store, name), show(after))
                continue

            # Fields are compared by identity, like variables.
            for field in {**after, **before}:
                old_value = before.get(field, renpy.rollback.deleted)
                new_value = after.get(field, renpy.rollback.deleted)

                if old_value is not new_value and self.is_shown(store, field):
                    changes[store, f"{name}.{field}"] = Change(show(old_value), show(new_value))

        for key, text in new.items():
            changes[key] = Change(self.show(self.values[key]), text)

        return changes


def describe(index: int, entry: Any, changes: Changes) -> dict[str, Any]:
    node = renpy.game.script.namemap.get(entry.context.current)
    statement = get_statement_text(node) if node else None
    choice = choice_index = None

    if isinstance(node, renpy.ast.Menu) and isinstance(entry.forward, int) and entry.forward < len(node.items):
        choice_index = entry.forward
        choice = node.items[choice_index][0]
        statement = f'menu: "{choice}"'

    variables: dict[str, dict[str, str]] = {}

    for (store, name), change in changes.items():
        variables.setdefault(store, {})[name] = change.new

    return {
        "index": index,
        "identifier": entry.identifier,
        "is_checkpoint": entry.checkpoint,
        "is_hard_checkpoint": entry.hard_checkpoint,
        "is_current": entry is renpy.game.log.current,
        "filename": normalize_path(node.filename) if node else None,
        "line": node.linenumber if node else 0,
        "label": get_index().get_label(node.filename, node.linenumber) if node else None,
        "node_type": type(node).__name__ if node else None,
        "statement_text": statement,
        "menu_choice": choice,
        "menu_choice_index": choice_index,
        "variable_changes": variables,
    }


def get_history(everything: bool = False) -> list[dict[str, Any]]:
    """Describe the checkpoints of the log, or all its entries."""
    history: list[tuple[int, Any, Changes]] = []

    for index, entry, changes in Walker().walk():
        if everything or entry.checkpoint or not history:
            history.append((index, entry, changes))
            continue

        # Shown with the checkpoint that follows.
        later = history[-1][2]

        for key, change in changes.items():
            later[key] = Change(change.old, later[key].new if key in later else change.new)

    return [describe(*i) for i in reversed(history)]


def get_details(index: int) -> dict[str, Any]:
    """Describe an entry, and the variables it starts with."""
    walker = Walker()
    check_index(index, walker.entries)

    for i, entry, changes in walker.walk():
        if i == index:
            break

    variables: dict[str, dict[str, Any]] = {}

    for (store, name), value in walker.values.items():
        if value is not renpy.rollback.deleted:
            variables.setdefault(store, {})[name] = {"value": walker.show(value), "type": type(value).__name__}

    return {**describe(index, entry, changes), "fullVariables": variables}


def find_changes(name: str, store: str = "store") -> list[dict[str, Any]]:
    """Find the entries that changed a variable."""
    changes = [
        {
            "variable": name,
            "store": store,
            "oldValue": changes[store, name].old,
            "newValue": changes[store, name].new,
            "checkpointIndex": index,
        }
        for index, _, changes in Walker().walk()
        if (store, name) in changes
    ]

    return changes[::-1]


def compare(index_a: int, index_b: int) -> dict[str, dict[str, Any]]:
    """Compare the variables that two entries start with."""
    states = []

    for index in (index_a, index_b):
        variables = get_details(index)["fullVariables"]
        states.append({(store, name): i["value"] for store in variables for name, i in variables[store].items()})

    a, b = states

    def get_name(key):
        return ".".join((key[0][6:], key[1])) if key[0] != "store" else key[1]

    return {
        "added": {get_name(i): b[i] for i in b if i not in a},
        "removed": {get_name(i): a[i] for i in a if i not in b},
        "changed": {get_name(i): {"from": a[i], "to": b[i]} for i in a if i in b and a[i] != b[i]},
    }


def get_path() -> list[dict[str, Any]]:
    """Return the labels that the game went through."""
    path: list[dict[str, Any]] = []

    for i in get_history():
        if i["label"] is not None and (not path or path[-1]["label"] != i["label"]):
            path.append({"label": i["label"], "checkpointIndex": i["index"]})

    return path


def check_index(index: int, entries: list[Any]) -> None:
    if not 0 <= index < len(entries):
        raise ValueError(f"Checkpoint {index} not found")


def go_to(debugger: DebuggerCore, index: int) -> None:
    """Roll back to the start of an entry."""
    entries = renpy.game.log.log
    check_index(index, entries)
    count = sum(1 for i in entries[index:] if i.hard_checkpoint)

    # Rolling back only counts hard checkpoints.
    debugger.roll_back(count, greedy=not entries[index].hard_checkpoint)
