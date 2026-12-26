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


"""Tests that shown images are decoded while the game reloads."""

import types

import pytest

import renpy
from renpy.display import im
from renpy.livereload import images


@pytest.fixture
def decode(mocker, tmp_path):
    """Returns a function that decodes an image."""

    path = tmp_path / "dot.png"

    surface = renpy.pygame.Surface((3, 2), renpy.pygame.SRCALPHA, 32)
    surface.fill((255, 0, 0, 255))
    renpy.pygame.image.save(surface, str(path))

    mocker.patch.object(renpy, "session", {})
    mocker.patch.object(renpy, "autoreload", True)
    mocker.patch.object(renpy.loader, "load", lambda name, directory=None: renpy.loader.open_file(str(path), "rb"))
    mocker.patch.object(images, "shown_files", return_value=["dot.png"])

    def decode():
        images.decode_shown()
        return path

    return decode


def test_a_shown_image_is_ready_after_the_reload(decode):
    """It can be taken once, as surfaces can be changed."""

    path = decode()

    with renpy.loader.open_file(str(path), "rb") as f:
        surface = images.take(f)
        assert surface.get_size() == (3, 2)
        assert tuple(surface.get_at((0, 0))) == (255, 0, 0, 255)
        assert images.take(f) is None


def test_a_changed_image_is_read_again(decode):
    """The file can be saved while the game reloads."""

    path = decode()
    path.write_bytes(path.read_bytes() + b"\0")

    with renpy.loader.open_file(str(path), "rb") as f:
        assert images.take(f) is None


def test_a_broken_image_is_read_again(decode, mocker, tmp_path):
    """Loading it reports the error."""

    broken = tmp_path / "broken.png"
    broken.write_bytes(b"not an image")
    mocker.patch.object(renpy.loader, "load", lambda name, directory=None: renpy.loader.open_file(str(broken), "rb"))
    decode()

    with renpy.loader.open_file(str(broken), "rb") as f:
        assert images.take(f) is None


def test_files_in_archives_are_not_identified():
    """Their name is the archive's."""

    assert images.key(types.SimpleNamespace(read=lambda: b"")) is None


def test_images_drawn_last_come_first(mocker):
    """Images that were only predicted aren't decoded."""

    cache = types.SimpleNamespace(cache={})
    mocker.patch.object(im, "cache", cache)
    mocker.patch.object(renpy.livereload.definitions, "displayables", return_value=[])

    for time, (name, drawn) in enumerate([("old.png", True), ("predicted.png", False), ("new.png", True)]):
        image = im.Image(name)
        cache.cache[image] = types.SimpleNamespace(what=image, time=time, drawn=drawn)

    assert images.shown_files() == ["new.png", "old.png"]
