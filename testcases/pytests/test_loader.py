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


"""
Tests for renpy.loader: availability checks for renamed files, the directories searched when a file is loaded by
name, and finding files that change while the game runs.
"""

import threading
import time
from types import SimpleNamespace

import pytest

import renpy
from renpy import loader

################################################################################
# Renamed files
################################################################################


@pytest.fixture
def loader_state(mocker):
    """
    Isolates the loader from real game files. The rename table is set to old.png -> new.png, the loader
    caches and archive lists are emptied, and load_core is patched to fail, so any availability check that
    opens a file fails the test instead of touching the disk.
    """

    mocker.patch.object(renpy.config, "renamed_files", {"old.png": "new.png"})
    mocker.patch.object(loader, "lower_map", {})
    mocker.patch.object(loader, "loadable_cache", {})
    mocker.patch.object(loader, "apks", [])
    mocker.patch.object(loader, "archives", [])
    mocker.patch.object(loader, "remote_files", {})
    mocker.patch.object(loader, "load_core", side_effect=AssertionError("availability check opened a file"))


@pytest.mark.usefixtures("loader_state")
def test_local_rename_checks_availability_and_uses_target_cache(mocker):
    """
    A renamed file is available when its target is, and the answer is cached under the target name.
    Both spellings of the old name resolve through the rename table (case-insensitively), but the target
    is only checked once.
    """

    transfn = mocker.patch.object(loader, "transfn", return_value="new.png")
    assert loader.loadable_core("OLD.png") is True
    assert loader.loadable_core("old.png") is True
    transfn.assert_called_once_with("new.png")
    mocker.stop(transfn)

    assert loader.loadable_cache["new.png"] is True


@pytest.mark.usefixtures("loader_state")
def test_missing_target_returns_false(mocker):
    """
    When the renamed target can't be found, the renamed file is reported unavailable and that result is
    cached under the target name, so a repeated check doesn't look again.
    """

    transfn = mocker.patch.object(loader, "transfn", side_effect=FileNotFoundError)
    assert loader.loadable_core("old.png") is False
    assert loader.loadable_core("old.png") is False
    mocker.stop(transfn)

    assert loader.loadable_cache["new.png"] is False


@pytest.mark.usefixtures("loader_state")
def test_remote_target_is_available_without_download(mocker):
    """
    A renamed target listed in remote_files counts as available without being downloaded. The file is
    absent locally (transfn raises), and load_core is patched to fail, so a download attempt would fail
    the test.
    """

    loader.remote_files["new.png"] = {"type": "image", "size": 100}
    mocker.patch.object(loader, "transfn", side_effect=FileNotFoundError)
    assert loader.loadable_core("old.png")
    assert loader.loadable_core("old.png")


@pytest.mark.usefixtures("loader_state")
def test_chained_renames_use_cached_final_target(mocker):
    """
    When the renamed target has a cached result, a chain of renames resolves to the final target and uses
    that cache entry, so the file system is never checked.
    """

    renpy.config.renamed_files["new.png"] = "final.png"
    loader.loadable_cache["final.png"] = True
    transfn = mocker.patch.object(loader, "transfn")
    assert loader.loadable_core("old.png") is True
    transfn.assert_not_called()


################################################################################
# Search prefixes
################################################################################


@pytest.fixture
def loader_config(mocker):
    """
    Gives the tests a known search path and no language. search_prefixes is reduced to the game directory, so each
    expected list shows only what the directory argument adds.
    """

    mocker.patch.object(renpy.config, "search_prefixes", [""])
    mocker.patch.object(renpy.config, "tl_directory", "tl")
    mocker.patch.object(renpy.config, "add_to_special_directories", True)
    mocker.patch.object(renpy.config, "loadable_callback", None)
    mocker.patch.object(renpy.config, "audio_directories", ["audio"])
    mocker.patch.object(renpy.config, "image_directories", ["images"])
    mocker.patch.object(
        renpy.config, "special_directory_map", {"images": ["images"], "audio": ["audio"], "fonts": ["fonts"]}
    )
    mocker.patch.object(renpy.game, "preferences", SimpleNamespace(language=None))


@pytest.mark.parametrize(
    "directory,variable",
    [
        ("audio", "audio_directories"),
        ("images", "image_directories"),
    ],
)
@pytest.mark.usefixtures("loader_config")
def test_configured_directories_follow_mapped(mocker, directory, variable):
    """
    Configured directories are searched after the mapped ones, so a file found before this feature existed still
    resolves to the same path.
    """

    mocker.patch.object(renpy.config, variable, ["common/" + directory, "full/" + directory])

    assert loader.get_prefixes(tl=False, directory=directory) == [
        "",
        directory + "/",
        "common/" + directory + "/",
        "full/" + directory + "/",
    ]


@pytest.mark.usefixtures("loader_config")
def test_directories_are_normalized_and_deduplicated(mocker):
    """
    Slashes are stripped as the namespace scan does, and a directory that is listed twice, or is also a mapped
    directory, is only searched once.
    """

    mocker.patch.object(renpy.config, "audio_directories", ["/audio/", "full/audio/", "full/audio"])

    assert loader.get_prefixes(tl=False, directory="audio") == ["", "audio/", "full/audio/"]


@pytest.mark.usefixtures("loader_config")
def test_empty_list_keeps_mapped_directories(mocker):
    """
    Games declaring older compatibility have an empty list, and must still search the mapped directory as before.
    """

    mocker.patch.object(renpy.config, "audio_directories", [])

    assert loader.get_prefixes(tl=False, directory="audio") == ["", "audio/"]


@pytest.mark.usefixtures("loader_config")
def test_other_directories_are_unaffected(mocker):
    """
    Only audio and images have a matching variable. Fonts and unmapped names search what they always did, and neither
    variable leaks into them.
    """

    mocker.patch.object(renpy.config, "audio_directories", ["full/audio"])
    mocker.patch.object(renpy.config, "image_directories", ["full/images"])

    assert loader.get_prefixes(tl=False, directory="fonts") == ["", "fonts/"]
    assert loader.get_prefixes(tl=False, directory="other") == ["", "other/"]
    assert loader.get_prefixes(tl=False) == [""]


@pytest.mark.usefixtures("loader_config")
def test_special_directory_map_keeps_priority(mocker):
    """
    A customized special_directory_map is searched first, in its own order, and its entries are not repeated.
    """

    mocker.patch.dict(renpy.config.special_directory_map, {"audio": ["first", "full/audio"]})
    mocker.patch.object(renpy.config, "audio_directories", ["full/audio", "last"])

    assert loader.get_prefixes(tl=False, directory="audio") == ["", "first/", "full/audio/", "last/"]


@pytest.mark.usefixtures("loader_config")
def test_special_directory_map_is_not_modified(mocker):
    """
    Lookups must not write the configured directories back into the map, as config can't change after init.
    """

    mocker.patch.object(renpy.config, "audio_directories", ["full/audio"])

    loader.get_prefixes(tl=False, directory="audio")

    assert renpy.config.special_directory_map["audio"] == ["audio"]


@pytest.mark.usefixtures("loader_config")
def test_configured_directories_get_translated_prefixes(mocker):
    """
    A translated copy of a file in a configured directory takes priority over the original, as in a mapped directory.
    """

    mocker.patch.object(renpy.game, "preferences", SimpleNamespace(language="french"))
    mocker.patch.object(renpy.config, "audio_directories", ["full/audio"])

    assert loader.get_prefixes(directory="audio") == [
        "tl/french/",
        "",
        "tl/french/audio/",
        "audio/",
        "tl/french/full/audio/",
        "full/audio/",
    ]


@pytest.mark.usefixtures("loader_config")
def test_compatibility_variable_disables_search(mocker):
    """
    With config.add_to_special_directories False, as for games declaring compatibility with Ren'Py 8.5 or earlier, only
    the mapped directories are searched, even when the game sets the lists itself.
    """

    mocker.patch.object(renpy.config, "add_to_special_directories", False)
    mocker.patch.object(renpy.config, "audio_directories", ["full/audio"])
    mocker.patch.object(renpy.config, "image_directories", ["full/images"])

    assert loader.get_prefixes(tl=False, directory="audio") == ["", "audio/"]
    assert loader.get_prefixes(tl=False, directory="images") == ["", "images/"]


################################################################################
# Autoreload
################################################################################


@pytest.fixture
def autoreload(mocker, tmp_path):
    """
    Runs the autoreload thread against a temporary game directory and returns
    a helper that waits for a changed file to be queued for reload.
    """

    script = tmp_path / "a.rpy"
    script.write_text("label start:\n")

    found = threading.Event()
    mocker.patch.object(renpy, "autoreload", True)
    mocker.patch.object(renpy.config, "gamedir", str(tmp_path))
    mocker.patch.object(renpy.config, "commondir", None)
    mocker.patch.object(renpy.display, "interface", SimpleNamespace(started=True, post_time_event=found.set))
    mocker.patch.object(renpy.livereload, "idle_start", 0.0)

    for name in ("auto_mtimes", "auto_directories"):
        mocker.patch.object(loader, name, {})

    for name in ("needs_autoreload", "auto_quit_flag", "auto_thread", "auto_start_time"):
        mocker.patch.object(loader, name, getattr(loader, name))

    loader.add_auto(str(script))
    loader.auto_init()

    try:
        def wait(path):
            deadline = time.monotonic() + 10
            norm_path = str(path).replace("\\", "/")

            while norm_path not in loader.needs_autoreload:
                assert found.wait(max(deadline - time.monotonic(), 0)), "the change wasn't found"
                found.clear()

        # The thread has looked through the directory once it's known.
        scan_deadline = time.monotonic() + 10
        norm_tmp = str(tmp_path).replace("\\", "/")
        while norm_tmp not in loader.auto_directories:
            assert time.monotonic() < scan_deadline, "autoreload thread did not scan directory"
            time.sleep(0.001)

        yield wait
    finally:
        loader.auto_quit()


def test_autoreload_finds_an_edited_script(autoreload, tmp_path):
    """
    Editing an existing script queues it for autoreload.
    """

    (tmp_path / "a.rpy").write_text("label start:\n    pass\n")
    autoreload(tmp_path / "a.rpy")


def test_autoreload_finds_a_new_script_in_a_new_directory(autoreload, tmp_path):
    """
    Creating a script inside a new subdirectory queues it for autoreload.
    """

    (tmp_path / "chapters").mkdir()
    (tmp_path / "chapters" / "b.rpy").write_text("label second:\n")
    autoreload(tmp_path / "chapters" / "b.rpy")


def test_autoreload_waits_for_an_emptied_script_to_be_written(autoreload, tmp_path, mocker):
    """
    Some editors truncate a script file before writing the new contents, so
    autoreload waits for the file to settle instead of reloading it empty.
    """

    checked = threading.Event()
    orig_settle = loader.auto_settle

    def tracking_settle(fn):
        checked.set()
        orig_settle(fn)

    mocker.patch.object(loader, "auto_settle", tracking_settle)

    script = tmp_path / "a.rpy"
    script.write_text("")
    assert checked.wait(5), "autoreload did not inspect the emptied script"
    assert not loader.needs_autoreload

    script.write_text("label start:\n    pass\n")
    autoreload(script)


def test_auto_check_directory_handles_symlink_cycles(mocker, tmp_path):
    """
    A symlink cycle inside a watched directory terminates cleanly instead of
    raising RecursionError.
    """

    mocker.patch.object(loader, "auto_directories", {})

    sub = tmp_path / "sub"
    sub.mkdir()
    loop = sub / "loop"
    loop.symlink_to(tmp_path)

    loader.auto_check_directory(str(tmp_path))
    assert str(tmp_path) in loader.auto_directories


def test_auto_check_returns_false_on_stale_snapshot(mocker, tmp_path):
    """
    auto_check returns False and does not post a time event when auto_mtimes
    already caught up before auto_lock was acquired.
    """

    script = tmp_path / "a.rpy"
    script.write_text("label start:\n")
    current = loader.auto_mtime(str(script))
    interface = SimpleNamespace(post_time_event=mocker.Mock())
    mocker.patch.object(renpy.display, "interface", interface)
    mocker.patch.object(loader, "auto_mtimes", {str(script): current})
    mocker.patch.object(loader, "needs_autoreload", set())

    assert loader.auto_check([(str(script), current - 1.0)], settle=False) is False
    interface.post_time_event.assert_not_called()
    assert loader.needs_autoreload == set()


def test_only_files_outside_the_common_directory_are_watched(mocker, tmp_path):
    """
    Files in commondir are ignored while sibling directories sharing its prefix
    are still watched.
    """

    mocker.patch.object(renpy, "autoreload", True)
    mocker.patch.object(renpy.config, "commondir", str(tmp_path / "common"))
    mocker.patch.object(loader, "auto_mtimes", {})

    for name in ("common", "common_other"):
        (tmp_path / name).mkdir()
        (tmp_path / name / "a.rpy").write_text("")
        loader.add_auto(str(tmp_path / name / "a.rpy"))

    assert list(loader.auto_mtimes) == [f"{str(tmp_path).replace(chr(92), '/')}/common_other/a.rpy"]


def test_auto_list_directory_skips_only_root_cache_and_saves(mocker, tmp_path):
    gamedir = tmp_path / "game"
    (gamedir / "saves").mkdir(parents=True)
    (gamedir / "cache").mkdir()
    (gamedir / "ui" / "saves").mkdir(parents=True)
    mocker.patch.object(renpy.config, "gamedir", str(gamedir))

    _scripts, root_dirs = loader.auto_list_directory(str(gamedir))
    assert str(gamedir / "saves") not in root_dirs
    assert str(gamedir / "cache") not in root_dirs
    assert str(gamedir / "ui") in root_dirs

    _scripts, nested_dirs = loader.auto_list_directory(str(gamedir / "ui"))
    assert str(gamedir / "ui" / "saves") in nested_dirs


def test_auto_list_directory_excludes_windows_cache_and_saves(mocker, tmp_path):
    """auto_list_directory skips cache and saves even when gamedir uses Windows backslashes."""

    gamedir = tmp_path / "game"
    (gamedir / "cache").mkdir(parents=True)
    (gamedir / "saves").mkdir(parents=True)
    (gamedir / "scripts").mkdir(parents=True)
    (gamedir / "script.rpy").write_text("label start:\n    return\n")

    win_gamedir = str(gamedir).replace("/", "\\")
    mocker.patch.object(renpy.config, "gamedir", win_gamedir)

    scripts, dirs = loader.auto_list_directory(str(gamedir))
    assert not any(d.endswith(("/cache", "/saves")) for d in dirs)
    assert any(d.endswith("/scripts") for d in dirs)
    assert "script.rpy" in scripts


def test_check_file_queues_modified_script_synchronously(mocker, tmp_path):
    """check_file() synchronously detects a disk mtime change and enqueues it for check_autoreload()."""

    script = tmp_path / "a.rpy"
    script.write_text("label start:\n")
    norm = str(script).replace("\\", "/")
    old_mtime = loader.auto_mtime(norm) - 10.0

    mocker.patch.object(loader, "auto_mtimes", {norm: old_mtime})
    mocker.patch.object(loader, "needs_autoreload", set())

    assert loader.has_changed(norm) is True
    assert loader.check_file(norm) is True
    assert norm in loader.needs_autoreload


def test_auto_add_script_respects_blacklist(mocker, tmp_path):
    """auto_add_script ignores files matching config.autoreload_blacklist."""

    script = tmp_path / "ignore.rpy"
    script.write_text("label start:\n")
    mocker.patch.object(renpy.config, "autoreload_blacklist", ["ignore.rpy"])
    mocker.patch.object(loader, "auto_mtimes", {})
    mocker.patch.object(loader, "needs_autoreload", set())

    loader.auto_add_script(str(script))
    assert not loader.needs_autoreload
