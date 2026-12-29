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

"""
Tests for running callbacks on the main thread via renpy.debugger.remote.
"""

import threading
from types import SimpleNamespace

import pytest

import renpy
from renpy.debugger import remote


@pytest.fixture
def main_thread(mocker):
    """Provides a fake interface with a synchronized invoke queue."""

    interface = SimpleNamespace(invoke_queue=[], invoke_lock=threading.Lock(), post_time_event=lambda: None)
    mocker.patch.object(renpy.display, "interface", interface)
    remote.calls.clear()
    try:
        yield interface
    finally:
        remote.calls.clear()


def run_in_thread(function):
    results = []

    def run():
        try:
            results.append(function())
        except Exception as e:
            results.append(e)

    thread = threading.Thread(target=run)
    thread.start()
    return thread, results


def run_calls_until_done(thread, timeout=10.0):
    import time

    deadline = time.monotonic() + timeout
    while thread.is_alive():
        if time.monotonic() >= deadline:
            pytest.fail("remote.run_calls loop timed out")
        remote.run_calls()
        time.sleep(0.001)


def test_run_on_main_thread(main_thread):
    """remote.run executes the callable on the main thread."""

    thread, results = run_in_thread(lambda: remote.run(threading.current_thread))

    run_calls_until_done(thread)

    assert results == [threading.main_thread()]
    assert main_thread.invoke_queue.count(remote.RUN_CALLS) == 1


def test_run_raises_errors(main_thread):
    """Exceptions raised on the main thread propagate back to the caller."""

    thread, results = run_in_thread(lambda: remote.run(lambda: 1 / 0))

    run_calls_until_done(thread)

    assert isinstance(results[0], ZeroDivisionError)


def test_run_gives_up(main_thread):
    """
    Calls time out and are removed from the queue when the main thread does not pump them.
    """

    thread, results = run_in_thread(lambda: remote.run(lambda: 1, timeout=0.1))
    thread.join()

    assert isinstance(results[0], remote.GameBusy)
    assert not remote.calls


def test_run_reports_control_exceptions(main_thread):
    """
    Control exceptions propagate on the main thread while the waiting caller
    receives remote.CONTROL instead of colliding with normal return values.
    """

    def jump():
        raise renpy.game.JumpException("start")

    thread, results = run_in_thread(lambda: remote.run(jump))

    with pytest.raises(renpy.game.JumpException):
        run_calls_until_done(thread)

    thread.join()
    assert results == [remote.CONTROL]


def test_run_schedules_reentrantly_during_nested_run_calls(main_thread):
    """remote.run() still schedules RUN_CALLS when invoked while another call is executing on the main thread."""

    entered = threading.Event()
    nested_done = threading.Event()
    nested_results = []

    def outer():
        entered.set()
        assert nested_done.wait(5.0)
        return "outer"

    t_outer, outer_results = run_in_thread(lambda: remote.run(outer))

    # Wait for outer to be queued, then simulate nested pumping inside outer().
    import time

    deadline = time.monotonic() + 5.0
    while not remote.calls and time.monotonic() < deadline:
        time.sleep(0.001)

    def pump_nested():
        assert entered.wait(5.0)
        # Queue a nested call while _running_depth > 0.
        main_thread.invoke_queue.clear()
        t_inner, inner_res = run_in_thread(lambda: remote.run(lambda: "inner", timeout=2.0))
        d = time.monotonic() + 2.0
        while remote.RUN_CALLS not in main_thread.invoke_queue and time.monotonic() < d:
            time.sleep(0.001)
        assert remote.RUN_CALLS in main_thread.invoke_queue
        remote.run_calls()
        t_inner.join(timeout=2.0)
        nested_results.extend(inner_res)
        nested_done.set()

    helper = threading.Thread(target=pump_nested)
    helper.start()
    remote.run_calls()
    helper.join(timeout=5.0)
    t_outer.join(timeout=5.0)

    assert outer_results == ["outer"]
    assert nested_results == ["inner"]


def test_wake_event_notifies_immediately(main_thread):
    """Adding a wake event lets pause loops wake without polling delay when remote.run() queues a call."""

    wake = threading.Event()
    remote.add_wake_event(wake)
    try:
        thread, results = run_in_thread(lambda: remote.run(lambda: 42, timeout=2.0))
        assert wake.wait(1.0)
        remote.run_calls()
        thread.join(timeout=2.0)
        assert results == [42]
    finally:
        remote.remove_wake_event(wake)
