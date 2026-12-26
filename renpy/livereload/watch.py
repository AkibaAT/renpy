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


"""Finds out about changed files from the operating system."""

import ctypes
import os
import select
import struct
import sys

import renpy

IN_CLOSE_WRITE = 0x00000008
IN_MOVED_FROM = 0x00000040
IN_MOVED_TO = 0x00000080
IN_CREATE = 0x00000100
IN_DELETE = 0x00000200
IN_Q_OVERFLOW = 0x00004000
IN_ISDIR = 0x40000000

CHANGES = IN_CLOSE_WRITE | IN_MOVED_FROM | IN_MOVED_TO | IN_CREATE | IN_DELETE

# The watch, kind of change, cookie, and name length.
EVENT = "iIII"


class Watch:
    """Watches directories using inotify. Only the autoreload thread waits."""

    def __init__(self) -> None:
        self.libc = ctypes.CDLL(None, use_errno=True)
        self.fd: int = self.libc.inotify_init1(os.O_CLOEXEC | os.O_NONBLOCK)

        if self.fd < 0:
            raise OSError(ctypes.get_errno(), "inotify_init1 failed")

        self.wake_fd = os.eventfd(0, os.EFD_CLOEXEC | os.EFD_NONBLOCK)

        self.poll = select.poll()
        self.poll.register(self.fd, select.POLLIN)
        self.poll.register(self.wake_fd, select.POLLIN)

        self.directories: dict[int, str] = {}

        # False once a change has gone unreported.
        self.reliable = True

    def add(self, directory: str) -> None:
        watch = self.libc.inotify_add_watch(self.fd, os.fsencode(directory), CHANGES)

        if watch < 0:
            self.reliable = False
        else:
            self.directories[watch] = directory

    def wait(self, timeout: float) -> tuple[set[str], bool]:
        """
        Waits for changed files, and whether to check directories.
        """

        files: set[str] = set()
        directories = False

        for fd, _event in self.poll.poll(1000 * timeout):
            if fd == self.wake_fd:
                os.eventfd_read(self.wake_fd)
                continue

            data = os.read(self.fd, 65536)
            position = 0

            while position < len(data):
                watch, mask, _cookie, length = struct.unpack_from(EVENT, data, position)
                position += struct.calcsize(EVENT)
                name = os.fsdecode(data[position : position + length].rstrip(b"\0"))
                position += length

                if mask & (IN_ISDIR | IN_Q_OVERFLOW):
                    directories = True
                elif watch in self.directories:
                    files.add(self.directories[watch] + "/" + name)

        return files, directories

    def has_changes(self) -> bool:
        """True if wait would return at once."""
        return bool(self.poll.poll(0))

    def wake(self) -> None:
        """Ends the current wait, from any thread."""
        os.eventfd_write(self.wake_fd, 1)

    def close(self) -> None:
        os.close(self.wake_fd)
        os.close(self.fd)


def start() -> Watch | None:
    """The shared watch, or None if files must be polled."""

    if not sys.platform.startswith("linux") or renpy.android:
        return None

    watch = renpy.session.get("_live_reload_watch")

    if watch is None:
        try:
            watch = renpy.session["_live_reload_watch"] = Watch()
        except (AttributeError, OSError):
            renpy.livereload.log("polling for changes, as inotify isn't available.")
            return None

    watch.reliable = True

    return watch


def close() -> None:
    """Closes the watch once edits aren't looked for."""

    if (watch := renpy.session.pop("_live_reload_watch", None)) is not None:
        watch.close()
