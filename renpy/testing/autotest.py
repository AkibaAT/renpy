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


"""Plays a game or runs a test script, reporting results."""

from __future__ import annotations

import json
import os
import threading
import time
import traceback
from typing import Any

import renpy
from renpy import remote
from . import cli, state_inspector

# How many seconds the game can go without responding.
TIMEOUT = 30.0


class AutoTest:
    """Plays the game on a thread, across restarts and reloads."""

    def __init__(self, args: Any):
        self.args = args
        self.thread: threading.Thread | None = None
        self.written = False
        self.results: dict[str, Any] = {
            "success": True,
            "reason": "The game quit",
            "error": None,
            "steps": 0,
            "labels": [],
        }

    def start(self) -> None:
        """Start the test, or continue it after a reload."""
        config = renpy.config
        config.has_autosave = False

        for callbacks, callback in [
            (config.uncaught_exception_callbacks, self.on_exception),
            (config.quit_callbacks, self.write_results),
        ]:
            if callback not in callbacks:
                callbacks.append(callback)

        if self.thread is None and (self.args.auto_advance or self.args.script):
            self.thread = threading.Thread(target=self.run, daemon=True)
            self.thread.start()

    def run(self) -> None:
        try:
            # Loading can take longer than anything else.
            remote.run(lambda: None, timeout=10 * TIMEOUT, interacting=True)

            if self.args.script:
                self.run_script()

            if self.args.auto_advance:
                self.play()

            if self.args.http_server:
                return
        except renpy.game.QuitException:
            pass
        except remote.GameBusy as e:
            self.results["error"] = str(e)
        except BaseException:
            self.results["error"] = traceback.format_exc()

        if self.results["error"]:
            self.results.update(success=False, reason="The test failed")
            print(self.results["error"])

        try:
            remote.run(self.quit, timeout=TIMEOUT)
        except remote.GameBusy:
            # The main thread can't quit while something blocks it.
            self.write_results()
            os._exit(1)

    def run_script(self) -> None:
        self.results["reason"] = "The script finished"

        with open(self.args.script, "rb") as f:
            code = compile(f.read(), self.args.script, "exec")

        exec(code, {"__name__": "__main__", "__file__": self.args.script, "renpy": renpy.exports})

    def play(self) -> None:
        self.results["reason"] = f"Reached {self.args.steps} steps"

        for _ in range(self.args.steps):
            if not remote.run(self.step, timeout=TIMEOUT, interacting=True):
                self.results["reason"] = "The game ended"
                break

            time.sleep(self.args.delay)

    def step(self) -> bool:
        """Continue, and return false once the game has ended."""
        if renpy.store._restart:
            return False

        self.results["steps"] += 1

        if renpy.store.main_menu:
            return remote.jump("start")

        label = state_inspector.get_current_label()

        if label is not None and label not in self.results["labels"]:
            self.results["labels"].append(label)

        for _, _, entry in remote.get_choices():
            if remote.run_action(entry.action):
                return True

        remote.advance()
        return True

    def quit(self) -> None:
        raise renpy.game.QuitException(status=0 if self.results["success"] else 1)

    def on_exception(self, exception: Exception) -> None:
        """Report an error in the game, and quit."""
        te = renpy.error.report_exception(exception, editor=False)
        self.results.update(success=False, reason="The game raised an exception", error=te.simple)
        self.quit()

    def write_results(self) -> None:
        if self.written or not (self.args.output or self.args.auto_advance or self.args.script):
            return

        self.written = True

        if self.args.format == "json":
            text = json.dumps(self.results, indent=2)
        else:
            text = "\n".join(f"{name.capitalize()}: {value}" for name, value in self.results.items())

        cli.write_output(text, self.args.output)
