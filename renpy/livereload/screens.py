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

import copy
import dataclasses
from typing import TYPE_CHECKING, Any

import renpy

if TYPE_CHECKING:
    from renpy.sl2.slast import SLScreen

type State = list[tuple[Any, dict[str, Any]]]


@dataclasses.dataclass
class Loaded:
    """
    A screen that was analyzed, and how it was loaded.
    """

    screen: "SLScreen"
    state: State

    def restore(self) -> None:
        for i, fields in self.state:
            i.__dict__.clear()
            i.__dict__.update({k: copy.copy(v) if isinstance(v, (list, dict, set)) else v for k, v in fields.items()})

        # Preparing a screen starts before its analysis.
        self.screen.prepared = False


# Pre-analysis snapshots of screens analyzed during the current live-reload run.
loaded: dict[int, Loaded] = {}


def parts(screen: "SLScreen"):
    """
    The screen, and everything inside it that analysis changes.
    """

    worklist: list[Any] = [screen]
    seen: set[int] = set()

    while worklist:
        n = worklist.pop()
        if id(n) in seen:
            continue
        seen.add(id(n))
        yield n

        worklist.extend(getattr(n, "children", None) or ())
        worklist.extend(getattr(n, "statements", None) or ())
        worklist.extend(getattr(n, "blocks", None) or ())
        worklist.extend(i for _condition, i in (getattr(n, "entries", None) or ()))
        worklist.extend(i for _chance, i in (getattr(n, "choices", None) or ()))

        handlers = getattr(n, "handlers", None)
        if isinstance(handlers, dict):
            worklist.extend(handlers.values())

        for i in (getattr(n, "block", None), getattr(n, "atl_transform", None)):
            if i is not None:
                worklist.append(i)


def remember(screen: "SLScreen", changed) -> None:
    """
    Records what analyzing a screen is about to change.
    """

    if not renpy.livereload.active():
        return

    if id(screen) not in loaded:
        state = [
            (i, {k: copy.copy(v) if isinstance(v, (list, dict, set)) else v for k, v in i.__dict__.items()})
            for i in changed
        ]
        loaded[id(screen)] = Loaded(screen, state)


def reset(screen: "SLScreen") -> None:
    """
    Forgets the analysis of a screen.
    """

    version = screen.version

    if (entry := loaded.pop(id(screen), None)) is not None:
        entry.restore()
    else:
        screen.const_ast = screen.not_const_ast = None  # type: ignore
        screen.prepared = False

    # Caches from the last version aren't used.
    screen.version = version


def forget() -> None:
    """
    Forgets the pre-analysis snapshots of every screen.
    """

    loaded.clear()
