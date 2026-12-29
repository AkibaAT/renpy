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

from typing import Callable, Literal

import renpy
import os
import os.path
import threading
import zlib
import re
import io
import unicodedata
import time
import pathlib

from renpy.pygame.iostream import IOPath, IOBuffer, IOSubFile

from renpy.compat.pickle import loads
from renpy.webloader import DownloadNeeded


# Physical Paths
def get_path(fn):
    """
    Returns the path to `fn` relative to the gamedir. If any of the directories
    leading to `fn` do not exist, tries to create them.

    This always returns a path, but the path may or may not be writable.
    """

    fn = os.path.join(renpy.config.gamedir, fn)
    dn = os.path.dirname(fn)

    try:
        if not os.path.exists(dn):
            os.makedirs(dn)
    except Exception:
        pass

    return fn


# Asset Loading

apks = []
game_apks = []
split_apks = []


def find_apks() -> None:
    """
    Finds APKs to load data from, and adds them to apks, game_apks, and
    split_apks.
    """

    if apks:
        return

    import android.apk  # type: ignore

    packs = [
        os.environ[i]
        for i in ["ANDROID_PACK_FF" + str(j + 1) for j in range(4)]
        if i in os.environ and os.environ[i].endswith(".apk")
    ]

    if renpy.config.renpy_base == renpy.config.basedir:
        # Read the game data from the APKs.

        apks.append(android.apk.APK(prefix="assets/x-game/"))
        game_apks.append(apks[-1])
        for i in packs:
            apks.append(android.apk.APK(apk=i, prefix="assets/game/"))
            game_apks.append(apks[-1])
            split_apks.append(apks[-1])

    apks.append(android.apk.APK(prefix="assets/x-renpy/x-common/"))
    for i in packs:
        apks.append(android.apk.APK(apk=i, prefix="assets/renpy/common/"))
        split_apks.append(apks[-1])


# Files on disk should be checked before archives. Otherwise, among
# other things, using a new version of bytecode.rpyb will break.
archives = []

# A map from lower-case filename to regular-case filename.
lower_map: dict[str, str] = {}


class ArchiveHandlers:
    def __init__(self):
        self.exts = {}
        self.peek = {}

    def append(self, handler):
        candidates = []
        header_sizes = []

        for header in handler.get_supported_headers():
            candidates.append((header, handler))
            header_sizes.append(len(header))

        peek = max(header_sizes)

        for ext in handler.get_supported_extensions():
            self.exts.setdefault(ext, []).extend(candidates)
            self.peek[ext] = max(self.peek.get(ext, 0), peek)

    def spec(self, ext):
        return self.peek[ext], self.exts[ext]


# A list containing archive handlers.
archive_handlers = ArchiveHandlers()


class RPAv3ArchiveHandler(object):
    """
    Archive handler handling RPAv3 archives.
    """

    archive_extension = ".rpa"

    @staticmethod
    def get_supported_extensions():
        return [".rpa"]

    @staticmethod
    def get_supported_headers():
        return [b"RPA-3.0 "]

    @staticmethod
    def read_index(infile):
        l = infile.read(40)
        offset = int(l[8:24], 16)
        key = int(l[25:33], 16)
        infile.seek(offset)
        index = loads(zlib.decompress(infile.read()))

        # Deobfuscate the index.
        for k in index.keys():
            if len(index[k][0]) == 2:
                index[k] = [(offset ^ key, dlen ^ key) for offset, dlen in index[k]]
            else:
                index_list = []

                for offset, dlen, start in index[k]:
                    if start:
                        if not isinstance(start, bytes):
                            start = start.encode("latin-1")

                        index_list.append((start,))

                    index_list.append((offset ^ key, dlen ^ key))

                index[k] = index_list

        return index


archive_handlers.append(RPAv3ArchiveHandler)


class RPAv2ArchiveHandler(object):
    """
    Archive handler handling RPAv2 archives.
    """

    archive_extension = ".rpa"

    @staticmethod
    def get_supported_extensions():
        return [".rpa"]

    @staticmethod
    def get_supported_headers():
        return [b"RPA-2.0 "]

    @staticmethod
    def read_index(infile):
        l = infile.read(24)
        offset = int(l[8:], 16)
        infile.seek(offset)
        index = loads(zlib.decompress(infile.read()))

        return index


archive_handlers.append(RPAv2ArchiveHandler)


class RPAv1ArchiveHandler(object):
    """
    Archive handler handling RPAv1 archives.
    """

    archive_extension = ".rpa"

    @staticmethod
    def get_supported_extensions():
        return [".rpi"]

    @staticmethod
    def get_supported_headers():
        return [b"\x78\x9c"]

    @staticmethod
    def read_index(infile):
        return loads(zlib.decompress(infile.read()))


archive_handlers.append(RPAv1ArchiveHandler)


def index_files():
    """
    Bootstraps the various file indexes.
    """

    arc_files.clear()
    common_files.clear()
    game_files.clear()
    lower_map.clear()

    if renpy.android:
        find_apks()

    for _dir, fn in listdirfiles():
        lower_map[unicodedata.normalize("NFC", fn.lower())] = fn

    for fn in remote_files:
        lower_map[unicodedata.normalize("NFC", fn.lower())] = fn


def index_archives():
    """
    Loads in the indexes for the archive files.
    """

    arc_files.sort(reverse=True)

    archives.clear()
    renpy.config.archives.clear()

    for stem, ext, fn in arc_files:
        with open(fn, "rb") as f:
            peek, handlers = archive_handlers.spec(ext)
            file_header = f.read(peek)

            for header, handler in handlers:
                if not file_header.startswith(header):
                    continue

                f.seek(0, 0)
                index = handler.read_index(f)
                archives.append((fn, index))
                break

        renpy.config.archives.append(stem)


def walkdir(path, elide=None):
    if elide is None:
        # Only existence check the top level for speed.
        if not os.path.exists(path) and not renpy.config.developer:
            return

        path = os.path.normpath(path)
        elide = len(path) + 1

    for de in os.scandir(path):
        if de.name[0] == ".":
            continue

        if de.is_dir():
            yield from walkdir(de.path, elide)
        else:
            yield de.path[elide:].replace("\\", "/")


# A list of files that are recognised as archives.
arc_files = []

# A list of files that are in the common directory.
common_files: list[tuple[str, str]] = []

# A list of files that make up the game.
game_files: list[tuple[str, str]] = []

# A map from filename to if the file is loadable.
loadable_cache = {}

# A map from filename to if the file is downloadable.
remote_files = {}


# A list of callbacks to fill out the lists above.
scandirfiles_callbacks = []


type TreeEntry = dict[str, "TreeEntry"] | Literal[True]
tree: TreeEntry = {}
"""This is a tree of files and directories, used to allow resource traversal. directories are represented as
   dicts, and files as True."""


def scandirfiles():
    """
    Scans directories, archives, and apks and fills out game_files and
    common_files.
    """

    seen = set()

    def add(dn, fn, files, seen):
        fn = str(fn)

        if fn in seen:
            return

        if fn.startswith("cache/"):
            return

        if fn.startswith("saves/"):
            return

        files.append((dn, fn))
        seen.add(fn)
        loadable_cache[unicodedata.normalize("NFC", fn.lower())] = True

        # Build the tree used to traverse files.

        parts = fn.split("/")
        rest = parts[-1]
        first = parts[:-1]

        t = tree
        for i in first:
            assert t is not True

            if (i not in t) or (t[i] is True):
                t[i] = {}

            t = t[i]

        assert t is not True
        t[rest] = True

    for i in scandirfiles_callbacks:
        i(add, seen)


def scandirfiles_from_apk(add, seen):
    """
    Scans apks and fills out game_files and common_files.
    """

    for apk in apks:
        if apk not in game_apks:
            files = common_files
        else:
            files = game_files

        for f in apk.list():
            # Strip off the "x-" in front of each filename, which is there
            # to ensure that aapt actually includes every file.
            if apk not in split_apks:
                f = "/".join(i[2:] for i in f.split("/"))

            add(None, f, files, seen)


if renpy.android:
    scandirfiles_callbacks.append(scandirfiles_from_apk)


def scandirfiles_from_remote_file(add, seen):
    """
    Fills out game_files from renpyweb_remote_files.txt.
    """

    # HTML5 remote files
    index_filename = os.path.join(renpy.config.gamedir, "renpyweb_remote_files.txt")
    if os.path.exists(index_filename):
        files = game_files
        with open(index_filename, "r") as remote_index:
            while True:
                f = remote_index.readline()
                metadata = remote_index.readline()
                if f == "" or metadata == "":  # end of file
                    break

                f = f.rstrip("\r\n")
                metadata = metadata.rstrip("\r\n")
                (entry_type, entry_size) = metadata.split(" ")
                if entry_type == "image":
                    entry_size = [int(i) for i in entry_size.split(",")]

                add("/game", f, files, seen)
                remote_files[f] = {"type": entry_type, "size": entry_size}


if renpy.emscripten or os.environ.get("RENPY_SIMULATE_DOWNLOAD", False):
    scandirfiles_callbacks.append(scandirfiles_from_remote_file)


def scandirfiles_from_filesystem(add, seen):
    """
    Scans directories and fills out arc_files, game_files, and common_files.
    """

    exts = archive_handlers.exts

    for i in renpy.config.searchpath:
        if i == renpy.config.commondir:
            files = common_files
        else:
            files = game_files

        i = os.path.join(renpy.config.basedir, i)

        for j in walkdir(i):
            # Use rpartition as much faster than pathlib and splitext.
            stem, _, ext = j.rpartition(".")
            ext = "." + ext

            if ext in exts:
                arc_files.append((stem, ext, f"{i}/{j}"))
            else:
                add(i, j, files, seen)


scandirfiles_callbacks.append(scandirfiles_from_filesystem)


def scandirfiles_from_archives(add, seen):
    """
    Scans archives and fills out game_files.
    """

    if arc_files and not archives:
        index_archives()

    files = game_files

    for _fn, index in archives:
        for j in index:
            add(None, j, files, seen)


scandirfiles_callbacks.append(scandirfiles_from_archives)


def listdirfiles(common=True, game=True):
    """
    Returns a list of directory, file tuples known to the system. If
    the file is in an archive, the directory is None.
    """

    if (not game_files) and (not common_files):
        scandirfiles()

    rv = []

    if common:
        rv.extend(common_files)
    if game:
        rv.extend(game_files)

    return rv


open_file: Callable[[str | os.PathLike, Literal["rb", "wb"]], io.RawIOBase] = IOPath


# A list of callbacks to open an open python file object of the given type.
file_open_callbacks = []


def load_core(name):
    """
    Returns an open python file object of the given type.
    """

    name = lower_map.get(unicodedata.normalize("NFC", name.lower()), name)

    if renamed := renpy.config.renamed_files.get(name.lower()):
        return load_core(renamed)

    for i in file_open_callbacks:
        rv = i(name)
        if rv is not None:
            return rv

    return None


def load_from_file_open_callback(name):
    """
    Returns an open python file object of the given type from the file open callback.
    """

    if renpy.config.file_open_callback:
        return renpy.config.file_open_callback(name)

    return None


file_open_callbacks.append(load_from_file_open_callback)


def load_from_filesystem(name):
    """
    Returns an open python file object of the given type from the filesystem.
    """

    if not renpy.config.force_archives:
        try:
            fn = transfn(name)
            return open_file(fn, "rb")
        except Exception:
            pass

    return None


file_open_callbacks.append(load_from_filesystem)


def load_from_archive(name):
    """
    Returns an open python file object of the given type from an archive file.
    """

    for afn, index in archives:
        if name not in index:
            continue

        # Direct path.
        if len(index[name]) == 1 and len(index[name][0]) == 2:
            offset, dlen = index[name][0]

            stream = IOSubFile(afn, base=offset, length=dlen, name=name)
            return io.BufferedReader(stream)

        # Compatibility path.
        parts: list[bytes] = []
        with open(afn, "rb") as f:
            for t in index[name]:
                if len(t) == 1:
                    parts.append(t[0])
                else:
                    offset, dlen = t
                    f.seek(offset)
                    parts.append(f.read(dlen))

            return io.BufferedReader(IOBuffer(b"".join(parts), name=name))

    return None


file_open_callbacks.append(load_from_archive)


def load_from_apk(name):
    """
    Returns an open python file object of the given type from the apk.
    """

    for apk in apks:
        prefixed_name = name
        if apk not in split_apks:
            prefixed_name = "/".join("x-" + i for i in name.split("/"))

        try:
            return apk.open(prefixed_name)
        except IOError:
            pass

    return None


if renpy.android:
    file_open_callbacks.append(load_from_apk)


def load_from_remote_file(name):
    """
    Defer loading a file if it has not been downloaded yet but exists on the remote server.
    """

    if name in remote_files:
        raise DownloadNeeded(relpath=name, rtype=remote_files[name]["type"], size=remote_files[name]["size"])

    return None


if renpy.emscripten or os.environ.get("RENPY_SIMULATE_DOWNLOAD", False):
    file_open_callbacks.append(load_from_remote_file)


def check_name(name):
    """
    Checks the name to see if it violates any of Ren'Py's rules.
    """

    if renpy.config.reject_backslash and "\\" in name:
        raise Exception("Backslash in filename, use '/' instead: %r" % name)

    if renpy.config.reject_relative:
        split = name.split("/")

        if ("." in split) or (".." in split):
            raise Exception("Filenames may not contain relative directories like '.' and '..': %r" % name)


def get_translate_path(name):
    """
    Returns the translated path mapped from `name`, or None if `name` is not
    covered by a translation path mapping.
    """

    paths = getattr(renpy.game.preferences, "resource_path_translations", {})

    if not isinstance(paths, dict):
        return None

    match = None

    for source, destination in paths.items():
        if not isinstance(source, str) or not isinstance(destination, str):
            continue

        source = source.strip("/")
        destination = destination.strip("/")

        if not source or not destination:
            continue

        if ((name == source) or name.startswith(source + "/")) and ((match is None) or (len(source) > len(match[0]))):
            match = (source, destination)

    if match is None:
        return None

    source, destination = match
    suffix = name[len(source) :].lstrip("/")

    if suffix:
        return destination + "/" + suffix
    else:
        return destination


def get_special_directories(directory):
    """
    Returns the directories to search for a file loaded with the special directory name `directory`. These are the
    directories in config.special_directory_map, followed by those in config.audio_directories or
    config.image_directories, if one applies and config.add_to_special_directories is True.
    """

    rv = list(renpy.config.special_directory_map.get(directory, [directory]))

    if not renpy.config.add_to_special_directories:
        return rv

    if directory == "audio":
        configured = renpy.config.audio_directories
    elif directory == "images":
        configured = renpy.config.image_directories
    else:
        return rv

    for i in configured:
        i = i.strip("/")

        if i not in rv:
            rv.append(i)

    return rv


def get_prefixes(tl=True, directory=None):
    """
    Returns a list of prefixes to search for files.
    """

    rv = []

    if tl:
        language = renpy.game.preferences.language  # type: ignore
    else:
        language = None

    for prefix in renpy.config.search_prefixes:
        if language is not None:
            rv.append(renpy.config.tl_directory + "/" + language + "/" + prefix)

        rv.append(prefix)

    if directory is not None:
        for mapped_directory in get_special_directories(directory):
            if language is not None:
                rv.append(renpy.config.tl_directory + "/" + language + "/" + mapped_directory + "/")

            rv.append(mapped_directory + "/")

    return rv


def load(name, directory=None, tl=True):
    if renpy.display.predict.predicting:
        if threading.current_thread().name == "MainThread":
            if not (renpy.emscripten or os.environ.get("RENPY_SIMULATE_DOWNLOAD", False)):
                raise Exception("Refusing to open {} while predicting.".format(name))

    if renpy.config.reject_backslash and "\\" in name:
        raise Exception("Backslash in filename, use '/' instead: %r" % name)

    while "//" in name:
        name = name.replace("//", "/")
    name = name.lstrip("/")

    paths = [p + name for p in get_prefixes(directory=directory, tl=tl)]

    if tl:
        for path in paths:
            translated_name = get_translate_path(path)
            if translated_name is not None:
                rv = load_core(translated_name)
                if rv is not None:
                    return rv

    for path in paths:
        rv = load_core(path)
        if rv is not None:
            return rv

    raise FileNotFoundError("Couldn't find file '%s'." % name)


def loadable_core(name):
    """
    Returns True if the name is loadable with load, False if it is not.
    """

    name = lower_map.get(unicodedata.normalize("NFC", name.lower()), name)

    if name in loadable_cache:
        return loadable_cache[name]

    if renamed := renpy.config.renamed_files.get(name.lower()):
        return loadable_core(renamed)

    try:
        transfn(name)
        loadable_cache[name] = True
        return True
    except Exception:
        pass

    for apk in apks:
        prefixed_name = name
        if apk not in split_apks:
            prefixed_name = "/".join("x-" + i for i in name.split("/"))
        if prefixed_name in apk.info:
            loadable_cache[name] = True
            return True

    for _fn, index in archives:
        if name in index:
            loadable_cache[name] = True
            return True

    if name in remote_files:
        loadable_cache[name] = True
        return name

    loadable_cache[name] = False
    return False


def loadable(name, tl=True, directory=None):
    name = name.lstrip("/")

    if (renpy.config.loadable_callback is not None) and renpy.config.loadable_callback(name):
        return True

    paths = [p + name for p in get_prefixes(tl=tl, directory=directory)]

    if tl:
        for path in paths:
            translated_name = get_translate_path(path)
            if (translated_name is not None) and loadable_core(translated_name):
                return True

    for path in paths:
        if loadable_core(path):
            return True

    return False


def transpath(path: str) -> str | None:
    """
    Translates `path` to a name that exists in one of the searched directories,
    or to None if it does not exist.
    """

    path = path.lstrip("/")
    path = lower_map.get(unicodedata.normalize("NFC", path.lower()), path)

    for d in renpy.config.searchpath:
        fn = os.path.join(renpy.config.basedir, d, path)

        if os.path.isfile(fn):
            return fn


def transfn(name: bytes | str) -> str:
    """
    Tries to translate the name to a file that exists in one of the
    searched directories.
    """

    if isinstance(name, bytes):
        name = name.decode("utf-8")

    if renpy.config.reject_backslash and "\\" in name:
        raise Exception("Backslash in filename, use '/' instead: %r" % name)

    path = transpath(name)

    if path is not None:
        add_auto(path)
        return path

    raise Exception("Couldn't find file '%s'." % name)


hash_cache = {}


def get_hash(name):  # type: (str) -> int
    """
    Returns the time the file m was last modified, or 0 if it
    doesn't exist or is archived.
    """

    rv = hash_cache.get(name, None)
    if rv is not None:
        return rv

    rv = 0

    try:
        f = load(name)

        while True:
            data = f.read(1024 * 1024)

            if not data:
                break

            rv = zlib.adler32(data, rv)

    except Exception:
        pass

    hash_cache[name] = rv

    return rv


# Auto-Reload


# A list of files for which autoreload is needed.
needs_autoreload = set()

# A map from filename to mtime, or None if the file doesn't exist.
auto_mtimes = {}

# Polling intervals and batch sizes for the autoreload thread.
AUTO_SCRIPT_INTERVAL = 0.02
AUTO_IDLE_SCRIPT_INTERVAL = 0.1
AUTO_IDLE_BACKOFF_AFTER = 5.0
AUTO_LEGACY_INTERVAL = 1.5
AUTO_FILE_INTERVAL = 0.5
AUTO_SCRIPT_COUNT = 50
# Ratio of idle sleep time to scan CPU time.
AUTO_IDLE_RATIO = 25
AUTO_SETTLE_TIME = 0.008
AUTO_EMPTY_SETTLE_TIME = 0.25

# The thread used for autoreload.
auto_thread = None

# True if auto_thread should run. False if it should quit.
auto_quit_flag = True

# The lock used by auto_thread.
auto_lock = threading.Condition()

auto_start_time = 0.0

# Maps each directory to its mtime, scripts, and subdirectories.
auto_directories = {}

# Used to indicate that this file is blacklisted.
auto_blacklisted = renpy.object.Sentinel("auto_blacklisted")


def auto_mtime(fn):
    """
    Gets the mtime of fn, or None if the file does not exist.
    """

    try:
        return os.path.getmtime(fn)
    except Exception:
        return None


def add_auto(fn, force=False):
    """
    Adds fn as a file we watch for changes. If it's mtime changes or the file
    stops existing, we trigger a reload.
    """

    if not renpy.autoreload:
        return

    if (fn in auto_mtimes) and (not force):
        return

    fn = fn.replace("\\", "/")

    if renpy.config.commondir and pathlib.Path(fn).is_relative_to(renpy.config.commondir):
        return

    for e in renpy.config.autoreload_blacklist:
        if fn.endswith(e):
            with auto_lock:
                auto_mtimes[fn] = auto_blacklisted
            return

    mtime = auto_mtime(fn)

    with auto_lock:
        auto_mtimes[fn] = mtime


AUTO_MAX_SETTLE_TIME = 2.0


def auto_settle(fn):
    """
    Waits until fn has stopped changing.
    """

    def stat():
        try:
            st = os.stat(fn)
            return st.st_mtime_ns, st.st_size
        except OSError:
            return None

    current = stat()
    deadline = time.monotonic() + AUTO_MAX_SETTLE_TIME

    while not auto_quit_flag and time.monotonic() < deadline:
        # Editors can empty, or replace, a file while saving it.
        empty = current is None or current[1] == 0
        delay = AUTO_EMPTY_SETTLE_TIME if empty else AUTO_SETTLE_TIME
        with auto_lock:
            if auto_quit_flag:
                return
            auto_lock.wait(delay)

        previous, current = current, stat()

        if current == previous:
            return


def auto_check(filenames, settle=True):
    """
    Adds changed files to needs_autoreload. Returns true if any changed.
    """

    changed = [fn for fn, mtime in filenames if mtime is not auto_blacklisted and auto_mtime(fn) != mtime]
    added = False

    for fn in changed:
        if settle:
            auto_settle(fn)

        current_mtime = auto_mtime(fn)
        with auto_lock:
            if fn in auto_mtimes and current_mtime != auto_mtimes[fn]:
                needs_autoreload.add(fn)
                added = True

    if added and (interface := renpy.display.interface) is not None:
        interface.post_time_event()

    return added


def check_file(fn):
    """
    Synchronously checks whether `fn` changed on disk and queues it for autoreload.
    """

    fn = fn.replace("\\", "/")

    with auto_lock:
        mtime = auto_mtimes.get(fn)
        if mtime is auto_blacklisted or type(mtime) is not float:
            return False

    current_mtime = auto_mtime(fn)
    if current_mtime == mtime:
        return False

    with auto_lock:
        if fn in auto_mtimes and current_mtime != auto_mtimes[fn]:
            needs_autoreload.add(fn)
            return True

    return False


def has_changed(fn):
    """
    Returns true if a script differs from the one that's running.
    """

    fn = fn.replace("\\", "/")

    if fn in renpy.livereload.failed_files:
        return True

    with auto_lock:
        if fn in needs_autoreload:
            return True
        mtime = auto_mtimes.get(fn)

    if type(mtime) is not float:
        return False

    return auto_mtime(fn) != mtime


def auto_list_directory(dn):
    """
    Returns the names of the scripts in a directory, and the paths of its
    directories.
    """

    with os.scandir(dn) as it:
        entries = [i for i in it if not i.name.startswith(".")]
    scripts = {i.name for i in entries if not i.is_dir() and renpy.livereload.edit.is_script(i.name)}
    norm_dn = dn.replace("\\", "/").rstrip("/")
    norm_gamedir = (renpy.config.gamedir or "").replace("\\", "/").rstrip("/")
    skip = ("cache", "saves") if norm_gamedir and norm_dn == norm_gamedir else ()
    directories = sorted(dn + "/" + i.name for i in entries if i.is_dir() and i.name not in skip)

    return scripts, directories


def auto_add_scripts(dn, names):
    """
    Adds the named scripts that were created in a directory.
    """

    for name in names:
        auto_add_script(dn + "/" + name)


def auto_add_tree(dn):
    """
    Adds all scripts in a newly created directory tree.
    """

    info = auto_directories.get(dn)
    if info is None:
        return
    _mtime, scripts, directories = info
    auto_add_scripts(dn, scripts)
    for sub in directories:
        auto_add_tree(sub)


def auto_check_directory(dn, seen_dirs=None):
    """
    Checks a directory for new scripts.
    """

    if seen_dirs is None:
        seen_dirs = set()

    known = auto_directories.get(dn)

    try:
        st = os.stat(dn)
        dir_id = (st.st_dev, st.st_ino)
        if dir_id in seen_dirs:
            return
        seen_dirs.add(dir_id)

        mtime = st.st_mtime_ns

        if known is None or known[0] != mtime:
            scripts, directories = auto_list_directory(dn)
        else:
            _mtime, scripts, directories = known
    except OSError:
        auto_directories.pop(dn, None)
        return

    # Prune deleted subdirectories from auto_directories.
    if known is not None:
        removed_dirs = set(known[2]) - set(directories)
        while removed_dirs:
            removed = removed_dirs.pop()
            old_info = auto_directories.pop(removed, None)
            if old_info is not None:
                removed_dirs.update(old_info[2])

    # The first check decides which scripts are new.
    if known is None:
        auto_directories[dn] = (mtime, scripts, directories)
        before = directories
    else:
        added_scripts = scripts - known[1]
        auto_add_scripts(dn, added_scripts)
        before = known[2]

    for i in directories:
        auto_check_directory(i, seen_dirs)

        # Scripts can be created together with their directory tree.
        if i not in before:
            auto_add_tree(i)

    auto_directories[dn] = (mtime, scripts, directories)


def auto_add_script(fn):
    """
    Adds a script that was created to needs_autoreload.
    """

    fn = fn.replace("\\", "/")

    for e in renpy.config.autoreload_blacklist:
        if fn.endswith(e):
            return

    with auto_lock:
        if fn in auto_mtimes and auto_mtimes[fn] is not None:
            return

    auto_settle(fn)

    with auto_lock:
        needs_autoreload.add(fn)

    if (interface := renpy.display.interface) is not None:
        interface.post_time_event()


def auto_edited(scripts):
    """
    The names of the scripts most likely to change.
    """

    rv = {fn for fn, mtime in scripts if type(mtime) is float and mtime > auto_start_time}

    try:
        contexts = renpy.game.contexts
        current = contexts[-1].current if contexts else None
    except (IndexError, AttributeError):
        current = None

    if isinstance(current, tuple):
        rv.add(renpy.lexer.unelide_filename(current[0]).replace("\\", "/"))

    return rv


def auto_ready():
    """
    Returns true once checking files doesn't delay the first frame.
    """

    if renpy.livereload.active():
        return renpy.livereload.shown()

    return renpy.display.interface is not None and renpy.display.interface.started


def auto_thread_function():
    """
    This thread sets need_autoreload when necessary.
    """

    gamedir = (renpy.config.gamedir or "").replace("\\", "/")
    next_file_check = 0.0
    next_script = 0
    last_activity = time.perf_counter()
    wait = AUTO_SCRIPT_INTERVAL if renpy.livereload.active() else AUTO_LEGACY_INTERVAL

    while True:
        with auto_lock:
            auto_lock.wait(wait)

            if auto_quit_flag:
                return

            if not renpy.autoreload:
                wait = AUTO_LEGACY_INTERVAL
                continue

            if not auto_ready():
                wait = AUTO_SCRIPT_INTERVAL if renpy.livereload.active() else AUTO_LEGACY_INTERVAL
                continue

            pending = set(needs_autoreload)
            items = list(auto_mtimes.items())

        items = [i for i in items if i[0] not in pending]

        if not renpy.livereload.active():
            auto_check(items, settle=False)
            wait = AUTO_LEGACY_INTERVAL
            continue

        start = time.thread_time()

        scripts = [i for i in items if renpy.livereload.edit.is_script(i[0])]
        edited = auto_edited(scripts)

        changed = auto_check([i for i in scripts if i[0] in edited])
        batch = scripts[next_script : next_script + AUTO_SCRIPT_COUNT]
        if auto_check([i for i in batch if i[0] not in edited]):
            changed = True
        next_script += len(batch)

        if next_script >= len(scripts):
            next_script = 0

        script_time = time.thread_time() - start

        now = time.perf_counter()
        if now >= next_file_check:
            others = [i for i in items if not renpy.livereload.edit.is_script(i[0])]

            file_start = time.thread_time()
            if gamedir:
                auto_check_directory(gamedir)
            if auto_check(others):
                changed = True
            file_time = time.thread_time() - file_start

            next_file_check = time.perf_counter() + max(AUTO_FILE_INTERVAL, file_time * AUTO_IDLE_RATIO)

        if changed:
            last_activity = time.perf_counter()

        base_interval = (
            AUTO_SCRIPT_INTERVAL
            if (time.perf_counter() - last_activity) < AUTO_IDLE_BACKOFF_AFTER
            else AUTO_IDLE_SCRIPT_INTERVAL
        )
        wait = max(base_interval, script_time * AUTO_IDLE_RATIO)


def check_git_index_lock(pending=None):
    """
    Checks to see if the git index lock is present.
    """

    if pending is None:
        with auto_lock:
            pending = list(needs_autoreload)

    to_check = set(os.path.dirname(i) for i in pending)
    added = set(to_check)

    while to_check:
        dn = to_check.pop()

        if os.path.exists(os.path.join(dn, ".git", "index.lock")):
            return True

        parent = os.path.dirname(dn)
        if parent not in added:
            added.add(parent)
            to_check.add(os.path.dirname(dn))

    return False


# Are we actively reloading?
reloading = False


def call_autoreload_function(fn):
    """
    Calls the function that handles a changed file. Returns false if there
    is none.
    """

    for regex, func in renpy.config.autoreload_functions:
        if re.search(regex, fn, re.IGNORECASE):
            func(os.path.relpath(fn, renpy.config.gamedir).replace("\\", "/"))
            return True

    return False


def check_autoreload():
    """
    Checks to see if autoreload is required.
    """

    global reloading

    if reloading:
        return

    if not renpy.autoreload and not needs_autoreload:
        return

    with auto_lock:
        pending = list(needs_autoreload)

    # Defer loading while the git index lock is present.
    if pending and check_git_index_lock(pending):
        return

    renpy.livereload.check_pending()

    scripts = []

    while True:
        with auto_lock:
            if not needs_autoreload:
                break
            fn = needs_autoreload.pop()

        mtime = auto_mtime(fn)

        with auto_lock:
            auto_mtimes[fn] = mtime

        if not renpy.autoreload:
            return

        if call_autoreload_function(fn):
            continue

        if mtime is not None and renpy.livereload.active() and renpy.livereload.edit.is_script(fn):
            scripts.append(fn)
        else:
            reloading = True
            try:
                renpy.exports.reload_script()
            finally:
                reloading = False
            return

    if scripts and not renpy.livereload.update(scripts):
        reloading = True
        try:
            renpy.exports.reload_script()
        finally:
            reloading = False

    if renpy.livereload.active():
        renpy.livereload.idle()


def auto_init():
    """
    Starts the autoreload thread.
    """

    global auto_thread
    global auto_quit_flag
    global needs_autoreload
    global auto_start_time

    needs_autoreload = set()
    auto_start_time = time.time()
    auto_directories.clear()

    if not renpy.autoreload:
        return

    auto_quit_flag = False

    if not renpy.emscripten:
        auto_thread = threading.Thread(target=auto_thread_function)
        auto_thread.daemon = True
        auto_thread.start()


def auto_quit():
    """
    Terminates the autoreload thread.
    """
    global auto_quit_flag

    if auto_thread is None:
        return

    auto_quit_flag = True

    with auto_lock:
        auto_lock.notify_all()

    auto_thread.join()
