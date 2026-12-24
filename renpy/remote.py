# Copyright 2004-2025 Tom Rothamel <pytom@bishoujo.us>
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

"""Controls a running game, from any thread."""

from __future__ import annotations

import io
import threading
import time
from collections import deque
from typing import Any, Callable

import renpy
from renpy import pygame


class GameBusy(Exception):
    """Raised when the game doesn't respond in time."""


class Call:
    """A function that waits for the main thread."""

    def __init__(self, function: Callable[[], Any], interacting: bool):
        self.function = function
        self.interacting = interacting
        self.done = threading.Event()
        self.result: Any = None
        self.exception: BaseException | None = None

    def run(self) -> None:
        try:
            self.result = self.function()
        except BaseException as e:
            if is_control_exception(e):
                self.result = True
                raise

            self.exception = e
        finally:
            self.done.set()


calls: deque[Call] = deque()


def is_control_exception(exception: BaseException) -> bool:
    """Tell exceptions that change what the game does from errors."""
    return not isinstance(exception, Exception) or isinstance(
        exception, (*renpy.game.CONTROL_EXCEPTIONS, renpy.display.core.EndInteraction)
    )


def run_calls(interacting: bool = True) -> None:
    """Run the waiting functions. Main thread only."""
    for call in list(calls):
        if call.interacting and not interacting:
            continue

        try:
            calls.remove(call)
        except ValueError:
            continue

        call.run()


RUN_CALLS = (run_calls, (), {})


def run(function: Callable[[], Any], timeout: float = 5.0, interacting: bool = False) -> Any:
    """Run a function on the main thread, returning its result."""
    if threading.current_thread() is threading.main_thread():
        return function()

    call = Call(function, interacting)
    calls.append(call)
    end = time.monotonic() + timeout

    while not call.done.is_set():
        interface = renpy.display.interface

        if interface is not None and call in calls and RUN_CALLS not in interface.invoke_queue:
            interface.invoke_queue.append(RUN_CALLS)
            interface.post_time_event()

        if call.done.wait(0.02) or time.monotonic() < end:
            continue

        try:
            calls.remove(call)
        except ValueError:
            # The main thread is running it.
            call.done.wait(timeout)

        if not call.done.is_set():
            raise GameBusy("The game is busy")

    if call.exception is not None:
        raise call.exception

    return call.result


# Input


def send_input(post: Callable[[], Any]) -> Any:
    """Send input events, and wait until the game handled them."""
    rv = run(post, interacting=True)

    if threading.current_thread() is threading.main_thread():
        return rv

    try:
        while not run(is_input_handled, interacting=True):
            pass
    except GameBusy:
        # The input itself can keep the game busy.
        pass

    return rv


def is_input_handled() -> bool:
    # The queue only has events that were polled.
    pygame.event.peek()
    waiting = [renpy.display.interface.pushed_event, *pygame.event.copy_event_queue()]
    return not any(getattr(i, "test", False) for i in waiting)


def can_advance() -> bool:
    """Return whether dialogue or a pause waits for a click."""
    focus = renpy.display.focus.global_focus
    return focus is not None and "dismiss" in getattr(focus.widget, "dismiss", ())


def advance() -> bool:
    """Continue from dialogue or a pause, if one is shown."""

    def post():
        if not can_advance():
            return False

        # A focused button would keep dialogue from continuing.
        renpy.display.focus.change_focus(renpy.display.focus.global_focus)

        # Dialogue that is still appearing takes the first event.
        if any(i.slow for i in renpy.text.text.slow_text):
            renpy.exports.queue_event("dismiss", test=True)

        renpy.exports.queue_event("dismiss", test=True)
        return True

    return send_input(post)


def press_key(key: int, mod: int = 0) -> None:
    """Press and release a key, given as a pygame constant."""
    text = renpy.test.testkey.code_to_unicode.get(key, "")

    if mod & pygame.KMOD_SHIFT:
        text = text.upper()

    if not text.isprintable():
        text = ""

    def post():
        for kind in (pygame.KEYDOWN, pygame.KEYUP):
            event = pygame.event.Event(kind, unicode=text, key=key, scancode=key, mod=mod, repeat=False, test=True)
            pygame.event.post(event)

    send_input(post)


def click(x: float, y: float, button: int = 1, to: tuple[float, float] | None = None) -> None:
    """Click at a position, or drag from there to another."""

    def post():
        start = renpy.display.draw.untranslate_point(x, y)
        end = start if to is None else renpy.display.draw.untranslate_point(*to)

        # Ren'Py ignores the mouse while it's outside the window.
        renpy.display.interface.mouse_focused = True

        for kind, pos, arguments in [
            (pygame.MOUSEMOTION, start, {"rel": (0, 0), "buttons": (0, 0, 0)}),
            (pygame.MOUSEBUTTONDOWN, start, {"button": button}),
            (pygame.MOUSEMOTION, end, {"rel": (0, 0), "buttons": (1, 0, 0)}),
            (pygame.MOUSEBUTTONUP, end, {"button": button}),
        ]:
            pygame.event.post(pygame.event.Event(kind, pos=pos, test=True, **arguments))

    send_input(post)


# Menus


def get_screens() -> list[tuple[str, Any]]:
    """Return the layer and displayable of each shown screen."""
    return [
        (layer, i.displayable)
        for layer, entries in renpy.exports.scene_lists().layers.items()
        for i in entries
        if isinstance(i.displayable, renpy.display.screen.ScreenDisplayable)
    ]


def get_choices() -> list[tuple[str, Any, Any]]:
    """Return the layer, screen and entry of each menu choice."""
    MenuEntry = renpy.exports.menuexports.MenuEntry

    return [
        (layer, screen, i)
        for layer, screen in get_screens()
        for i in screen.scope.get("items") or ()
        if isinstance(i, MenuEntry) and i.action is not None
    ]


def get_text(displayable: Any) -> str:
    """Return the text that a displayable shows."""
    parts = []

    def visit(d):
        if isinstance(d, renpy.text.text.Text):
            parts.extend(i for i in d.text if isinstance(i, str))

    displayable.visit_all(visit)
    return renpy.text.extras.filter_text_tags("".join(parts), allow=()).strip()


def get_buttons() -> list[Any]:
    """Return the buttons that can be focused."""
    return [
        i.widget
        for i in renpy.display.focus.focus_list
        if isinstance(i.widget, renpy.display.behavior.Button) and i.widget.clicked is not None
    ]


def get_input() -> Any | None:
    """Return the text input that the player types in."""
    found = []

    def visit(d):
        if isinstance(d, renpy.display.behavior.Input) and d.editable:
            found.append(d)

    for entries in renpy.exports.scene_lists().layers.values():
        for i in entries:
            i.displayable.visit_all(visit)

    return found[-1] if found else None


def choose(choice: int | str) -> bool:
    """Pick a menu choice, or a button with a text."""
    actions = [(i.caption, i.action) for _, _, i in get_choices()]

    if isinstance(choice, int):
        return 0 <= choice < len(actions) and run_action(actions[choice][1])

    actions += [(get_text(i), i.clicked) for i in get_buttons()]

    for text, action in actions:
        if text == choice:
            return run_action(action)

    return False


def run_action(action: Any) -> bool:
    """Run a button's action, as a click would."""
    if not renpy.display.behavior.is_sensitive(action):
        return False

    value = renpy.display.behavior.run(action)

    if value is not None:
        raise renpy.display.core.EndInteraction(value)

    return True


# Moving through the game


def jump(label: str) -> bool:
    """Jump to a label, and leave menus to do so."""
    if not renpy.game.script.has_label(label):
        return False

    if len(renpy.game.contexts) > 1:
        renpy.exports.jump_out_of_context(label)

    raise renpy.game.JumpException(label)


def rollback(checkpoints: int, greedy: bool = True) -> bool:
    """Roll back, if there are enough checkpoints."""
    if not renpy.game.log.can_rollback(checkpoints, True):
        return False

    renpy.exports.rollback(force=True, checkpoints=checkpoints, greedy=greedy)
    return False


# Other


def take_screenshot() -> bytes:
    """Return what the game shows, as a PNG file."""
    surftree = getattr(renpy.display.interface, "surftree", None)

    if surftree is None:
        raise GameBusy("The game hasn't drawn anything yet")

    surface = renpy.display.draw.screenshot(surftree)

    with io.BytesIO() as f:
        renpy.display.module.save_png(surface, f, 0)
        return f.getvalue()


def to_game_value(value: Any) -> Any:
    """Use the list, dict and set types that support rollback."""
    if isinstance(value, dict):
        return renpy.revertable.RevertableDict((k, to_game_value(v)) for k, v in value.items())

    if isinstance(value, set):
        return renpy.revertable.RevertableSet(value)

    if isinstance(value, list):
        return renpy.revertable.RevertableList(to_game_value(i) for i in value)

    if isinstance(value, tuple):
        return tuple(to_game_value(i) for i in value)

    return value
