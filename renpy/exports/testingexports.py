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


"""The functions that scripts use as `renpy.testing_...`."""

from __future__ import annotations

from typing import Any, TYPE_CHECKING

import renpy

if TYPE_CHECKING:
    from renpy.testing.interface import TestingInterface


def testing_interface() -> TestingInterface:
    """
    :doc: testing

    Return the object that the other functions use.
    """
    return renpy.testing.get_testing_interface()


def testing_inspect_state() -> dict[str, Any]:
    """
    :doc: testing

    Describe the label, variables, scene, dialogue and choices.
    """
    return testing_interface().inspect_state()


def testing_save_state(slot: str | None = None) -> str:
    """
    :doc: testing

    Save the game and return the slot, temporary by default.
    """
    return testing_interface().save_state(slot)


def testing_load_state(slot: str) -> bool:
    """
    :doc: testing

    Load a slot, and return false if that isn't possible.
    """
    return testing_interface().load_state(slot)


def testing_advance_dialogue() -> bool:
    """
    :doc: testing

    Continue from dialogue or a pause.
    """
    return testing_interface().advance_dialogue()


def testing_rollback(steps: int = 1) -> bool:
    """
    :doc: testing

    Roll back, and return false if that isn't possible.
    """
    return testing_interface().rollback(steps)


def testing_select_choice(choice: int | str) -> bool:
    """
    :doc: testing

    Pick a choice by index or text, or a button.
    """
    return testing_interface().select_choice(choice)


def testing_get_choices() -> list[dict[str, Any]]:
    """
    :doc: testing

    Describe the choices of the menu that is shown.
    """
    return testing_interface().get_choices()


def testing_get_current_label() -> str | None:
    """
    :doc: testing

    Return the label that the current statement belongs to.
    """
    return testing_interface().get_current_label()


def testing_get_variables() -> dict[str, Any]:
    """
    :doc: testing

    Return the game's variables by their names.
    """
    return testing_interface().get_variables()


def testing_set_variable(name: str, value: Any) -> bool:
    """
    :doc: testing

    Set a variable, and return false if that isn't possible.
    """
    return testing_interface().set_variable(name, value)


def testing_start_http_server(host: str = "localhost", port: int = 8080) -> bool:
    """
    :doc: testing

    Start the HTTP API, and return false if that fails.
    """
    return testing_interface().start_http_server(host, port)


def testing_stop_http_server() -> bool:
    """
    :doc: testing

    Stop the HTTP API.
    """
    return testing_interface().stop_http_server()


def testing_is_http_server_running() -> bool:
    """
    :doc: testing

    Tell whether the HTTP API runs.
    """
    return testing_interface().is_http_server_running()


def testing_get_http_server_url() -> str | None:
    """
    :doc: testing

    Return the address of the HTTP API while it runs.
    """
    return testing_interface().get_http_server_url()


def testing_enable_headless() -> bool:
    """
    :doc: testing

    Draw without a window, unless the game already has one.
    """
    return renpy.testing.headless.enable_headless()


def testing_disable_headless() -> bool:
    """
    :doc: testing

    Open a window again, unless the game already draws.
    """
    return renpy.testing.headless.disable_headless()


def testing_is_headless() -> bool:
    """
    :doc: testing

    Tell whether the game draws without a window.
    """
    return renpy.testing.headless.is_headless()
