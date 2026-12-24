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


"""Records what a player does."""

from __future__ import annotations

import os
import random
import shutil
import time
import traceback
from typing import Any, TYPE_CHECKING

import renpy
from renpy import pygame, remote
from . import recordings
from .recordings import Event

if TYPE_CHECKING:
    from .core import DebuggerCore

# The names of keys that are recorded by effect.
NAMED_KEYS = ("rollback", "rollforward", "game_menu", "hide_windows")

# Playback does without the keys that have these names.
IGNORED_KEYS = ("skip", "stop_skipping", "toggle_skip", "fast_skip", "toggle_afm", "screenshot", "focus_")

KEY_NAMES = {getattr(pygame, i): i for i in dir(pygame) if i.startswith("K_")}

MODIFIERS = [
    ("alt", pygame.KMOD_ALT),
    ("meta", pygame.KMOD_META),
    ("ctrl", pygame.KMOD_CTRL),
    ("shift", pygame.KMOD_SHIFT),
]

# How far the mouse moves in a drag, in pixels.
DRAG_DISTANCE = 10


class Recorder:
    """Records one session, from `start` to `stop`."""

    def __init__(self, debugger: DebuggerCore, name: str, description: str, tracked: list[str]):
        self.debugger = debugger
        self.name = name
        self.start_time = time.monotonic()
        self.recording: dict[str, Any] = {"name": name, "description": description, "events": []}
        self.labels: list[str] = []
        self.statements = 0

        # Maps variables to their value when it last changed.
        self.tracked: dict[str, Any] = dict.fromkeys(tracked, self)

        self.emulator: Any = None
        self.last_event: Any = None
        self.has_typed = False

        # The event that releasing the mouse button records.
        self.pressed: Event | None = None

    @property
    def events(self) -> list[Event]:
        return self.recording["events"]

    # Main thread

    def start(self) -> None:
        if recordings.exists(self.name):
            raise ValueError(f"There already is a recording named {self.name}")

        if len(renpy.game.contexts) > 1:
            raise ValueError("Close the menu to start recording")

        os.makedirs(recordings.get_path(self.name), exist_ok=True)
        in_menu = renpy.store.main_menu
        seed = random.randrange(1 << 30)

        if not in_menu:
            recordings.write_save(self.name)

        set_seed(seed)

        self.recording.update(
            created=time.strftime("%Y-%m-%dT%H:%M:%S"),
            game=renpy.config.name,
            game_version=renpy.config.version,
            seed=seed,
            start="main_menu" if in_menu else "save",
            start_location=recordings.get_location(),
        )

        self.emulator = renpy.display.emulator.emulator
        renpy.display.emulator.emulator = self.on_input
        renpy.config.pre_statement_callbacks.append(self.on_statement)

    def stop(self, at_last_event: bool = False) -> None:
        """Stop recording, at the last event if the game's gone."""
        if renpy.display.emulator.emulator == self.on_input:
            renpy.display.emulator.emulator = self.emulator

        if self.on_statement in renpy.config.pre_statement_callbacks:
            renpy.config.pre_statement_callbacks.remove(self.on_statement)

        if not at_last_event:
            end = recordings.get_location()
        elif self.events:
            end = self.events[-1]["location"]
        else:
            end = self.recording["start_location"]

        self.recording.update(
            duration_ms=self.get_time(),
            end=end,
            labels=self.labels,
            statements=self.statements,
        )

    def save(self) -> None:
        recordings.write(self.recording)

    def discard(self) -> None:
        shutil.rmtree(recordings.get_path(self.name))

    def get_time(self) -> int:
        return round((time.monotonic() - self.start_time) * 1000)

    def on_statement(self, node: Any) -> None:
        self.statements += 1

        if isinstance(node, renpy.ast.Label) and not node.name.startswith("_") and node.name not in self.labels:
            self.labels.append(node.name)

    def on_input(self, event: Any, x: int, y: int) -> tuple[Any, int, int]:
        """Record an input event before the game handles it."""
        event, x, y = self.emulator(event, x, y)

        # New interactions look at the last event again.
        if event is not None and event is not self.last_event:
            self.last_event = event

            try:
                self.record_input(event, x, y)
            except Exception:
                traceback.print_exc()

        return event, x, y

    def add(self, event: Event | None) -> None:
        if event is None:
            return

        location = event.setdefault("location", recordings.get_location())
        widget = remote.get_input()
        events = []

        if self.has_typed and widget is not None:
            events.append({"type": "input", "text": widget.content, "screen": get_screen(widget)})

        self.has_typed = False

        for variable, old in self.tracked.items():
            store, _, name = variable.rpartition(".")
            value = recordings.to_plain(recordings.get_variable(store or "store", name))

            if value != old:
                self.tracked[variable] = value
                events.append(create_assertion(store or "store", name, "eq", value))

        for i in (*events, event):
            self.events.append({**i, "location": location, "time": self.get_time()})

    def record_input(self, event: Any, x: int, y: int) -> None:
        def does(name):
            return renpy.display.behavior.map_event(event, name)

        focused = renpy.display.focus.get_focused()
        is_mouse = event.type in (pygame.MOUSEBUTTONDOWN, pygame.MOUSEBUTTONUP) and event.button == 1

        if is_mouse and event.type == pygame.MOUSEBUTTONDOWN:
            focus = renpy.display.render.focus_at_point(x, y)
            self.pressed = describe_click(focus and focus.widget, x, y)
        elif is_mouse:
            pressed, self.pressed = self.pressed, None

            if pressed is not None and abs(pressed["x"] - x) + abs(pressed["y"] - y) > DRAG_DISTANCE:
                start = {name: pressed[name] for name in ("x", "y", "location")}
                pressed = {"type": "mouse", "to": [x, y], **start}

            self.add(pressed)
        elif event.type == pygame.TEXTINPUT:
            self.has_typed = True
        elif event.type == pygame.KEYDOWN and remote.get_input() is not None and not does("input_enter"):
            self.has_typed = True
        elif isinstance(focused, renpy.display.behavior.Button) and does("button_select"):
            self.add(describe_button(focused))
        elif remote.can_advance() and does("dismiss"):
            self.add(describe_advance())
        else:
            self.add(describe_key(event, does))

    def add_assertion(self, store: str, variable: str, comparison: str, *expected: Any) -> None:
        value = recordings.get_variable(store, variable)
        event = create_assertion(store, variable, comparison, expected[0] if expected else recordings.to_plain(value))
        self.add(event)

    def add_screenshot(self, name: str | None, threshold: float) -> str:
        """Take a screenshot that playback compares with."""
        name = name or f"screenshot-{sum(i['type'] == 'screenshot' for i in self.events) + 1}"

        with open(recordings.get_path(self.name, name + ".png"), "wb") as f:
            f.write(remote.take_screenshot())

        self.add({"type": "screenshot", "name": name, "threshold": threshold})
        return name


def set_seed(seed: int) -> None:
    """Make the game draw the same random numbers each time."""
    random.seed(seed)
    renpy.store.renpy.random.reset()
    renpy.store.renpy.random.seed(seed)


def create_assertion(store: str, variable: str, comparison: str, expected: Any) -> Event:
    if comparison not in recordings.COMPARISONS:
        raise ValueError(f"Unknown comparison: {comparison}")

    names = {"store": store, "variable": variable}
    return {"type": "assertion", **names, "comparison": comparison, "expected": expected}


def describe_click(widget: Any, x: int, y: int) -> Event | None:
    """Describe a click on a displayable."""
    if isinstance(widget, renpy.display.behavior.Button):
        event = describe_button(widget)
    elif isinstance(widget, (type(None), renpy.display.behavior.SayBehavior)) and remote.can_advance():
        event = describe_advance()
    else:
        event = {"type": "mouse"}

    return event and {**event, "x": x, "y": y, "location": recordings.get_location()}


def describe_advance() -> Event | None:
    # Input during slow text only shows the rest of it.
    return None if any(i.slow for i in renpy.text.text.slow_text) else {"type": "advance"}


def describe_button(widget: Any) -> Event:
    for index, (_, _, entry) in enumerate(remote.get_choices()):
        if entry.action == widget.clicked:
            return {"type": "choice", "text": entry.caption, "index": index}

    x, y, screen = next(
        (i.x + i.w / 2, i.y + i.h / 2, i.screen)
        for i in renpy.display.focus.focus_list
        if i.widget is widget and i.x is not None
    )

    return {
        "type": "click",
        "text": remote.get_text(widget),
        "screen": screen and screen.screen_name[0],
        "x": x,
        "y": y,
    }


def get_screen(widget: Any) -> str | None:
    """Return the name of the screen containing a displayable."""
    for _, screen in remote.get_screens():
        found: list[Any] = []
        screen.visit_all(found.append)

        if widget in found:
            return screen.screen_name[0]

    return None


def describe_key(event: Any, does: Any) -> Event | None:
    for name in NAMED_KEYS:
        if does(name):
            return {"type": "key", "key": name}

    if event.type != pygame.KEYDOWN or event.key not in KEY_NAMES:
        return None

    if any(does(name) for name in renpy.config.keymap if name.startswith(IGNORED_KEYS)):
        return None

    key = KEY_NAMES[event.key]

    if key.endswith(("CTRL", "SHIFT", "ALT", "META", "GUI", "SUPER")):
        return None

    return {"type": "key", "key": "_".join([name for name, mask in MODIFIERS if event.mod & mask] + [key])}
