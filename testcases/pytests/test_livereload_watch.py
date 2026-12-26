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


"""Tests that the operating system reports changed files."""

import sys
import threading

import pytest

from renpy.livereload import watch

pytestmark = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="inotify is part of Linux")


@pytest.fixture
def watching(tmp_path):
    """A watch on an existing file's directory."""

    (tmp_path / "a.rpy").write_text("one")

    rv = watch.start()
    rv.add(str(tmp_path))
    yield rv
    watch.close()


def test_written_files_are_reported_once_closed(watching, tmp_path):
    """An open file can hold half a script."""

    with open(tmp_path / "a.rpy", "w") as f:
        f.write("two")
        f.flush()
        assert watching.wait(0.01) == (set(), False)

    assert watching.wait(5) == ({f"{tmp_path}/a.rpy"}, False)
    assert watching.wait(0.01) == (set(), False)


def test_files_moved_into_place_are_reported(watching, tmp_path):
    """Many editors move a new file over the previous one."""

    (tmp_path / "a.rpy.tmp").write_text("two")
    (tmp_path / "a.rpy.tmp").rename(tmp_path / "a.rpy")

    files, _directories = watching.wait(5)
    assert f"{tmp_path}/a.rpy" in files


def test_new_directories_have_to_be_checked(watching, tmp_path):
    """Only directories that were added are watched."""

    (tmp_path / "chapters").mkdir()

    _files, directories = watching.wait(5)
    assert directories


def test_wake_ends_the_wait(watching):
    """Reloading waits for the thread that watches files."""

    result = []
    thread = threading.Thread(target=lambda: result.append(watching.wait(60)))
    thread.start()
    watching.wake()
    thread.join(5)

    assert result == [(set(), False)]


def test_reloads_share_a_watch(watching, tmp_path):
    """Closing a watch takes longer than checking files."""

    watching.wake()
    watching.wait(5)
    (tmp_path / "a.rpy").write_text("two")

    assert watch.start() is watching
    assert watching.wait(5) == ({f"{tmp_path}/a.rpy"}, False)

    watch.close()
    other = watch.start()
    assert other is not watching


def test_a_directory_that_can_not_be_watched_is_unreliable(watching, tmp_path):
    """The system can run out of watches."""

    watching.add(str(tmp_path / "missing"))
    assert not watching.reliable
