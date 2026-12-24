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


"""Plays recordings, and checks that the game does the same."""

from __future__ import annotations

import io
import math
import os
import threading
import time
from functools import partial
from typing import Any, Callable, TYPE_CHECKING

import renpy
from renpy import pygame, remote
from . import recordings
from .recorder import KEY_NAMES, MODIFIERS, set_seed
from .recordings import Event

if TYPE_CHECKING:
    from .core import DebuggerCore

# How many seconds the game can take to get anywhere.
TIMEOUT = 10.0

# How many seconds a screenshot can take to look right.
SCREENSHOT_TIMEOUT = 3.0

# How many statements to skip in search of an event.
MAX_ADVANCES = 1000

KEY_CODES = {name: code for code, name in KEY_NAMES.items()}

Action = Callable[[], Any]


class PlaybackError(Exception):
    """Raised when the game does something else than the recording."""


def do_nothing() -> None:
    pass


class Player:
    """Plays a recording on a thread."""

    def __init__(self, debugger: DebuggerCore, recording: dict[str, Any], mode: str):
        self.debugger = debugger
        self.recording = recording
        self.name = recording["name"]
        self.events: list[Event] = [*recording["events"], {"type": "end", "location": recording["end"]}]
        self.is_playing = True
        self.is_checking = mode != "fast"
        self.is_realtime = mode == "realtime"
        self.has_stopped = False

        # The event to play next.
        self.index = 0
        self.start_time: float | None = None
        self.last_progress = 0.0
        self.location: dict[str, Any] | None = None
        self.advances = 0

        self.passed = {"assertion": 0, "screenshot": 0}
        self.failed = {"assertion": 0, "screenshot": 0}
        self.failures: list[str] = []

    @property
    def success(self) -> bool:
        return not self.failures

    def start(self) -> None:
        threading.Thread(target=self.run, daemon=True).start()

    def run(self) -> None:
        try:
            self.call(self.begin)

            while not self.has_stopped and self.index < len(self.events):
                action = self.call(self.step)

                if action is None:
                    time.sleep(0.02)
                else:
                    action()
        except renpy.game.QuitException:
            pass
        except Exception as e:
            self.failures.append(str(e))
        finally:
            self.is_playing = False

        self.debugger.show_output(self.get_report())

    def call(self, function: Callable[[], Any]) -> Any:
        """Run a function between inputs, even after a breakpoint."""
        while True:
            try:
                return remote.run(function, timeout=TIMEOUT, interacting=True)
            except remote.GameBusy:
                if self.has_stopped or not self.debugger.is_paused:
                    raise

    def get_report(self) -> str:
        count = min(self.index, len(self.events) - 1)
        lines = [f"Playback of {self.name}: {count} of {len(self.events) - 1} events"]

        for kind in self.passed:
            if self.passed[kind] or self.failed[kind]:
                lines.append(f"{kind.capitalize()}s: {self.passed[kind]} passed, {self.failed[kind]} failed")

        return "\n".join([*lines, *self.failures])

    # Main thread

    def begin(self) -> None:
        if self.recording["start"] == "main_menu":
            renpy.exports.full_restart()

        recordings.load_save(self.name)

    def step(self) -> Action | None:
        """Return the next input, or None until the game's ready."""
        now = time.monotonic()

        if self.start_time is None:
            self.start_time = now
            set_seed(self.recording["seed"])

        location = recordings.get_location()

        if location != self.location:
            self.location = location
            self.last_progress = now

        index = self.find_event(location)

        if index is not None:
            self.index = index
            event = self.events[index]

            if self.is_realtime and now - self.start_time < event.get("time", 0) / 1000:
                self.last_progress = now
                return None

            action = getattr(self, "play_" + event["type"])(event)

            if action is not None:
                self.index += 1
                self.advances = 0
                self.last_progress = now
                return action
        elif remote.can_advance() and self.advances < MAX_ADVANCES:
            self.advances += 1
            return remote.advance

        # A timeout ends pauses that can't be skipped.
        if renpy.display.interface.timeout_time is None and now - self.last_progress > TIMEOUT:
            raise PlaybackError(self.get_problem(location))

        return None

    def find_event(self, location: dict[str, Any]) -> int | None:
        """Return the event for a location, passing over removed dialogue."""
        for i in range(self.index, len(self.events)):
            if recordings.is_at(self.events[i], location):
                return i

            if self.events[i]["type"] != "advance":
                break

        return None

    def get_problem(self, location: dict[str, Any]) -> str:
        event = self.events[self.index]
        place = event["location"]

        return (
            f"The game waits at {location['file']}:{location['line']} ({location['statement']}). "
            f"The recording goes on with {recordings.describe(event)} at {place['file']}:{place['line']}."
        )

    # Playing events. None means that the game isn't ready.

    def play_advance(self, event: Event) -> Action | None:
        return remote.advance if remote.can_advance() else None

    def play_choice(self, event: Event) -> Action | None:
        captions = [entry.caption for _, _, entry in remote.get_choices()]

        if event["text"] not in captions:
            return None

        index = event["index"]
        same = index < len(captions) and captions[index] == event["text"]
        return partial(remote.run, partial(remote.choose, index if same else event["text"]), interacting=True)

    def play_click(self, event: Event) -> Action | None:
        def get_distance(i):
            return math.dist((i.x + i.w / 2, i.y + i.h / 2), (event["x"], event["y"]))

        found = [
            i
            for i in renpy.display.focus.focus_list
            if isinstance(i.widget, renpy.display.behavior.Button)
            and i.widget.clicked is not None
            and i.x is not None
            and (i.screen and i.screen.screen_name[0]) == event["screen"]
            and remote.get_text(i.widget) == event["text"]
        ]

        if not found:
            return None

        i = min(found, key=get_distance)
        x, y = event["x"], event["y"]

        if not (i.x <= x < i.x + i.w and i.y <= y < i.y + i.h):
            x, y = i.x + i.w / 2, i.y + i.h / 2

        return partial(remote.click, x, y)

    def play_mouse(self, event: Event) -> Action:
        return partial(remote.click, event["x"], event["y"], to=event.get("to"))

    def play_input(self, event: Event) -> Action | None:
        widget = remote.get_input()

        if widget is None:
            return None

        widget.update_text(event["text"], widget.editable)
        return do_nothing

    def play_key(self, event: Event) -> Action:
        prefix, found, name = event["key"].rpartition("K_")

        if not found:
            return partial(remote.send_input, partial(renpy.exports.queue_event, event["key"], test=True))

        masks = dict(MODIFIERS)
        mod = sum(masks[i] for i in prefix.split("_") if i)
        return partial(remote.press_key, KEY_CODES["K_" + name], mod)

    def play_assertion(self, event: Event) -> Action:
        if self.is_checking:
            self.report("assertion", recordings.check_assertion(event))

        return do_nothing

    def play_screenshot(self, event: Event) -> Action | None:
        if not self.is_checking:
            return do_nothing

        # The game can still be drawing a transition.
        is_late = time.monotonic() - self.last_progress > SCREENSHOT_TIMEOUT
        problem = self.compare_screenshot(event, is_late)

        if problem and not is_late:
            return None

        self.report("screenshot", problem)
        return do_nothing

    def play_end(self, event: Event) -> Action:
        return do_nothing

    def report(self, kind: str, problem: str | None) -> None:
        if problem is None:
            self.passed[kind] += 1
        else:
            self.failed[kind] += 1
            self.failures.append(problem)

    def compare_screenshot(self, event: Event, is_saved: bool) -> str | None:
        name = event["name"]
        image = pygame.image.load(io.BytesIO(remote.take_screenshot()), "actual.png")
        expected = pygame.image.load(recordings.get_path(self.name, name + ".png"))

        if image.get_size() != expected.get_size():
            image = pygame.transform.smoothscale(image, expected.get_size())

        difference = pygame.Surface(image.get_size(), 0, image)
        count = pygame.transform._diff(difference, image, expected, (0, 0, 0, 255), (255, 255, 255, 255))
        percent = 100 * count / math.prod(image.get_size())

        if percent <= event["threshold"]:
            return None

        if is_saved:
            for kind, surface in (("actual", image), ("diff", difference)):
                path = recordings.get_path(self.name, kind, name + ".png")
                os.makedirs(os.path.dirname(path), exist_ok=True)
                pygame.image.save(surface, path)

        return f"{percent:.1f}% of screenshot {name} is different, up to {event['threshold']}% is fine"
