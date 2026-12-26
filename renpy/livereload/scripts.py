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


"""Keeps the statements of running scripts over full reloads."""

import bisect
import dataclasses
import hashlib
import io
import os
import pickle
import sys
from typing import Any

import renpy
from renpy.astsupport import PyExpr

# These outlive a reload, as they're in renpy.session.
KEPT = "_live_reload_scripts"
PREVIOUS = "_live_reload_previous_scripts"
EDITED = "_live_reload_edited_scripts"

# Scripts containing these can change any statement.
STATEMENT_ACCESS = ("renpy.ast", "game.script")

type Key = tuple[str, str, str]
type Stamp = tuple[tuple[int, int, int, int] | None, ...]


@dataclasses.dataclass
class Fields:
    """Fields that running the game can change, as they were loaded."""

    places: list[tuple[Any, str, int]]
    "Each statement, the name of its field, and its line."

    values: bytes
    shared: list[Any]

    lines: list[int]
    "The line of each shared object that has one."

    @classmethod
    def of(cls, statements: list[Any]) -> "Fields | None":
        places = []

        for n in statements:
            if isinstance(n, renpy.ast.UserStatement):
                places.append((n, "parsed", n.linenumber))
            elif isinstance(n, renpy.ast.Screen) and uses_store(n.screen):
                places.append((n, "screen", n.linenumber))

        if not places:
            return None

        values, shared = dump_values([getattr(n, field) for n, field, _line in places])
        return cls(places, values, shared, [getattr(i, "linenumber", 0) for i in shared])

    def move_shared(self) -> None:
        """Moves shared objects to the lines of their statements."""

        moves = sorted((line, n.linenumber - line) for n, _field, line in self.places)

        if not any(delta for _line, delta in moves):
            return

        starts = [line for line, _delta in moves]

        for i, line in zip(self.shared, self.lines):
            if not isinstance(i, (PyExpr, renpy.ast.PyCode)):
                continue

            line += moves[max(bisect.bisect_right(starts, line) - 1, 0)][1]

            if i.linenumber != line:
                renpy.livereload.edit.shift_value(i, line - i.linenumber, set())

    def reset(self, removed: set[int]) -> None:
        """Restores the fields of statements that weren't removed."""

        self.move_shared()
        seen = {id(i) for i in self.shared}

        for (n, field, line), value in zip(self.places, load_values(self.values, self.shared)):
            if id(n) in removed:
                continue

            if n.linenumber != line:
                value = renpy.livereload.edit.shift_value(value, n.linenumber - line, seen)

            setattr(n, field, value)


class KeptScript:
    """A loaded script, and its state before the game ran."""

    def __init__(
        self,
        filenames: list[str],
        stamp: Stamp,
        loaded: "renpy.script.LoadedStatements",
        data: dict[str, Any],
        digest: bytes,
        rpyfn: str,
        source: bytes | None,
    ):
        self.filenames = filenames
        self.stamp = stamp
        self.loaded = loaded
        self.digest = digest
        self.rpyfn = rpyfn
        self.source = source

        # This is None until it's been checked.
        self.changes_statements: bool | None = None

        self.key: str = data["key"]
        self.deferred_parse_errors = {k: list(v) for k, v in (data.get("deferred_parse_errors") or {}).items()}

        # The fields that were loaded, then those from each edit.
        self.fields = [i for i in [Fields.of(loaded.all_stmts)] if i is not None]

        # Statements that edits removed.
        self.removed: list[Any] = []

        # True if statements were replaced since the last load.
        self.is_edited = False

        # True if the .rpyc is older than the statements.
        self.is_stale = False

    def is_current(self) -> bool:
        return self.stamp == stamp(self.filenames)

    def replace(self, old: list[Any], new: list[Any]) -> None:
        """Called with the statements an edit replaces, before they run."""

        self.is_edited = self.is_stale = True
        self.changes_statements = None
        self.removed.extend(old)

        if (fields := Fields.of(new)) is not None:
            self.fields.append(fields)

    def follow_edits(self, stmts: list[Any], text: str) -> bool:
        """Takes the edited statements, if they still match the file."""

        # The lines of these errors don't follow edits.
        if self.deferred_parse_errors:
            return False

        self.stamp = stamp(self.filenames)

        with open(self.rpyfn, "rb") as f:
            source = f.read()

        if renpy.livereload.edit.decode(source) != text or not self.is_current():
            return False

        self.source = source
        self.digest = hashlib.md5(source + renpy.script.RPYC_MAGIC).digest()
        self.loaded = renpy.script.LoadedStatements(stmts)
        self.loaded.index_names()
        self.is_edited = False

        return True

    def reset(self) -> None:
        """Returns the statements to how they were loaded."""

        removed = {id(i) for i in self.removed}

        for i in self.fields:
            i.reset(removed)

        for n in self.loaded.analyzed:
            n.atl.forget_analysis()

        # Translations are chained to statements in other files.
        if self.loaded.has_translations:
            renpy.ast.chain_block(self.loaded.stmts, None)


def uses_store(screen: Any) -> bool:
    """True if a screen has displayables that the game defines."""

    worklist = [screen]

    while worklist:
        n = worklist.pop()

        if isinstance(n, renpy.sl2.slast.SLDisplayable):
            if not str(getattr(n.displayable, "__module__", "")).startswith("renpy."):
                return True

        worklist.extend(getattr(n, "children", ()))
        worklist.extend(i for _condition, i in getattr(n, "entries", ()))

        if getattr(n, "block", None) is not None:
            worklist.append(n.block)

    return False


# The objects that load_values refers to by number.
shared_objects: list[Any] = []


def shared_object(index: int) -> Any:
    return shared_objects[index]


class ValuePickler(pickle.Pickler):
    """Pickles values, but not the statements and code they contain."""

    SHARED = (renpy.ast.Node, renpy.ast.PyCode, renpy.lexer.SubParse, PyExpr)

    def __init__(self, f: io.BytesIO):
        super().__init__(f, pickle.HIGHEST_PROTOCOL)
        self.shared: list[Any] = []

    def reducer_override(self, obj: Any) -> Any:
        if not isinstance(obj, self.SHARED):
            return NotImplemented

        self.shared.append(obj)
        return shared_object, (len(self.shared) - 1,)


def dump_values(values: list[Any]) -> tuple[bytes, list[Any]]:
    f = io.BytesIO()
    pickler = ValuePickler(f)
    pickler.dump(values)
    return f.getvalue(), pickler.shared


def load_values(data: bytes, shared: list[Any]) -> list[Any]:
    global shared_objects

    shared_objects = shared

    try:
        return pickle.loads(data)
    finally:
        shared_objects = []


def stamp(filenames: list[str]) -> Stamp:
    """What changes when any of the files do."""

    rv: list[tuple[int, int, int, int] | None] = []

    for fn in filenames:
        try:
            st = os.stat(fn)
            rv.append((st.st_mtime_ns, st.st_ctime_ns, st.st_size, st.st_ino))
        except OSError:
            rv.append(None)

    return tuple(rv)


def wanted() -> bool:
    """True if the scripts being loaded can be loaded again."""

    if renpy.autoreload:
        return renpy.livereload.active()

    if renpy.mobile or renpy.emscripten or renpy.macapp:
        return False

    args = renpy.game.args
    return args.command == "run" and not args.compile and not renpy.loader.loadable("script_version.txt")


def changes_statements(script: KeptScript) -> bool:
    """True if Python in a script can change other statements."""

    if not script.is_current():
        return any(mentions_statements(i) for i in script.filenames[:-1])

    if script.changes_statements is None:
        sources = [n.code.source for n in script.loaded.all_stmts if getattr(n, "code", None) is not None]
        script.changes_statements = any(i in source for source in sources for i in STATEMENT_ACCESS)

    return script.changes_statements


def mentions_statements(filename: str) -> bool:
    """True if a file can be Python that changes statements."""

    try:
        with open(filename, encoding="utf-8", errors="replace") as f:
            source = f.read()
    except OSError:
        return False

    return any(i in source for i in STATEMENT_ACCESS)


def modules() -> list[str]:
    """The files of Python modules that the game imported."""

    gamedir = os.path.join(renpy.config.gamedir, "")
    files = [getattr(i, "__file__", None) for i in list(sys.modules.values())]
    return [i for i in files if isinstance(i, str) and i.startswith(gamedir) and i.endswith(".py")]


def keep(key: Key, script: KeptScript) -> None:
    renpy.session.setdefault(KEPT, {})[key] = script


def replace(fn: str, old: list[Any], new: list[Any]) -> None:
    """Called when an edit replaces statements in a file."""

    for i in renpy.session.get(KEPT, {}).values():
        if i.rpyfn.replace("\\", "/") == fn:
            i.replace(old, new)


def wrote_compiled(fn: str) -> None:
    """Called when a file's .rpyc matches its statements again."""

    for i in renpy.session.get(KEPT, {}).values():
        if i.rpyfn.replace("\\", "/") != fn:
            continue

        i.is_stale = False

        if (current := stamp(i.filenames))[:-1] == i.stamp[:-1]:
            i.stamp = current


def was_edited(fn: str) -> bool:
    """True if a file's .rpyc is older than what ran before the reload."""
    return fn.replace("\\", "/") in renpy.session.get(EDITED, {})


def name_edited(fn: str, stmts: list[Any]) -> None:
    """Gives parsed statements the names from before the reload."""

    running, text = renpy.session[EDITED][fn.replace("\\", "/")]

    if renpy.livereload.edit.read_source(fn) == text:
        renpy.livereload.compiled.copy_names(renpy.script.collapse_stmts(running), stmts)
    else:
        renpy.game.script.merge_names(running, stmts, set())


def forget_edited(fn: str) -> None:
    """Called once a file's .rpyc has the names of its statements."""
    renpy.session.get(EDITED, {}).pop(fn.replace("\\", "/"), None)


def take(key: Key) -> KeptScript | None:
    """The kept script, if its files haven't changed."""

    script = renpy.session.get(PREVIOUS, {}).pop(key, None)

    if script is None or not script.is_current():
        return None

    try:
        script.reset()
    except Exception:
        renpy.livereload.log("reading %s again, as it couldn't be reset.", key[2])
        renpy.display.log.exception()
        return None

    keep(key, script)

    if script.is_stale:
        fn = script.rpyfn.replace("\\", "/")
        renpy.livereload.edit.stale_files.add(fn)
        forget_edited(fn)

    return script


def follow_edits(kept: dict[Key, KeptScript]) -> None:
    """Prepares scripts with live edits to be loaded again."""

    script = renpy.game.script
    edited = renpy.session.setdefault(EDITED, {})

    for fn in renpy.livereload.edit.stale_files:
        text = renpy.livereload.edit.running_source(fn)
        edited[fn] = script.file_stmts[renpy.lexer.elide_filename(fn)], text

    for v in kept.values():
        fn = v.rpyfn.replace("\\", "/")

        # Files that don't match their statements are read again.
        if v.is_edited and not v.follow_edits(
            script.file_stmts[renpy.lexer.elide_filename(fn)], renpy.livereload.edit.sources[fn]
        ):
            v.stamp = ()


def before_reload() -> None:
    """Offers the running scripts to the reload."""

    kept = renpy.session.pop(KEPT, {})
    previous = renpy.session.pop(PREVIOUS, {})

    if not renpy.livereload.active():
        renpy.session.pop(EDITED, None)
        return

    follow_edits(kept)

    # Scripts are left over when loading ends with an error.
    kept = {k: v for k, v in previous.items() if k not in kept and v.is_current()} | kept

    changing = [fn for (_, dir, fn), v in kept.items() if dir != renpy.config.commondir and changes_statements(v)]
    changing += [i for i in modules() if mentions_statements(i)]

    if changing:
        renpy.livereload.log("reading every script, as %s can change statements.", changing[0])
        return

    renpy.session[PREVIOUS] = kept

    # Script.__del__ clears the statements that remain.
    renpy.game.script.namemap = {}
