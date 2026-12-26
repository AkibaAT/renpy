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


import threading
import types

import pytest

import renpy
from renpy import remote


@pytest.fixture
def main_thread(monkeypatch):
    """Has an interface that never runs anything by itself."""
    interface = types.SimpleNamespace(invoke_queue=[], post_time_event=lambda: None)
    monkeypatch.setattr(renpy.display, "interface", interface)
    remote.calls.clear()
    return interface


def run_in_thread(function):
    """Run a function on another thread, and collect its result."""
    results = []

    def run():
        try:
            results.append(function())
        except Exception as e:
            results.append(e)

    thread = threading.Thread(target=run)
    thread.start()
    return thread, results


def test_run_on_main_thread(main_thread):
    thread, results = run_in_thread(lambda: remote.run(threading.current_thread))

    while thread.is_alive():
        remote.run_calls()

    assert results == [threading.main_thread()]
    assert main_thread.invoke_queue.count(remote.RUN_CALLS) <= 1


def test_run_raises_errors(main_thread):
    thread, results = run_in_thread(lambda: remote.run(lambda: 1 / 0))

    while thread.is_alive():
        remote.run_calls()

    assert isinstance(results[0], ZeroDivisionError)


def test_run_gives_up(main_thread):
    thread, results = run_in_thread(lambda: remote.run(lambda: 1, timeout=0.1, interacting=True))

    while thread.is_alive():
        remote.run_calls(interacting=False)

    assert isinstance(results[0], remote.GameBusy)
    assert not remote.calls


def test_run_reports_control_exceptions(main_thread):
    def jump():
        raise renpy.game.JumpException("start")

    thread, results = run_in_thread(lambda: remote.run(jump))

    with pytest.raises(renpy.game.JumpException):
        while thread.is_alive():
            remote.run_calls()

    thread.join()
    assert results == [True]
