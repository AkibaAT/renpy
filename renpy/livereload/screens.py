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


"""Keeps the analysis of screens, or returns them to how they were loaded."""

import dataclasses
from collections.abc import Iterable
from typing import TYPE_CHECKING, Any

import renpy

if TYPE_CHECKING:
    from renpy.pyanalysis import Analysis
    from renpy.sl2.slast import SLScreen

# These outlive a reload, as they're in renpy.session.
LOADED = "_live_reload_screens"
BEFORE = "_live_reload_screens_before"

type State = list[tuple[Any, dict[str, Any]]]


@dataclasses.dataclass
class Loaded:
    """A screen that was analyzed, and how it was loaded."""

    screen: "SLScreen"
    state: State

    names: list[set[str]] | None = None
    "The constant names it was analyzed with, once that's done."

    used: set[str] = dataclasses.field(default_factory=set)
    "The names of this screen, and all those it uses."

    def restore(self) -> None:
        for i, fields in self.state:
            i.__dict__.clear()
            i.__dict__.update(fields)

        # Preparing a screen starts before its analysis.
        self.screen.prepared = False


@dataclasses.dataclass
class Before:
    """What the analysis of screens depended on before a reload."""

    screens: dict[str, list[Any]]
    names: list[set[str]]


def constant_names() -> list[set[str]]:
    """The sets that analysis starts from."""

    p = renpy.pyanalysis
    return [p.constants, p.not_constants, p.always_constants, p.local_constants, p.pure_functions]


def defined_screens() -> dict[str, list[Any]]:
    """The definitions of each screen, with the used variant first."""

    screen = renpy.display.screen

    return {
        name: [(s := screen.get_screen_variant(name)) and s.ast, *[(k, s.ast) for k, s in variants.items()]]
        for name, variants in screen.screens_by_name.items()
    }


def used_screens(screen: "SLScreen") -> set[str]:
    """The names of a screen, and of every screen it uses."""

    rv: set[str] = set()
    worklist = [screen]

    while worklist:
        n = worklist.pop()
        rv.add(n.name)

        names: set[str] = set()
        n.used_screens(names.add)

        for i in names - rv:
            rv.add(i)

            if (s := renpy.display.screen.get_screen_variant(i)) is not None and s.ast is not None:
                worklist.append(s.ast)

    return rv


def parts(screen: "SLScreen") -> Iterable[Any]:
    """The screen, and everything inside it that analysis changes."""

    worklist: list[Any] = [screen]

    while worklist:
        n = worklist.pop()
        yield n

        worklist.extend(getattr(n, "children", ()))
        worklist.extend(i for _condition, i in getattr(n, "entries", ()))

        for i in (getattr(n, "block", None), getattr(n, "atl_transform", None)):
            if i is not None:
                worklist.append(i)


def remember(screen: "SLScreen", changed: Iterable[Any]) -> None:
    """Records what analyzing a screen is about to change."""

    if not renpy.game.script.keep_scripts:
        return

    loaded: dict[int, Loaded] = renpy.session.setdefault(LOADED, {})

    if id(screen) not in loaded:
        loaded[id(screen)] = Loaded(screen, [(i, dict(i.__dict__)) for i in changed])


def analyzed(screen: "SLScreen") -> None:
    """Records what the analysis of a screen depended on."""

    if (loaded := renpy.session.get(LOADED, {}).get(id(screen))) is not None:
        loaded.names = [set(i) for i in constant_names()]
        loaded.used = used_screens(screen)


def loaded_fields(screen: "SLScreen") -> list[dict[str, Any]]:
    """The fields that reset gives an analyzed screen."""

    loaded = renpy.session.get(LOADED, {}).get(id(screen))
    return [] if loaded is None else [fields for _part, fields in loaded.state]


def reset(screen: "SLScreen") -> None:
    """Forgets the analysis of a screen that's being shown."""

    version = screen.version

    if (loaded := renpy.session.get(LOADED, {}).pop(id(screen), None)) is not None:
        loaded.restore()
    else:
        screen.const_ast = screen.not_const_ast = None  # type: ignore
        screen.prepared = False

    # Caches from the last version aren't used.
    screen.version = version


def before_reload() -> None:
    """Offers the analysis of screens to the reload."""

    if not renpy.livereload.active():
        forget()
        return

    # A reload that stopped early never used the last one.
    if BEFORE not in renpy.session:
        renpy.session[BEFORE] = Before(defined_screens(), constant_names())

    for loaded in renpy.session.get(LOADED, {}).values():
        loaded.screen.prepared = False


def forget() -> None:
    """Forgets the analysis of every screen."""

    renpy.session.pop(BEFORE, None)

    for loaded in renpy.session.pop(LOADED, {}).values():
        loaded.restore()


def after_reload() -> None:
    """Keeps the analysis from before a reload if it's still right."""

    if (before := renpy.session.pop(BEFORE, None)) is None:
        return

    names = constant_names()
    bases = {id(old): new for old, new in zip(before.names, names)}

    screens = defined_screens()
    same = {k for k, v in screens.items() if before.screens.get(k) == v}

    analyzed_screens = renpy.session.get(LOADED, {})

    for key, loaded in list(analyzed_screens.items()):
        if loaded.names == names and loaded.used <= same:
            for ast in (loaded.screen.const_ast, loaded.screen.not_const_ast):
                rebase(ast.analysis, bases)
        else:
            del analyzed_screens[key]
            loaded.restore()


def rebase(analysis: "Analysis", bases: dict[int, set[str]]) -> None:
    """Makes an analysis use the sets of the running game."""

    for i in (analysis.not_constant, analysis.local_constant, analysis.global_constant, analysis.pure_functions):
        i.base = bases.get(id(i.base), i.base)

    for child in analysis.children.values():
        rebase(child, bases)
