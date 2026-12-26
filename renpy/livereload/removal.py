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


"""Forgets definitions that were removed from the script."""

import ast
import re
from collections.abc import Iterable
from typing import Any

import renpy
from renpy.livereload import definitions
from renpy.livereload.edit import NeedsReload, Update


class Removed:
    """What the edited statements no longer define."""

    def __init__(self) -> None:
        # Maps variables to the statements that defined them.
        self.variables: dict[str, Any] = {}

        self.images: set[tuple[str, ...]] = set()
        self.screens: set[tuple[str, str | None]] = set()
        self.styles: set[str] = set()

        # Every statement that no longer runs.
        self.statements: list[Any] = []


def screen_keys(node: Any) -> set[tuple[str, str | None]]:
    """The names and variants that a screen is known by."""

    variant = renpy.python.py_eval(node.screen.variant)

    if variant is None or isinstance(variant, str):
        variant = [variant]

    return {(node.screen.name, i) for i in variant}


def same_definition(old: Any, new: Any) -> bool:
    if isinstance(old, renpy.ast.Screen):
        return screen_keys(old) == screen_keys(new)

    return definitions.defined_name(old) == definitions.defined_name(new)


def find_removed(update: Update) -> Removed:
    """Finds what an update removes. Can raise NeedsReload."""

    rv = Removed()

    for old, new in update.init:
        if old is None:
            continue

        if isinstance(new, renpy.ast.Python):
            for name in lost_names(old, new):
                rv.variables[name] = old

            continue

        if new is not None and same_definition(old, new):
            continue

        definitions.check_statement(None, old)
        rv.statements.append(old)

        match old:
            case renpy.ast.Default() if definitions.keeps_value(old):
                pass
            case renpy.ast.Define() | renpy.ast.Transform() | renpy.ast.Default():
                rv.variables[definitions.variable_name(old)] = old
            case renpy.ast.Python():
                for name in lost_names(old, None):
                    rv.variables[name] = old
            case renpy.ast.Image():
                rv.images.add(old.imgname)
            case renpy.ast.Screen():
                rv.screens |= screen_keys(old)
            case renpy.ast.Style() if isinstance(old.style_name, str):
                rv.styles.add(old.style_name)
            case renpy.ast.TranslateString():
                pass
            case _:
                raise NeedsReload(f"{definitions.describe(old)} was removed")

    if rv.variables or rv.images or rv.screens or rv.styles:
        check_others(rv, update)

    return rv


def lost_names(old: Any, new: Any) -> set[str]:
    """The variables that a Python statement no longer defines."""

    kept = {ast.dump(i) for i in definitions.python_body(new.code.source)} if new is not None else set()
    gone = [i for i in definitions.python_body(old.code.source) if ast.dump(i) not in kept]
    names = definitions.python_names(gone, check=False)

    if new is not None:
        names -= definitions.python_names(definitions.python_body(new.code.source), check=False) - {"*"}

    if "*" in names:
        raise NeedsReload(f"{definitions.describe(old)} no longer does something")

    prefix = (old.store + ".").removeprefix("store.")
    return {prefix + i for i in names}


def check_others(removed: Removed, update: Update) -> None:
    """Raises NeedsReload if something else defines what was removed."""

    added = {id(new) for _old, new in update.init if new is not None}
    gone = {id(i) for i in removed.statements}
    variables = dict(removed.variables)

    pattern = re.compile(r"\b(" + "|".join(re.escape(i.rpartition(".")[2]) for i in variables) + r")\b")

    for n in definitions.ordered_init():
        if id(n) in gone:
            continue

        match n:
            case renpy.ast.Image() if n.imgname in removed.images:
                other = " ".join(n.imgname)
            case renpy.ast.Screen() if removed.screens and not removed.screens.isdisjoint(screen_keys(n)):
                other = n.screen.name
            case renpy.ast.Define() | renpy.ast.Transform() | renpy.ast.Default():
                other = definitions.variable_name(n)

                if other not in variables:
                    continue
            case renpy.ast.Python() | renpy.ast.EarlyPython():
                if not variables or not pattern.search(n.code.source):
                    continue

                other = next((i for i in variables if defines(n, i)), None)

                if other is None:
                    continue
            case _:
                continue

        if id(n) not in added:
            raise NeedsReload(f"{other} is also defined by {definitions.describe(n)}")

        # Defaults only have a value once the game starts.
        if isinstance(n, renpy.ast.Default) and not isinstance(removed.variables.get(other), renpy.ast.Default):
            continue

        # The edit defines this again.
        removed.variables.pop(other, None)
        removed.images -= {getattr(n, "imgname", ())}

        if isinstance(n, renpy.ast.Screen):
            removed.screens -= screen_keys(n)

    for name in removed.variables:
        store, _, var = name.rpartition(".")

        if hasattr(renpy.minstore, var) or (not store and hasattr(renpy.defaultstore, var)):
            raise NeedsReload(f"{name} is part of Ren'Py")

        if store + "." + var in renpy.python.store_dicts:
            raise NeedsReload(f"{name} is also a store")


def outside_functions(node: ast.AST) -> Iterable[ast.AST]:
    """The parts of a statement that can set store variables."""

    yield node

    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
        if not any(isinstance(i, ast.Global) for i in ast.walk(node)):
            return

    elif isinstance(node, ast.ClassDef):
        return

    for i in ast.iter_child_nodes(node):
        yield from outside_functions(i)


def defines(node: Any, name: str) -> bool:
    """True if a Python statement can define a variable."""

    prefix = (node.store + ".").removeprefix("store.")
    names = {name, name.removeprefix(prefix)}

    for statement in definitions.python_body(node.code.source):
        for i in outside_functions(statement):
            match i:
                case ast.FunctionDef() | ast.ClassDef():
                    found = i.name
                case ast.Name(ctx=ast.Store()) | ast.Attribute(ctx=ast.Store()):
                    found = ast.unparse(i)
                case ast.alias():
                    found = i.asname or i.name.partition(".")[0]
                case _:
                    continue

            if found.removeprefix("store.") in names:
                return True

    return False


def remove(removed: Removed, changes: Any) -> None:
    """Undoes what the removed statements did."""

    from renpy.display import image, screen

    for n in removed.statements:
        for statements in (
            renpy.ast.define_statements,
            renpy.ast.default_statements,
        ):
            definitions.replace(statements, n, None)

        if isinstance(n, renpy.ast.TranslateString):
            renpy.game.script.translator.strings[n.language].translations.pop(n.old, None)
            changes.strings.add(n.language)

        if isinstance(n, renpy.ast.Style):
            remove_style(n, changes)

    for name in removed.variables:
        remove_variable(name)

    for name in removed.images:
        if name in image.images:
            del image.images[name]
            del image.image_attributes[name[0]][name[1:]]
            image.image_names.remove(" ".join(name))

            if not image.image_attributes[name[0]]:
                del image.image_attributes[name[0]]

        changes.images.add(name)

    if removed.images:
        # Images can be files with the same name.
        renpy.store._scan_images_directory()

    for name, variant in removed.screens:
        if any(
            isinstance(entry.displayable, screen.ScreenDisplayable) and entry.displayable.screen_name[0] == name
            for _context, entry in definitions.displayables()
        ):
            raise NeedsReload(f"the screen {name} was removed while it's shown")

        screen.screens.pop((name, variant), None)
        screen.screens_by_name[name].pop(variant, None)
        definitions.forget_screen(name)


def remove_variable(name: str) -> None:
    store, _, var = ("store." + name).rpartition(".")
    sd = renpy.python.store_dicts[store]

    # The game keeps variables that it has changed.
    if var in sd.ever_been_changed:
        return

    sd.pop(var, None)

    backup = renpy.python.clean_store_backup

    if store in backup.store:
        backup.store[store].pop(var, None)
        backup.old[store].pop(var, None)


def remove_style(node: Any, changes: Any) -> None:
    name = node.style_name

    if any(i is node for i in renpy.translation.deferred_styles):
        definitions.replace(renpy.translation.deferred_styles, node, None)
        changes.styles.add(name)
    else:
        changes.initial_styles.add(name)

    left = [i for i in definitions.ordered_init() if isinstance(i, renpy.ast.Style) and i.style_name == name]

    # Using a style that doesn't exist is an error.
    if not left and definitions.find_users({name}, set()):
        raise NeedsReload(f"the style {name} was removed while it's used")
