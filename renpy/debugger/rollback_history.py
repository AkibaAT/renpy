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

from typing import TYPE_CHECKING, Any, NamedTuple

import renpy

from .formatting import format_value, get_statement_text
from .script_index import get_index, normalize_path

if TYPE_CHECKING:
    from .core import DebuggerCore


class Change(NamedTuple):
    """
    The texts of a variable's value around a rollback entry.
    """

    old: str
    new: str


# Maps the stores and names of variables to their changes.
type Changes = dict[tuple[str, str], Change]


def show(value) -> str:
    return "(not set)" if value is renpy.rollback.deleted else format_value(value)


def copy_contents(value):
    """
    Copies what rollback restores in a value, if it's known.
    """

    if isinstance(value, renpy.revertable.MultiRevertable):
        return None

    for kind in (list, dict, set):
        if isinstance(value, kind):
            return kind(value)

    if isinstance(value, renpy.revertable.RevertableObject):
        return dict(vars(value))

    return None


class Walker:
    """
    Walks back through the log, undoing changes to current values.
    """

    def __init__(self, target: tuple[str, str] | None = None):
        if renpy.game.log is None or renpy.game.log.current is None:
            raise ValueError("The game hasn't started")

        self._target_root = (target[0], target[1].split(".", 1)[0]) if target is not None else None

        log = renpy.game.log
        self.entries = list(log.log)
        current_entry = log.current
        if current_entry is not None and (not self.entries or self.entries[-1] is not current_entry):
            self.entries.append(current_entry)

        # Read pending store and object changes without calling log.complete() or mutating rollback state.
        current = dict(current_entry.stores)
        if self._target_root is not None:
            t_store = self._target_root[0]
            sd = renpy.python.store_dicts.get(t_store)
            if sd is not None:
                delta = sd.get_changes(False, current_entry.stores.get(t_store, None))
                if delta:
                    current[t_store] = delta[0]
        else:
            for name, sd in renpy.python.store_dicts.items():
                delta = sd.get_changes(False, current_entry.stores.get(name, None))
                if delta:
                    current[name] = delta[0]
        self._current_stores = current
        self._current_entry = current_entry

        current_objects = list(current_entry.objects)
        if getattr(log, "mutated", None):
            current_objects = []
            for v in list(log.mutated.values()):
                if v is None:
                    continue
                ref, clean = v
                obj = ref()
                if obj is None:
                    continue
                current_objects.append((obj, obj._compress(clean)))
        self._current_objects = current_objects

        self.contents: dict[int, Any] = {}
        self.fields: dict[int, dict[str, Any]] = {}
        if self._target_root is not None:
            t_store, t_name = self._target_root
            variables = renpy.python.store_dicts.get(t_store)
            if (
                variables is not None
                and self.is_shown(t_store, t_name)
                and (
                    t_name in variables
                    or t_name in variables.ever_been_changed
                    or t_name in current.get(t_store, ())
                )
            ):
                self.values = {(t_store, t_name): variables.get(t_name, renpy.rollback.deleted)}
            else:
                self.values = {}
        else:
            self.values = {
                (store, name): variables.get(name, renpy.rollback.deleted)
                for store, variables in renpy.python.store_dicts.items()
                for name in variables.ever_been_changed.union(current.get(store, ()))
                if self.is_shown(store, name)
            }

    @staticmethod
    def is_shown(store: str, name: str) -> bool:
        return not name.startswith("_") and "._" not in store

    def _materialize(self, value, depth: int = 0, seen: set[int] | None = None):
        if depth > 4:
            return value
        current = self.contents.get(id(value), value)
        if not isinstance(current, (list, dict, set, tuple)):
            return current
        if seen is None:
            seen = set()
        obj_id = id(value)
        if obj_id in seen:
            return current
        seen.add(obj_id)
        try:
            if isinstance(current, list):
                return [self._materialize(v, depth + 1, seen) for v in current]
            if isinstance(current, dict):
                return {k: self._materialize(v, depth + 1, seen) for k, v in current.items()}
            if isinstance(current, tuple):
                return tuple(self._materialize(v, depth + 1, seen) for v in current)
            return current
        finally:
            seen.discard(obj_id)

    def show(self, value) -> str:
        return show(self._materialize(value))

    def walk(self):
        """
        Yields each entry with its changes, the latest first.
        """

        for index in reversed(range(len(self.entries))):
            yield index, self.entries[index], self.undo(self.entries[index])

    def _undo_stores(self, entry, new: dict[tuple[str, str], str]) -> None:
        stores = self._current_stores if entry is self._current_entry else entry.stores
        if self._target_root is not None:
            t_store, t_name = self._target_root
            variables = stores.get(t_store)
            if variables is not None and t_name in variables and self.is_shown(t_store, t_name):
                new[t_store, t_name] = self.show(self.values.get((t_store, t_name), renpy.rollback.deleted))
                self.values[t_store, t_name] = variables[t_name]
            return

        for store, variables in stores.items():
            for name, value in variables.items():
                if self.is_shown(store, name):
                    new[store, name] = self.show(self.values.get((store, name), renpy.rollback.deleted))
                    self.values[store, name] = value

    def _collect_owners(self) -> dict[int, list[tuple[str, str]]]:
        """
        Maps object IDs (including nested containers and RevertableObjects) to
        the owning (store, display_path) entries so nested mutations are not dropped.
        """

        owners: dict[int, list[tuple[str, str]]] = {}

        def visit(obj, owner: tuple[str, str], depth: int, seen: set[int]) -> None:
            if depth > 4:
                return
            obj_id = id(obj)
            if obj_id in seen:
                return
            seen.add(obj_id)

            current = self.contents.get(obj_id, obj)
            if isinstance(current, (list, dict, set)):
                owners.setdefault(obj_id, []).append(owner)
                children = current.values() if isinstance(current, dict) else current
                for child in children:
                    visit(child, owner, depth + 1, seen)
            elif isinstance(obj, renpy.revertable.RevertableObject):
                owners.setdefault(obj_id, []).append(owner)
                attrs = self.fields.get(obj_id)
                if attrs is None:
                    attrs = vars(obj)
                store, path = owner
                for field, child in attrs.items():
                    if self.is_shown(store, field):
                        visit(child, (store, f"{path}.{field}"), depth + 1, seen)

        for key, value in self.values.items():
            visit(value, key, 0, set())

        return owners

    def _undo_object(
        self,
        value,
        compressed,
        owner_list: list[tuple[str, str]],
        new: dict[tuple[str, str], str],
        changes: Changes,
    ) -> None:
        is_container = isinstance(value, (list, dict, set))
        earlier = self.contents if is_container else self.fields
        after = earlier[id(value)] if id(value) in earlier else copy_contents(value)

        if after is None:
            return

        if isinstance(compressed, renpy.revertable.CompressedList):
            compressed = compressed.decompress(after)

        if is_container:
            for owner in owner_list:
                if owner in self.values:
                    new.setdefault(owner, self.show(self.values[owner]))
                else:
                    new.setdefault(owner, self.show(value))

        before = earlier[id(value)] = type(after)(compressed)

        if is_container:
            for owner in owner_list:
                if owner not in self.values:
                    changes[owner] = Change(self.show(value), new[owner])
            return

        # Fields are compared by identity, like variables.
        diff = [
            (field, self.show(before.get(field, renpy.rollback.deleted)), self.show(after.get(field, renpy.rollback.deleted)))
            for field in {**after, **before}
            if before.get(field, renpy.rollback.deleted) is not after.get(field, renpy.rollback.deleted)
        ]

        for store, name in owner_list:
            for field, old_text, new_text in diff:
                if self.is_shown(store, field):
                    changes[store, f"{name}.{field}"] = Change(old_text, new_text)

    def undo(self, entry) -> Changes:
        """
        Goes back to before an entry and returns its changes.
        """

        new: dict[tuple[str, str], str] = {}
        changes: Changes = {}

        self._undo_stores(entry, new)

        objects = self._current_objects if entry is self._current_entry else entry.objects
        has_objects = any(compressed is not None for _value, compressed in objects)
        owners = self._collect_owners() if has_objects else {}

        for value, compressed in reversed(objects):
            if compressed is not None and id(value) in owners:
                self._undo_object(value, compressed, owners[id(value)], new, changes)

        for key, text in new.items():
            if key in self.values:
                changes[key] = Change(self.show(self.values[key]), text)

        return changes


def describe(index: int, entry, changes: Changes):
    node = renpy.game.script.namemap.get(entry.context.current) if entry.context is not None else None
    statement = get_statement_text(node) if node else None
    choice = choice_index = None

    if isinstance(node, renpy.ast.Menu) and type(entry.forward) is int and 0 <= entry.forward < len(node.items):
        choice_index = entry.forward
        choice = node.items[choice_index][0]
        statement = f'menu: "{choice}"'

    variables: dict[str, dict[str, str]] = {}

    for (store, name), change in changes.items():
        variables.setdefault(store, {})[name] = change.new

    return {
        "index": index,
        "identifier": entry.identifier,
        "isCheckpoint": entry.checkpoint,
        "isHardCheckpoint": entry.hard_checkpoint,
        "isCurrent": renpy.game.log is not None and entry is renpy.game.log.current,
        "filename": normalize_path(node.filename) if node else None,
        "line": node.linenumber if node else 0,
        "label": get_index().get_label(node.filename, node.linenumber) if node else None,
        "nodeType": type(node).__name__ if node else None,
        "statementText": statement,
        "menuChoice": choice,
        "menuChoiceIndex": choice_index,
        "variableChanges": variables,
    }


def get_history(everything: bool = False):
    """
    Describes the checkpoints of the log, or all its entries.
    """

    history: list[tuple[int, Any, Changes]] = []

    for index, entry, changes in Walker().walk():
        if everything or entry.checkpoint or not history:
            history.append((index, entry, changes))
            continue

        # Shown with the checkpoint that follows.
        later = history[-1][2]

        for key, change in changes.items():
            new_text = later[key].new if key in later else change.new
            if change.old == new_text:
                later.pop(key, None)
            else:
                later[key] = Change(change.old, new_text)

    return [describe(*i) for i in reversed(history)]


def find_changes(name: str, store: str = "store"):
    """
    Finds the entries that changed a variable.
    """

    if store != "store" and not store.startswith("store."):
        store = "store." + store

    changes = [
        {
            "variable": name,
            "store": store,
            "oldValue": changes[store, name].old,
            "newValue": changes[store, name].new,
            "checkpointIndex": index,
        }
        for index, _, changes in Walker(target=(store, name)).walk()
        if (store, name) in changes
    ]

    return changes[::-1]


def check_index(index: int, entries) -> None:
    if not 0 <= index < len(entries):
        raise ValueError(f"Checkpoint {index} not found")


def go_to(debugger: "DebuggerCore", index: int) -> None:
    """
    Rolls back to the start of an entry.
    """

    if renpy.game.log is None:
        raise ValueError("The game hasn't started")

    log = renpy.game.log
    entries = list(log.log)
    current_entry = log.current
    if current_entry is not None and (not entries or entries[-1] is not current_entry):
        entries.append(current_entry)

    check_index(index, entries)
    target = entries[index]
    if target is current_entry and target not in log.log:
        return

    debugger.roll_back(0, entry=target)
