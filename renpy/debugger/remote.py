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

import threading
import time
from collections import deque

import renpy

CONTROL = object()


class GameBusy(Exception):
    pass


class Call:
    def __init__(self, function):
        self.function = function
        self.done = threading.Event()
        self.started = False
        self.result = None
        self.exception = None

    def run(self):
        try:
            self.result = self.function()
        except BaseException as e:
            if is_control_exception(e):
                self.result = CONTROL
                raise

            self.exception = e
        finally:
            self.done.set()


calls_lock = threading.Lock()
calls = deque()
_running_depth = 0
_wake_events: set[threading.Event] = set()


def add_wake_event(event: threading.Event) -> None:
    with calls_lock:
        _wake_events.add(event)
        has_calls = bool(calls)
    if has_calls:
        event.set()


def remove_wake_event(event: threading.Event) -> None:
    with calls_lock:
        _wake_events.discard(event)


def is_control_exception(exception):
    return not isinstance(exception, Exception) or isinstance(
        exception, (*renpy.game.CONTROL_EXCEPTIONS, renpy.display.core.EndInteraction)
    )


def _schedule_run_calls(interface):
    should_post = False
    with interface.invoke_lock:
        if RUN_CALLS not in interface.invoke_queue:
            interface.invoke_queue.append(RUN_CALLS)
            should_post = True
    if should_post:
        interface.post_time_event()


def run_calls():
    global _running_depth

    with calls_lock:
        _running_depth += 1

    try:
        while True:
            with calls_lock:
                if not calls:
                    return
                call = calls.popleft()
                call.started = True

            call.run()
    finally:
        with calls_lock:
            _running_depth = max(0, _running_depth - 1)
            pending = bool(calls) and _running_depth == 0
        if pending and (interface := renpy.display.interface) is not None:
            _schedule_run_calls(interface)


def reset():
    """
    Clears queued calls across a full script reload so waiting threads do not
    hang or run stale callbacks against the new session.
    """

    global _running_depth

    with calls_lock:
        pending = list(calls)
        calls.clear()
        _running_depth = 0

    for call in pending:
        call.exception = GameBusy("The game reloaded.")
        call.done.set()


RUN_CALLS = (run_calls, (), {})


def run(function, timeout=5.0):
    """
    Runs `function` on the main thread and returns its result. If the game
    does not process the queue within `timeout` seconds, raises GameBusy.
    """

    if threading.current_thread() is threading.main_thread():
        return function()

    call = Call(function)
    with calls_lock:
        calls.append(call)
        wakes = tuple(_wake_events)
    for event in wakes:
        event.set()
    deadline = time.monotonic() + timeout

    while not call.done.is_set():
        interface = renpy.display.interface

        if interface is not None:
            with calls_lock:
                queued = not call.started
            if queued:
                _schedule_run_calls(interface)

        remaining = deadline - time.monotonic()
        if remaining > 0:
            call.done.wait(min(0.02, remaining))
            continue

        with calls_lock:
            if call.started:
                removed = False
            else:
                try:
                    calls.remove(call)
                    removed = True
                except ValueError:
                    removed = False

        if not removed:
            # The main thread already popped this call; give it time to finish.
            call.done.wait(min(max(0.05, timeout), 1.0))

        if not call.done.is_set():
            raise GameBusy("The game is busy.")

    if call.exception is not None:
        raise call.exception

    return call.result
