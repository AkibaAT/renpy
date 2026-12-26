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


"""Decodes the images that are shown while the game reloads."""

import io
import os
from concurrent.futures import Future, ThreadPoolExecutor
from typing import Any

import renpy
from renpy.livereload import definitions

# This outlives a reload, as it's in renpy.session.
DECODING = "_live_reload_images"

# Decoded images use a lot of memory.
MAX_IMAGES = 16

type Key = tuple[str, int, int, int]


def key(f: Any) -> Key | None:
    """Identifies a file's version, or None inside an archive."""

    try:
        st = os.stat(name := f.name)
    except (AttributeError, OSError, TypeError):
        return None

    return name, st.st_mtime_ns, st.st_size, st.st_ino


def shown_files() -> list[str]:
    """The image files on the screen, then those shown last."""

    loaded = dict(renpy.display.im.cache.cache)
    rv: dict[str, None] = {}

    def visit(d: Any) -> None:
        if isinstance(d, renpy.display.im.Image) and not d.is_svg:
            image = d.get_oversampled_image()

            if image in loaded:
                rv[image.filename] = None

    for _context, entry in definitions.displayables():
        entry.displayable.visit_all(visit)

    # Transitions draw images that aren't in the scene.
    for ce in sorted(loaded.values(), key=lambda ce: -ce.time):
        if ce.drawn and isinstance(ce.what, renpy.display.im.Image) and not ce.what.is_svg:
            rv[ce.what.filename] = None

    return list(rv)[:MAX_IMAGES]


def decode_shown() -> None:
    """Starts decoding images, so they're ready to be shown again."""

    renpy.session.pop(DECODING, None)

    if not renpy.livereload.active() or renpy.config.file_open_callback:
        return

    decoding: dict[Key, Future[Any]] = {}
    pool = ThreadPoolExecutor(max(1, min(4, (os.cpu_count() or 1) - 1)), "live_reload_decode")

    for fn in shown_files():
        if fn.rpartition(".")[2].lower() not in renpy.display.pgrender.safe_formats:
            continue

        try:
            with renpy.loader.load(fn, directory="images") as f:
                if (k := key(f)) is not None:
                    decoding[k] = pool.submit(renpy.pygame.image.load, io.BytesIO(f.read()), fn)
        except OSError:
            continue

    pool.shutdown(wait=False)
    renpy.session[DECODING] = decoding


def take(f: Any) -> Any:
    """The decoded image, or None if it must be read."""

    if not (decoding := renpy.session.get(DECODING)):
        return None

    if (k := key(f)) is None or (future := decoding.pop(k, None)) is None:
        return None

    try:
        return renpy.display.pgrender.copy_surface_unscaled(future.result())
    except Exception:
        return None


def forget() -> None:
    """Frees the images that weren't shown again."""
    renpy.session.pop(DECODING, None)
