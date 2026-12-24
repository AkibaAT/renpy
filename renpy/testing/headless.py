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


"""Runs a game without a window or sound."""

from __future__ import annotations

import os

from renpy import pygame

DRIVERS = {"SDL_VIDEO_DRIVER": "offscreen", "SDL_AUDIO_DRIVER": "dummy"}

# The hint priority that wins against environment variables.
OVERRIDE = 2

enabled = False


def is_headless() -> bool:
    return enabled


def enable_headless() -> bool:
    """Draw without a window, unless the game already has one."""
    return set_headless(True)


def disable_headless() -> bool:
    """Open a window again, unless the game already draws."""
    return set_headless(False)


def set_headless(value: bool) -> bool:
    global enabled

    if value == enabled:
        return True

    if pygame.display.get_init():
        return False

    # SDL ignores changes to its environment variables.
    for name, driver in DRIVERS.items():
        pygame.display.hint(name, driver if value else os.environ.get(name, ""), OVERRIDE)

    enabled = value
    return True
