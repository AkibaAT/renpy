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


"""Inspects and controls a running game."""

from __future__ import annotations

import json
import time
from typing import Any, Callable

import renpy
from renpy import remote
from . import http_server, state_inspector

TEMPORARY_SLOT = "testing_temp_"


class TestingInterface:
    """Controls a game from any thread, raising `GameBusy` without answers."""

    __test__ = False

    def __init__(self):
        self.http_server = http_server.TestingHTTPServer(self)
        self._enabled = True
        self._saved_preferences: dict[str, Any] = {}

    def is_enabled(self) -> bool:
        return self._enabled

    def enable(self) -> None:
        self._enabled = True

    def disable(self) -> None:
        self._enabled = False

    def _run(self, function: Callable[..., Any], *args: Any, interacting: bool = False) -> Any:
        """Run a function on the main thread."""
        self._check_enabled()
        return remote.run(lambda: function(*args), interacting=interacting)

    def _check_enabled(self) -> None:
        if not self._enabled:
            raise RuntimeError("Testing interface is disabled")

    # State

    def inspect_state(self) -> dict[str, Any]:
        return self._run(state_inspector.get_full_state)

    def get_current_label(self) -> str | None:
        return self._run(state_inspector.get_current_label)

    def get_variables(self) -> dict[str, Any]:
        return self._run(state_inspector.get_variables)

    def get_scene_info(self) -> dict[str, Any]:
        return self._run(state_inspector.get_scene_info)

    def get_dialogue_info(self) -> dict[str, Any]:
        return self._run(state_inspector.get_dialogue_info)

    def get_choices(self) -> list[dict[str, Any]]:
        return self._run(state_inspector.get_choices)

    def get_interactables(self) -> list[dict[str, Any]]:
        return self._run(state_inspector.get_interactables)

    def get_image_attributes(self, tag: str) -> list[str]:
        return self._run(state_inspector.get_image_attributes, tag)

    def get_behind_tags(self, exclude_tag: str | None = None) -> list[str]:
        return self._run(state_inspector.get_behind_tags, exclude_tag)

    def take_screenshot(self) -> bytes:
        """Return what the game shows, as a PNG file."""
        return self._run(remote.take_screenshot)

    # Saves

    def save_state(self, slot: str | None = None) -> str:
        """Save the game and return the slot, temporary by default."""
        if slot is None:
            slot = TEMPORARY_SLOT + str(time.time_ns())

        self._run(self._save, slot, interacting=True)
        return slot

    def _save(self, slot: str) -> None:
        renpy.loadsave.save(slot, extra_info="Testing Interface Save")

        if self._delete_temporary_saves not in renpy.config.at_exit_callbacks:
            renpy.config.at_exit_callbacks.append(self._delete_temporary_saves)

    def _delete_temporary_saves(self) -> None:
        for slot in renpy.loadsave.list_slots("^" + TEMPORARY_SLOT):
            renpy.loadsave.unlink_save(slot)

    def load_state(self, slot: str) -> bool:
        """Load a slot. On the main thread, this doesn't return."""
        return self._run(self._load, slot, interacting=True)

    def _load(self, slot: str) -> bool:
        if not renpy.loadsave.can_load(slot):
            return False

        renpy.loadsave.load(slot)

        # The player can refuse a save from another computer.
        return False

    def list_saves(self) -> list[str]:
        return self._run(renpy.loadsave.list_slots)

    def export_state(self) -> dict[str, Any]:
        """Return the variables that a save would hold."""
        return self._run(self._export)

    def _export(self) -> dict[str, Any]:
        renpy.game.log.complete()

        exported: dict[str, Any] = {
            "timestamp": time.time(),
            "renpy_version": renpy.version,
            "variables": {},
            "not_exported": {},
        }

        for name, value in renpy.game.log.get_roots().items():
            name = name.removeprefix("store.")

            if name.startswith("_") or value is renpy.rollback.deleted:
                continue

            try:
                if to_json(value) != value:
                    raise ValueError

                json.dumps(value)
                exported["variables"][name] = value
            except Exception:
                exported["not_exported"][name] = str(value)

        return exported

    def import_state(self, state_data: dict[str, Any]) -> bool:
        """Set the variables that `export_state` returned."""
        return all([self.set_variable(k, v) for k, v in state_data["variables"].items()])

    # Control

    def advance_dialogue(self) -> bool:
        """Continue from dialogue or a pause, if one is shown."""
        self._check_enabled()
        return remote.advance()

    def send_click(self, x: float, y: float, button: int = 1) -> bool:
        """Click at a position in the game's coordinates."""
        self._check_enabled()
        remote.click(x, y, button)
        return True

    def send_key(self, key: int) -> bool:
        """Press a key, given as a pygame constant."""
        self._check_enabled()
        remote.press_key(key)
        return True

    def rollback(self, steps: int = 1) -> bool:
        return self._run(remote.rollback, steps, interacting=True)

    def select_choice(self, choice: int | str) -> bool:
        """Pick a menu choice, or a button with a text."""
        return self._run(remote.choose, choice, interacting=True)

    def jump_to_label(self, label: str) -> bool:
        return self._run(remote.jump, label, interacting=True)

    def set_variable(self, name: str, value: Any) -> bool:
        """Set a variable, and return false if that isn't possible."""
        return self._run(self._set_variable, name, remote.to_game_value(value))

    def _set_variable(self, name: str, value: Any) -> bool:
        *path, name = name.split(".")
        target = renpy.store

        for i in path:
            if hasattr(target, i):
                target = getattr(target, i)
            elif isinstance(target, dict) and i in target:
                target = target[i]
            else:
                return False

        if isinstance(target, dict):
            target[name] = value
        else:
            setattr(target, name, value)

        renpy.exports.restart_interaction()
        return True

    def skip_transitions(self, enable: bool = True) -> None:
        self._set_preferences(enable, transitions=0)

    def set_auto_advance(self, enable: bool = True, delay: float = 0.1) -> None:
        self._set_preferences(enable, afm_enable=True, afm_time=delay)

    def _set_preferences(self, enable: bool, **values: Any) -> None:
        """Change preferences, or restore the player's own."""

        def change():
            for name, value in values.items():
                if enable:
                    self._saved_preferences.setdefault(name, getattr(renpy.game.preferences, name))
                    setattr(renpy.game.preferences, name, value)
                elif name in self._saved_preferences:
                    setattr(renpy.game.preferences, name, self._saved_preferences.pop(name))

        self._run(change)

    # HTTP server

    def start_http_server(self, host: str = "localhost", port: int = 8080) -> bool:
        self._check_enabled()
        return self.http_server.start(host, port)

    def stop_http_server(self) -> bool:
        self.http_server.stop()
        return True

    def is_http_server_running(self) -> bool:
        return self.http_server.is_running()

    def get_http_server_url(self) -> str | None:
        return self.http_server.get_url() if self.http_server.is_running() else None


def to_json(value: Any, parents: tuple[int, ...] = ()) -> Any:
    """Convert a value to what JSON can hold."""
    if value is None or isinstance(value, (bool, int, str)):
        return value

    if isinstance(value, float):
        return float(value) if abs(value) < float("inf") else str(value)

    if id(value) in parents:
        return "..."

    parents += (id(value),)

    if isinstance(value, dict):
        return {str(k): to_json(v, parents) for k, v in value.items()}

    if isinstance(value, (list, tuple, set, frozenset)):
        return [to_json(i, parents) for i in value]

    return str(value)
