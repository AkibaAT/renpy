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

"""Runs a script from disk without a window, for editing."""

from types import SimpleNamespace

import renpy
from renpy.livereload import definitions, edit


class LiveScript:
    """A running script, along with the file it came from."""

    def __init__(self, path, script):
        self.path = path
        self.script = script

    @property
    def fn(self):
        return str(self.path)

    @property
    def store(self):
        return renpy.python.store_dicts["store"]

    @property
    def statements(self):
        """Every statement in the file, in source order."""
        return renpy.script.collapse_stmts(self.script.file_stmts["game/script.rpy"])

    def find(self, kind, text=None):
        """The first statement of a kind, or with some text."""
        return next(i for i in self.statements if isinstance(i, kind) and (text is None or i.what == text))

    def write(self, old, new):
        """Replaces text that the file contains once."""
        source = self.path.read_text()
        assert source.count(old) == 1
        self.path.write_text(source.replace(old, new))

    def swap(self, old, new):
        """Edits the file and the running statements."""
        self.write(old, new)
        prepared = edit.prepare(self.fn, self.path.read_text())

        update = edit.Update()
        edit.commit(prepared, update)
        return update

    def edit(self, old, new):
        """Edits the file, and runs the definitions that changed."""
        update = self.swap(old, new)
        definitions.apply(update)
        return update


def make_loader(mocker, tmp_path):
    """Yields the function given by the load_script fixture."""

    path = tmp_path / "game" / "script.rpy"
    path.parent.mkdir()

    mocker.patch.object(renpy, "autoreload", False)
    mocker.patch.object(renpy, "session", {})
    mocker.patch.object(renpy.config, "basedir", str(tmp_path))
    mocker.patch.object(renpy.config, "gamedir", str(path.parent))
    mocker.patch.object(renpy.config, "keymap", {})
    mocker.patch.object(renpy.display, "interface", SimpleNamespace(restart_interaction=False))
    mocker.patch.object(renpy.game, "log", renpy.rollback.RollbackLog())
    mocker.patch.object(renpy.game, "contexts", [renpy.execution.Context(False)])
    mocker.patch.object(renpy.game, "args", SimpleNamespace(compile=False, command="run"))
    mocker.patch.object(renpy.game, "preferences", SimpleNamespace(language=None))
    mocker.patch.object(renpy.game, "script", None)
    mocker.patch.object(renpy.script.Script, "scan_script_files")
    mocker.patch.object(renpy.parser, "parse_errors", [])
    mocker.patch.object(renpy.parser, "parsed_expressions", [])
    mocker.patch.object(renpy.parser, "deferred_parse_errors", type(renpy.parser.deferred_parse_errors)(list))

    mocker.patch.object(renpy.python, "clean_store_backup", renpy.python.clean_store_backup)
    mocker.patch.dict(renpy.python.store_dicts)
    for store_name, store_dict in list(renpy.python.store_dicts.items()):
        mocker.patch.dict(store_dict)
    mocker.patch.dict(renpy.python.initialized_store_dicts)
    mocker.patch.dict(renpy.python.store_modules)
    mocker.patch.dict(renpy.python.store_dicts["store"], style=renpy.style.StyleManager())
    mocker.patch.dict(renpy.display.image.images)
    mocker.patch.dict(renpy.display.image.image_attributes)
    mocker.patch.object(renpy.display.image, "image_names", list(renpy.display.image.image_names))
    mocker.patch.dict(renpy.display.screen.screens)
    mocker.patch.dict(renpy.display.screen.screens_by_name)
    mocker.patch.object(renpy.display.screen, "screens_at_sort", list(renpy.display.screen.screens_at_sort))
    mocker.patch.object(renpy.display.screen, "prepared", renpy.display.screen.prepared)
    mocker.patch.object(renpy.ast, "define_statements", [])
    mocker.patch.object(renpy.ast, "default_statements", [])
    mocker.patch.object(renpy.translation, "deferred_styles", [])
    for attr in ("constants", "not_constants", "always_constants", "local_constants", "pure_functions"):
        mocker.patch.object(renpy.pyanalysis, attr, set(getattr(renpy.pyanalysis, attr)))
    mocker.patch.dict(renpy.python.file_compiler_flags)
    mocker.patch.dict(renpy.livereload.screens.loaded)
    mocker.patch.object(renpy.livereload, "errors", [])
    mocker.patch.object(renpy.livereload, "failed_files", set())
    mocker.patch.object(renpy.livereload, "deferred", [])
    mocker.patch.object(renpy.livereload, "last_update", 0.0)
    mocker.patch.object(renpy.livereload, "idle_start", None)

    # Fills in the children of screen statements.
    for statement in renpy.sl2.slparser.statements.values():
        mocker.patch.object(statement, "children", dict(statement.children))

    renpy.sl2.slparser.init()

    for name in ("sources", "stale_files", "checked"):
        mocker.patch.object(edit, name, type(getattr(edit, name))())

    mocker.patch.object(definitions, "index", {})
    mocker.patch.object(definitions, "unindexed", [])
    mocker.patch.object(definitions, "unfinished", [])
    mocker.patch.object(edit, "replaced_stmts", [])

    styles = renpy.style.backup()
    renpy.store.style.default = renpy.style.Style(None)

    def load(source, compiled=False):
        path.write_text(source)

        if not compiled:
            path.with_suffix(".rpyc").unlink(missing_ok=True)

        script = renpy.script.Script()
        renpy.game.script = script

        initcode = []
        script.load_appropriate_file(".rpyc", ["_ren.py", ".rpy"], str(path.parent), "script", initcode)
        script.sources[str(path).replace("\\", "/")] = source.encode("utf-8")
        errors = renpy.parser.get_parse_errors()
        assert not errors, errors

        script.initcode = sorted(initcode, key=lambda i: i[0])
        script.update_bytecode()

        renpy.game.contexts = [renpy.execution.Context(False)]
        renpy.game.contexts[0].init_phase = True

        with renpy.exports.scriptexports.unlocked_config():
            for _priority, node in script.initcode:
                node.execute_init()

        renpy.game.contexts = [renpy.execution.Context(True)]

        renpy.python.make_clean_stores()
        mocker.patch.object(renpy.translation, "style_backup", renpy.style.backup())

        return LiveScript(path, script)

    yield load

    if renpy.game.script is not None:
        renpy.livereload.finish()
    renpy.style.restore(styles)
