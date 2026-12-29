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

"""Tests for building and reading Ren'Py version numbers."""

import pathlib

import pytest

import renpy.versions


@pytest.mark.parametrize(
    ("branch", "official", "nightly", "dirty", "expected"),
    [
        ("master", True, False, False, "8.6.0.26110101"),
        ("master", True, True, False, "8.6.0.26110101+nightly"),
        ("master", True, False, True, "8.6.0.26110101+dirty"),
        ("master", False, False, False, "8.6.0.26110101+unofficial"),
        ("feature", False, False, True, "8.6.0.26110101+unofficial.dirty.feature"),
        ("work/tom/test123", False, False, False, "8.6.0.26110101+unofficial.test123"),
        ("work/tom/test123", False, False, True, "8.6.0.26110101+unofficial.dirty.test123"),
        ("", False, False, False, "8.6.0.26110101+unofficial"),
        ("", False, False, True, "8.6.0.26110101+unofficial.dirty"),
        ("work/tom/test123", True, True, False, "8.6.0.26110101+nightly"),
    ],
)
def test_make_version_string(branch, official, nightly, dirty, expected):
    """
    Checks the version suffix. Only the part of the branch name after the last slash is used, and an empty
    branch name (detached HEAD) must not leave a trailing dot. Official builds never include the branch.
    """

    assert renpy.versions._make_version_string((8, 6, 0, 26110101), branch, official, nightly, dirty) == expected


@pytest.mark.parametrize(
    ("version", "branch", "nightly", "expected"),
    [
        ("8.5.3.26051504", "fix", True, "8.5.2"),
        ("8.5.0.26051504", "fix", True, "8.5.0"),
        ("8.5.3.26051504", "fix", False, "8.5.3"),
        ("8.6.0.26110101+nightly", "master", True, "8.6.0"),
    ],
)
def test_get_release_version(monkeypatch, version, branch, nightly, expected):
    """
    The release version is the last one that shipped. A nightly build of the fix branch reports the previous point
    release, since the version it carries has not shipped yet, except for x.y.0, which has no previous point
    release. Every other build reports its own version without the build date or suffix.
    """

    monkeypatch.setattr(
        renpy.versions, "get_version", lambda: {"version": version, "branch": branch, "nightly": nightly}
    )

    assert renpy.versions.get_release_version() == expected


_FIX_SEMVER = ".".join(str(i) for i in renpy.versions.branch_to_version["fix"].semver[:3])
_NEXT_MINOR = "{}.{}.0".format(
    renpy.versions.branch_to_version["fix"].semver[0],
    renpy.versions.branch_to_version["fix"].semver[1] + 1,
)


@pytest.mark.parametrize(
    ("branch", "tags", "expected"),
    [
        ("development", "", "main"),
        ("fix", "", "fix"),
        (f"okapy/{_FIX_SEMVER}", "", "fix"),
        (f"okapy/{_NEXT_MINOR}", "", "main"),
        ("", f"v{_FIX_SEMVER}.26122401", "fix"),
        ("", f"v1.0.0\nv{_FIX_SEMVER}.26122401", "fix"),
        ("", f"v{_FIX_SEMVER}.preview", "main"),
        ("", f"v{_NEXT_MINOR}.26122401", "main"),
        ("", "", "main"),
        ("development", f"v{_FIX_SEMVER}.26122401", "main"),
    ],
)
def test_git_version_source(monkeypatch, branch, tags, expected):
    """
    Detached tags and okapy/<fix> branches for the fix series use the fix branch
    version; other branches and tags use main.
    """

    versions = renpy.versions
    outputs = {
        "rev-parse": str(pathlib.Path(versions.__file__).parent.parent),
        "branch": branch,
        "tag": tags,
        "status": "",
        "log": "261224\n261224\n261223",
    }

    monkeypatch.setattr(versions.subprocess, "check_output", lambda args, **kwargs: outputs[args[1]])

    assert versions.get_git_version()["semver"] == (*versions.branch_to_version[expected].semver, 26122402)


def test_sphinx_conf_reads_version_without_renpy_extension():
    import subprocess
    import sys

    sphinx_dir = pathlib.Path(__file__).parents[2] / "sphinx"
    version_dict = renpy.versions.get_version()
    expected = ".".join(str(i) for i in version_dict["semver"][:3])
    expected_release = version_dict["version"]
    expected_public = renpy.versions.get_release_version()
    code = (
        "import sys; "
        "ns = {'__file__': 'source/conf.py'}; "
        "exec(open('source/conf.py').read(), ns); "
        "assert 'renpy' not in sys.modules; "
        f"assert ns['version'] == {expected!r}, ns['version']; "
        f"assert ns['release'] == {expected_release!r}, ns['release']; "
        f"assert ns['public_release_version'] == {expected_public!r}, ns['public_release_version']"
    )
    proc = subprocess.run(
        [sys.executable, "-I", "-c", code], check=False, cwd=sphinx_dir, capture_output=True, text=True
    )
    assert proc.returncode == 0, proc.stderr + proc.stdout


def test_okapy_official_build_env_and_standalone_vc_version(monkeypatch, tmp_path):
    """
    OKAPY_OFFICIAL_BUILD marks official builds in get_git_version and get_vc_version,
    and get_vc_version loads vc_version.py directly without importing renpy.
    """

    import subprocess
    import sys

    versions = renpy.versions
    outputs = {
        "rev-parse": str(pathlib.Path(versions.__file__).parent.parent),
        "branch": "development",
        "tag": "",
        "status": "",
        "log": "261224\n",
    }
    monkeypatch.setattr(versions.subprocess, "check_output", lambda args, **kwargs: outputs[args[1]])
    monkeypatch.setattr(versions.socket, "gethostname", lambda: "builder")
    monkeypatch.setenv("OKAPY_OFFICIAL_BUILD", "true")

    git_ver = versions.get_git_version()
    assert git_ver["official"] is True
    assert "+unofficial" not in git_ver["version"]

    # Standalone loading of vc_version.py when renpy is not in sys.modules.
    pkg = tmp_path / "renpy"
    pkg.mkdir()
    (pkg / "versions.py").write_text(pathlib.Path(versions.__file__).read_text())
    (pkg / "vc_version.py").write_text(
        "branch = 'okapy/8.6.3'\n"
        "nightly = False\n"
        "official = True\n"
        "version = '8.6.3.26122801'\n"
        "version_name = 'Test'\n"
    )

    code = (
        f"import importlib.util, sys; "
        f"spec = importlib.util.spec_from_file_location('_v', {str(pkg / 'versions.py')!r}); "
        f"mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod); "
        f"assert 'renpy' not in sys.modules; "
        f"vc = mod.get_vc_version(); "
        f"assert vc is not None and vc['version'] == '8.6.3.26122801' and vc['official'] is True"
    )
    proc = subprocess.run([sys.executable, "-I", "-c", code], check=False, capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr + proc.stdout
