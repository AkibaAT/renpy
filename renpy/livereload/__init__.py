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


"""
Applies script edits to the running game. See README.md.
"""

import gc
import os
import sys
import time
from collections.abc import Callable

import renpy
from renpy.livereload.edit import EditError, NeedsReload, Update

# Edited files that haven't been applied.
failed_files: set[str] = set()

# Shows errors over the game.
ERROR_SCREEN = "_live_reload_errors"

# The errors that keep failed_files from being applied.
errors: list[str] = []

# When the last edit was applied.
last_update: float = 0.0

# Milliseconds spent on each stage of the last update.
timings: dict[str, float] = {}

# True while the error screen is shown.
handling_error: bool = False

# Seconds the game is shown for before deferred work.
IDLE_TIME = 0.5

# Seconds the game is shown for before files are checked.
SHOWN_TIME = 0.25

# Work that is done once the game is shown.
deferred: list[Callable[[], object]] = []

# When the game was first shown.
idle_start: float | None = None

# These outlive a reload, as they're in renpy.session.
SAVED_GAME = "_live_reload_saved_game"
REPLACED = "_live_reload_replaced"


def available() -> bool:
    """True if turning on autoreload makes edits apply."""
    return bool(renpy.config.developer and renpy.config.live_reload)


def active() -> bool:
    """True if edits are applied to the running game."""
    return bool(renpy.autoreload and renpy.config.live_reload)


def log(message: str, *args: object) -> None:
    renpy.display.log.write("Live reload: " + message, *args)


def defer(function: Callable[[], object]) -> None:
    """Calls a function once the game is idle."""

    if active():
        deferred.append(function)
    else:
        function()


def shown() -> bool:
    """True once the game has been shown for a moment."""
    return idle_start is not None and time.time() >= idle_start + SHOWN_TIME


def collect_garbage() -> None:
    """Frees the previous script, and freezes the current one."""

    renpy.session.pop(REPLACED, None)
    gc.enable()
    gc.collect()

    if active():
        gc.freeze()


def idle() -> None:
    """Does a piece of deferred work, between frames."""

    from renpy.livereload import definitions, edit

    global idle_start

    if idle_start is None:
        idle_start = time.time()

    if time.time() < max(idle_start, last_update) + IDLE_TIME:
        return

    if edit.replaced_stmts:
        edit.replace_all_stmts()
    elif deferred:
        deferred.pop(0)()
    elif not gc.isenabled():
        gc.enable()
    else:
        definitions.index_next()


def before_reload() -> None:
    """Keeps what hasn't changed for the next load."""

    from renpy.livereload import screens, scripts

    screens.before_reload()
    scripts.before_reload()


def save_game() -> None:
    """Keeps the game's state in memory during a reload."""

    if renpy.config.save:
        renpy.session[SAVED_GAME] = renpy.loadsave.dump_log()


def has_saved_game() -> bool:
    return SAVED_GAME in renpy.session


def load_game() -> None:
    """Continues the game from before a reload."""

    log = renpy.session.pop(SAVED_GAME)

    if active():
        start_display()

    renpy.session["traceback_load"] = False
    renpy.loadsave.load_log(log)


def start_display() -> None:
    """Opens the window, without showing anything yet."""

    interface = renpy.display.interface

    if not interface.started:
        interface.start()

    # Style preferences prepare screens again when they're applied.
    for i in renpy.config.interact_callbacks:
        i()

    renpy.display.screen.prepare_screens()


def finish() -> None:
    """Does all deferred work before edits stop being applied."""

    from renpy.livereload import edit

    if not active():
        return

    edit.replace_all_stmts()

    while deferred:
        deferred.pop(0)()

    gc.unfreeze()
    gc.enable()


def update(filenames: list[str]) -> bool:
    """
    Applies edits, returning False if a full reload is needed.
    """

    from renpy.livereload import catchup

    if renpy.game.contexts[0].init_phase:
        log("reloading the game, as it didn't start.")
        return False

    pending = failed_files | set(filenames)

    # Collections resume once the edit is shown.
    gc.disable()

    try:
        change, messages = apply_files(pending)

    except EditError as e:
        show_errors(e.messages)
        return True

    except (NeedsReload, OSError) as e:
        log("reloading the game, as %s.", e)
        return False

    except Exception:
        log("reloading the game, as an edit couldn't be applied.")
        renpy.display.log.exception()
        return False

    if messages:
        show_errors(messages)
    else:
        clear_errors()

    if change is None:
        return True

    catchup.rename(change)
    entry = catchup.find_entry(change)

    if entry is None:
        # Statements that haven't run are predicted again.
        renpy.exports.restart_interaction()
        return True

    if handling_error or renpy.game.context().rollback:
        catchup.start(entry, change)

    # An open menu delays this until the game is shown.
    if catchup.pending is not None:
        change.changed |= catchup.pending.changed
        change.relinked |= catchup.pending.relinked
        change.added |= catchup.pending.added

    catchup.pending = change

    return True


def apply_files(filenames: set[str]) -> tuple[Update | None, list[str]]:
    """Changes the running script, returning the changes and errors."""

    from renpy.livereload import definitions, edit

    global last_update

    start = time.perf_counter()

    failed_files.update(filenames)
    edits = []

    for fn in sorted(filenames):
        prepared = edit.prepare(fn, edit.read_source(fn))

        if prepared is not None:
            edits.append(prepared)

    # This compares the running styles to the running script.
    definitions.python_styles()

    parsed = time.perf_counter()
    change = Update()

    for i in edits:
        edit.commit(i, change)

    # The debugger is only imported when it's used.
    if edits and (debugger := sys.modules.get("renpy.debugger")) is not None:
        debugger.on_edit()

    failed_files.clear()
    committed = time.perf_counter()

    if not edits and not definitions.unfinished:
        return None, []

    last_update = time.time()
    messages = []

    try:
        definitions.apply(change)
    except EditError as e:
        messages = e.messages

    timings.clear()
    timings["parse"] = 1000 * (parsed - start)
    timings["commit"] = 1000 * (committed - parsed)
    timings["apply"] = 1000 * (time.perf_counter() - committed)

    log(
        "applied %s in %.1f ms (%s), %.1f ms after it was saved.",
        ", ".join(i.elided for i in edits),
        sum(timings.values()),
        ", ".join(f"{k} {v:.1f}" for k, v in timings.items()),
        1000 * (time.time() - max((os.path.getmtime(i.filename) for i in edits), default=last_update)),
    )

    return change, messages


def check_pending() -> None:
    """Catches up with edits made while a menu was open."""

    from renpy.livereload import catchup

    change = catchup.pending

    if change is None or not renpy.game.context().rollback:
        return

    catchup.pending = None
    entry = catchup.find_entry(change)

    if entry is not None:
        catchup.start(entry, change)


def show_errors(messages: list[str]) -> None:
    """Reports errors without stopping the game."""

    global errors

    if messages != errors:
        for i in messages:
            print(i)
            log("%s", i)

    errors = messages

    if ERROR_SCREEN not in renpy.config.always_shown_screens:
        renpy.config.always_shown_screens.append(ERROR_SCREEN)

    renpy.exports.restart_interaction()


def clear_errors() -> None:
    """Hides errors that were fixed."""

    global errors

    if not errors:
        return

    errors = []

    if ERROR_SCREEN in renpy.config.always_shown_screens:
        renpy.config.always_shown_screens.remove(ERROR_SCREEN)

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
    from . import images as images
    from . import removal as removal
    from . import screens as screens
    from . import scripts as scripts
    from . import watch as watch
