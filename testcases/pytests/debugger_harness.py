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

"""A script that runs under the debugger without a window."""

import threading
from types import SimpleNamespace

import renpy
from renpy.debugger.core import DebuggerCore, DebuggerState

SCRIPT = """\
label start:
    $ count = 0
    call add
    $ after = count
    return

label add:
    $ count = increase(count)
    $ items.append(count)
    return

label loop:
    $ count = 0
label again:
    $ count += 1
    if count < 5:
        jump again
    return

label broken:
    $ caught()
    $ 1 / 0
    return

label closure:
    $ closed = close_over()
    return

init python:
    def close_over():
        total = 1

        def get_total():
            return total

        return get_total()

    def increase(value):
        step = 1
        value += step
        return value

    def caught():
        try:
            raise KeyError("caught")
        except KeyError:
            pass
"""


def line(text):
    """Returns the number of the first line that contains `text`."""

    return next(i for i, l in enumerate(SCRIPT.splitlines(), 1) if text in l)


class Game:
    is_connected = True

    def __init__(self, path):
        self.path = str(path)
        self.stops = []
        self.output = []
        self.actions = []
        self.debugger = DebuggerCore()
        self.debugger.attach(self)

    def send_event(self, event, body):
        if event == "output":
            self.output.append(body["output"])
        elif event == "stopped":
            frame = self.debugger.get_stack_trace()[0]
            self.stops.append((body["reason"], frame["line"]))
            action = self.actions.pop(0) if self.actions else self.debugger.resume
            action()
            if self.debugger.state == DebuggerState.PAUSED:
                self.debugger.resume()

    def set_breakpoints(self, *lines, **options):
        return self.debugger.set_breakpoints(self.path, [{"line": i, **options} for i in lines])

    def step(self, mode):
        self.actions.append(lambda: self.debugger.step(mode))

    def run(self, label):
        """Runs a label until it returns and returns the stops."""

        context = renpy.game.context()
        context.goto_label(label)
        context.run()
        return self.stops


def make_game(mocker, tmp_path):
    """Yields a minimal game and debugger for testing."""

    path = tmp_path / "game" / "script.rpy"
    path.parent.mkdir()
    path.write_text(SCRIPT)

    mocker.patch.object(renpy.config, "basedir", str(tmp_path))
    mocker.patch.object(renpy.config, "gamedir", str(path.parent))
    mocker.patch.object(
        renpy.display,
        "interface",
        SimpleNamespace(invoke_queue=[], invoke_lock=threading.Lock(), post_time_event=lambda: None),
    )
    mocker.patch.object(renpy.game, "log", renpy.rollback.RollbackLog())
    mocker.patch.object(renpy.game, "contexts", [renpy.execution.Context(False)])
    mocker.patch.object(renpy.error, "report_exception")
    mocker.patch.dict(renpy.python.store_dicts["store"], items=[], _begin_rollback=False)

    mocker.patch.object(renpy.game, "script", None)
    mocker.patch.object(renpy.game, "args", SimpleNamespace(compile=False, command="test"))
    mocker.patch.object(renpy.script.Script, "scan_script_files")
    renpy.debugger.script_index.forget_index()
    script = renpy.script.Script()

    _, initcode = script.load_string("game/script.rpy", SCRIPT)
    script.update_bytecode()

    for _, node in initcode:
        node.execute_init()

    game = Game(path)
    yield game
    game.debugger.shutdown()
    renpy.debugger.script_index.forget_index()
