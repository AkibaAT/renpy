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

import os
import sys
import time
from collections.abc import Callable

import renpy
from renpy.livereload.edit import EditError, NeedsReload, Update

failed_files: set[str] = set()
ERROR_SCREEN = "_live_reload_errors"
errors: list[str] = []
last_update: float = 0.0
handling_error: bool = False
IDLE_TIME = 0.5
SHOWN_TIME = 0.25
deferred: list[Callable[[], object]] = []
idle_start: float | None = None

SAVED_GAME = "_live_reload_saved_game"


def available() -> bool:
    return bool(renpy.config.developer and renpy.config.live_reload)


def active() -> bool:
    return bool(renpy.autoreload and renpy.config.live_reload)


def log(message: str, *args: object) -> None:
    renpy.display.log.write("Live reload: " + message, *args)


def defer(function: Callable[[], object]) -> None:
    """
    Calls a function once the game is idle.
    """

    if active():
        deferred.append(function)
    else:
        function()


def shown() -> bool:
    return idle_start is not None and time.time() >= idle_start + SHOWN_TIME


def idle() -> None:
    """
    Does a piece of deferred work, between frames.
    """

    global idle_start

    if idle_start is None:
        idle_start = time.time()

    if time.time() < max(idle_start, last_update) + IDLE_TIME:
        return

    if renpy.livereload.edit.replaced_stmts:
        renpy.livereload.edit.replace_all_stmts()
    elif deferred:
        deferred.pop(0)()
    else:
        renpy.livereload.definitions.index_next()


def before_reload() -> None:
    """
    Flushes edited .rpyc files and drops cached screen snapshots before reload.
    """

    if active():
        renpy.livereload.compiled.write_files()
    renpy.livereload.screens.forget()
    renpy.livereload.edit.active_nodes.clear()
    renpy.livereload.definitions.all_indexed = False


def save_game() -> None:
    """
    Keeps the game's state in memory during a reload.
    """

    if renpy.config.save:
        renpy.session[SAVED_GAME] = renpy.loadsave.dump_log()


def has_saved_game() -> bool:
    return SAVED_GAME in renpy.session


def load_game() -> None:
    """
    Continues the game from before a reload.
    """

    saved_log = renpy.session.pop(SAVED_GAME)

    if active():
        start_display()

    renpy.session["traceback_load"] = False
    renpy.warp.clear_preview_variables()
    renpy.loadsave.load_log(saved_log)


def start_display() -> None:
    """
    Opens the window, without showing anything yet.
    """

    interface = renpy.display.interface

    if not interface.started:
        interface.start()

    # Style preferences prepare screens again when they're applied.
    for i in renpy.config.interact_callbacks:
        i()

    renpy.display.screen.prepare_screens()


def finish() -> None:
    """
    Does all deferred work before edits stop being applied.
    """

    if active():
        renpy.livereload.edit.replace_all_stmts()
        renpy.livereload.compiled.write_files()

        while deferred:
            deferred.pop(0)()

    renpy.livereload.catchup.pending = None
    clear_errors()


def update(filenames: list[str]) -> bool:
    """
    Applies edits, returning False if a full reload is needed.
    """

    catchup = renpy.livereload.catchup

    if renpy.game.contexts[0].init_phase:
        log("reloading the game because it did not finish starting.")
        return False

    pending = failed_files | set(filenames)

    try:
        change, messages = apply_files(pending)

        if messages:
            if change is not None:
                catchup.rename(change)
                if catchup.pending is None:
                    catchup.pending = change
                else:
                    catchup.pending.changed |= change.changed
                    catchup.pending.relinked |= change.relinked
                    catchup.pending.added |= change.added
                    catchup.pending.changed_menus |= change.changed_menus
            show_errors(messages)
            return True

        clear_errors()

        if change is None:
            return True

        # An open menu delays this until the game is shown.
        if catchup.pending is not None:
            change.changed |= catchup.pending.changed
            change.relinked |= catchup.pending.relinked
            change.added |= catchup.pending.added
            change.changed_menus |= catchup.pending.changed_menus
            catchup.pending = None

        catchup.rename(change)
        entry = catchup.find_entry(change)

        if entry is None:
            # Statements that haven't run are predicted again.
            renpy.exports.restart_interaction()
            return True

        if handling_error or renpy.game.context().rollback:
            catchup.start(entry, change)
        else:
            catchup.pending = change

        return True

    except EditError as e:
        show_errors(e.messages)
        return True

    except (NeedsReload, OSError) as e:
        log("reloading the game: %s", e)
        return False

    except renpy.game.CONTROL_EXCEPTIONS:
        raise

    except Exception:
        log("reloading the game after a failed live edit.")
        renpy.display.log.exception()
        return False


def apply_files(filenames: set[str]) -> tuple[Update | None, list[str]]:
    """
    Changes the running script, returning the changes and errors.
    """

    definitions = renpy.livereload.definitions

    global last_update

    start = time.perf_counter()

    failed_files.update(filenames)
    edits = []

    multi_file = len(filenames) > 1
    for fn in sorted(filenames):
        prepared = renpy.livereload.edit.prepare(
            fn, renpy.livereload.edit.read_source(fn), check_labels=not multi_file
        )

        if prepared is not None:
            edits.append(prepared)

    if multi_file and edits:
        renpy.livereload.edit.check_batch_labels(edits)

    for i in edits:
        renpy.livereload.edit.check_commit(i)

    parsed = time.perf_counter()
    change = Update()
    messages = []
    committed_any = False

    try:
        for i in edits:
            renpy.livereload.edit.commit(i, change, check=False)
            committed_any = True

        # Statements of any script can jump to an added, changed, or deleted label.
        if any(isinstance(i, str) for i in (change.added | change.changed | change.moved.keys())):
            renpy.warp.forget_paths()
        else:
            renpy.warp.forget_paths([i.elided for i in edits])

        # The debugger is only imported when it's used.
        if edits and (debugger := sys.modules.get("renpy.debugger")) is not None:
            debugger.on_edit()

        failed_files.clear()
        committed = time.perf_counter()

        if not edits and not definitions.unfinished:
            return None, []

        last_update = time.time()

        try:
            definitions.apply(change)
        except EditError as e:
            messages = e.messages
    except BaseException:
        if committed_any:
            renpy.livereload.catchup.rename(change)
        raise

    timings = {
        "parse": 1000 * (parsed - start),
        "commit": 1000 * (committed - parsed),
        "apply": 1000 * (time.perf_counter() - committed),
    }

    try:
        latest_mtime = max((os.path.getmtime(i.filename) for i in edits), default=last_update)
    except OSError:
        latest_mtime = last_update

    label = ", ".join(i.elided for i in edits) if edits else "deferred definitions"
    log(
        "applied %s in %.1f ms (%s), %.1f ms after it was saved.",
        label,
        sum(timings.values()),
        ", ".join(f"{k} {v:.1f}" for k, v in timings.items()),
        1000 * (time.time() - latest_mtime),
    )

    return change, messages


def check_pending() -> None:
    """
    Catches up with edits made while a menu was open.
    """

    catchup = renpy.livereload.catchup

    change = catchup.pending

    if errors or change is None or not renpy.game.context().rollback:
        return

    catchup.pending = None
    entry = catchup.find_entry(change)

    if entry is not None:
        catchup.start(entry, change)


def show_errors(messages: list[str]) -> None:
    """
    Reports errors without stopping the game.
    """

    global errors

    if messages != errors:
        for i in messages:
            log("%s", i)

    errors = messages

    renpy.exports.restart_interaction()


def clear_errors() -> None:
    """
    Hides errors that were fixed.
    """

    global errors

    if not errors:
        return

    errors = []

    for i in renpy.game.contexts:
        i.scene_lists.remove(renpy.config.interface_layer, ERROR_SCREEN, None)

    renpy.exports.restart_interaction()


# Generated by scripts/relative_imports.py, do not edit below this line.
import typing

if typing.TYPE_CHECKING:
    from . import catchup as catchup
    from . import compiled as compiled
    from . import definitions as definitions
    from . import edit as edit
    from . import screens as screens
