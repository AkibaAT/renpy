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


"""Runs edited init-time statements again."""

import ast
import bisect
import re
import types
from collections.abc import Iterable
from typing import Any

import renpy
from renpy.livereload import edit
from renpy.livereload.edit import Edit, EditError, NeedsReload, Update

# Stores whose variables are only read when the game starts.
FIXED_STORES = ("store.config", "store.build", "store.preferences", "store.persistent", "store._errorhandling")

# Defaults in these stores keep a value that's already set.
KEPT_STORES = ("store.persistent", "store.preferences", "store.preferences.volume")

# User statements that only define an image.
IMAGE_STATEMENTS = ("layeredimage",)


def is_layered_image(node: Any) -> bool:
    return isinstance(node, renpy.ast.UserStatement) and node.get_name() in IMAGE_STATEMENTS


def init_statements(statements: Iterable[Any]) -> list[Any]:
    """The statements that run at init time, in source order."""

    rv: list[Any] = []

    def visit(block: Iterable[Any], init: bool) -> None:
        for n in block:
            if isinstance(n, renpy.ast.Init):
                visit(n.block, True)
            elif init or n.get_init() is not None or isinstance(n, INIT_ONLY):
                rv.append(n)
            elif isinstance(n, renpy.ast.Label):
                visit(n.block, False)
            else:
                children: list[Any] = []
                n.get_children(children.append)

                if any(isinstance(i, renpy.ast.Init) for i in children):
                    visit([i for i in children[1:] if isinstance(i, renpy.ast.Init)], False)

    visit(statements, False)

    return rv


INIT_ONLY = (
    renpy.ast.TranslateString,
    renpy.ast.TranslateBlock,
    renpy.ast.TranslatePython,
    renpy.ast.EarlyPython,
)


def collect(change: Edit, new_flat: list[Any], update: Update) -> None:
    """Finds the init-time statements that an edit changed."""

    region = change.region
    new = init_statements(region.block[region.start : region.end])
    old = change.old_init

    if not new and not old:
        return

    pairs = {id(b): a for a, b in change.pairs}
    changed_old = {id(a) for a, _b in change.pairs}
    by_name = {i.name: i for i in old}

    for a, b in change.pairs:
        if isinstance(b, renpy.ast.Init):
            raise NeedsReload("an init priority changed")

    for n in new:
        if id(n) in pairs:
            update.init.append((pairs[id(n)], n))
        elif n.name not in by_name:
            update.init.append((None, n))
        else:
            update.kept.append((by_name[n.name], n))

    new_names = {i.name for i in new}

    for n in old:
        if id(n) not in changed_old and n.name not in new_names:
            update.init.append((n, None))


################################################################################
# Finding what depends on a definition
################################################################################


def variable_name(node: Any) -> str:
    """The name scripts use for a variable."""
    return (node.store + "." + node.varname).removeprefix("store.")


# A variable, function call or word in script text.
WORD = re.compile(r"(?<![\w.])([^\W\d]\w*(?:\.[^\W\d]\w*)*)(\s*\()?")

# Stands for functions that look up gui variables by name.
GUI_PROPERTIES = "gui.*_properties("


def words(lines: Iterable[str]) -> frozenset[str]:
    """The variables lines can use. Calls end in a parenthesis."""

    rv = set()

    for name, call in WORD.findall("\n".join(i for i in lines if not i.lstrip().startswith("#"))):
        name = name.removeprefix("store.")
        rv.add(name)

        if call:
            rv.add(name + "(")

            if name.startswith("gui.") and name.endswith("_properties"):
                rv.add(GUI_PROPERTIES)

        while "." in name:
            name = name.rpartition(".")[0]
            rv.add(name)

    return frozenset(rv)


def wanted_words(names: Iterable[str], calls: Iterable[str] = ()) -> set[str]:
    """The words that show a use of variables or functions."""

    rv = {*names, *(i + "(" for i in calls)}

    if any(i.startswith("gui.") for i in names):
        rv.add(GUI_PROPERTIES)

    return rv


def script_path(elided: str) -> str:
    return renpy.lexer.unelide_filename(elided).replace("\\", "/")


# Each script's path, text, and init-time statements with their words.
index: dict[str, tuple[str, str | None, list[tuple[Any, frozenset[str]]]]] = {}


def is_indexed(elided: str) -> bool:
    entry = index.get(elided)
    return entry is not None and edit.running_source(entry[0]) is entry[1]


def indexed_statements(elided: str) -> list[tuple[Any, frozenset[str]]]:
    """A script's init-time statements, and the words they use."""

    if is_indexed(elided):
        return index[elided][2]

    path = script_path(elided)
    text = edit.running_source(path)
    root = renpy.game.script.file_stmts[elided]
    rv = []

    if text is not None and (statements := init_statements(root)):
        lines = text.split("\n")
        starts = sorted({i.linenumber for i in renpy.script.collapse_stmts(root)})

        for n in statements:
            place = bisect.bisect_right(starts, n.linenumber)
            end = starts[place] if place < len(starts) else len(lines) + 1
            rv.append((n, words(lines[n.linenumber - 1 : end - 1])))

    index[elided] = (path, text, rv)

    return rv


# The scripts that index_next still has to index.
unindexed: list[str] = []


def index_next() -> None:
    """Indexes a script while the game is idle."""

    if not unindexed:
        unindexed.extend(fn for fn in reversed(renpy.game.script.file_stmts) if not is_indexed(fn))

    if unindexed:
        indexed_statements(unindexed.pop())
    else:
        python_styles()


def find_users(names: set[str], calls: set[str]) -> list[Any]:
    """The init-time statements that use variables, or call functions."""

    wanted = wanted_words(names, calls)

    return [
        n
        for elided in renpy.game.script.file_stmts
        for n, used in indexed_statements(elided)
        if not wanted.isdisjoint(used)
    ]


def runs_when_defined(statement: ast.stmt, names: set[str], calls: set[str]) -> bool:
    """True if a Python statement uses variables outside of functions."""

    properties = GUI_PROPERTIES in wanted_words(names)

    def matches(node: ast.AST, wanted: set[str]) -> bool:
        return isinstance(node, (ast.Name, ast.Attribute)) and ast.unparse(node).removeprefix("store.") in wanted

    def is_properties(node: ast.AST) -> bool:
        text = ast.unparse(node)
        return properties and text.startswith("gui.") and text.endswith("_properties")

    def runs_now(node: Any) -> bool:
        # These functions are called where they're defined.
        decorators = {ast.unparse(i) for i in getattr(node, "decorator_list", ())}
        return "gui.variant" in decorators and renpy.exports.variant(node.name)

    def used(node: ast.AST) -> bool:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            if runs_now(node):
                return any(used(i) for i in ast.iter_child_nodes(node))

            outside = [*getattr(node, "decorator_list", ()), *node.args.defaults, *filter(None, node.args.kw_defaults)]
            return any(used(i) for i in outside)

        if matches(node, names):
            return True

        if isinstance(node, ast.Call) and (matches(node.func, calls) or is_properties(node.func)):
            return True

        return any(used(i) for i in ast.iter_child_nodes(node))

    return used(statement)


################################################################################
# Running definitions
################################################################################


class Changes:
    """What has to be refreshed after definitions run."""

    def __init__(self) -> None:
        self.variables: set[str] = set()
        self.functions: set[str] = set()
        self.classes: set[str] = set()
        self.images: set[tuple[str, ...]] = set()
        self.screens: set[str] = set()
        self.styles: set[str] = set()

        # Styles with statements that ran before the language was set.
        self.initial_styles: set[str] = set()

        self.languages: set[str | None] = set()
        self.strings: set[str | None] = set()

        # Defining a screen makes the game prepare every screen.
        self.prepared: bool = renpy.display.screen.prepared


def check_statement(old: Any, new: Any) -> None:
    """Raises NeedsReload if a statement can't run again."""

    if old is not None and type(old) is not type(new):
        raise NeedsReload(f"{describe(old)} was replaced")

    match new:
        case renpy.ast.Define():
            if new.operator != "=" or new.index is not None:
                raise NeedsReload(f"{describe(new)} changes a value in place")
        case renpy.ast.Python():
            if new.hide or (old is not None and old.store != new.store):
                raise NeedsReload(f"{describe(new)} is hidden, or moved to another store")
        case renpy.ast.Transform() | renpy.ast.Default() | renpy.ast.Image() | renpy.ast.Screen() | renpy.ast.Style():
            pass
        case renpy.ast.TranslateString() | renpy.ast.TranslateBlock() | renpy.ast.TranslatePython():
            pass
        case renpy.ast.UserStatement() if is_layered_image(new):
            pass
        case _:
            raise NeedsReload(f"{describe(new)} runs when the game starts")

    store = getattr(new, "store", None)

    if store is not None:
        if keeps_value(new):
            return

        if store in FIXED_STORES:
            raise NeedsReload(f"{describe(new)} sets up the game")

        if store not in renpy.python.store_dicts:
            raise NeedsReload(f"{describe(new)} creates a store")


def keeps_value(node: Any) -> bool:
    return isinstance(node, renpy.ast.Default) and node.store in KEPT_STORES


def describe(node: Any) -> str:
    return f"the {type(node).__name__} statement at {node.filename}:{node.linenumber}"


def defined_name(node: Any) -> Any:
    match node:
        case renpy.ast.Define() | renpy.ast.Default() | renpy.ast.Transform():
            return variable_name(node)
        case renpy.ast.Image():
            return node.imgname
        case renpy.ast.Screen():
            return node.screen.name, node.screen.variant, node.screen.tag, node.screen.layer
        case renpy.ast.Style():
            return node.style_name, node.variant
        case renpy.ast.TranslateString():
            return node.language, node.old
        case renpy.ast.UserStatement():
            return node.line

    return None


# Pairs of old and new statements that raised an error.
unfinished: list[tuple[Any, Any]] = []


def merge_unfinished(update: Update) -> None:
    """Adds statements that raised errors to an update."""

    by_old = {id(old): i for i, (old, _new) in enumerate(update.init) if old is not None}
    kept = {id(old): new for old, new in update.kept}

    for old, new in unfinished:
        if (index := by_old.get(id(new))) is not None:
            update.init[index] = (old, update.init[index][1])
        else:
            update.init.append((old, kept.get(id(new), new)))

    update.init[:] = [i for i in update.init if i != (None, None)]
    unfinished.clear()


def apply(update: Update) -> None:
    """Runs the edited definitions, and what depends on them."""

    for old, new in update.kept:
        replace_kept(old, new)

    merge_unfinished(update)

    if not update.init:
        return

    try:
        run_definitions(update)
    except EditError:
        unfinished[:] = update.init
        raise


def run_definitions(update: Update) -> None:
    """Runs init-time statements in the order the game would."""

    from renpy.livereload import removal

    for old, new in update.init:
        if new is not None:
            check_statement(old, new)

    removed = removal.find_removed(update)
    changes = Changes()
    changes.variables.update(removed.variables)
    gone = {id(i) for i in removed.statements}
    first = {id(new): None if id(old) in gone else old for old, new in update.init}
    python: dict[int, list[ast.stmt]] = {}
    python_nodes: list[Any] = []

    for old, new in update.init:
        match new:
            case renpy.ast.Define() | renpy.ast.Transform():
                changes.variables.add(variable_name(new))
            case renpy.ast.Python():
                statements = changed_python(old, new)
                python[id(new)] = statements
                prefix = (new.store + ".").removeprefix("store.")

                for i in statements:
                    found = {prefix + j for j in python_names([i])}

                    match i:
                        case ast.FunctionDef() if old is not None:
                            changes.functions |= found
                        case ast.ClassDef() if old is not None:
                            changes.classes |= found
                        case _:
                            changes.variables |= found
            case renpy.ast.Style():
                if not isinstance(new.style_name, str):
                    raise NeedsReload(f"{describe(new)} is for an indexed style")

    run = [new for _old, new in update.init if new is not None]
    known = {id(i) for i in run}
    names = set(changes.variables)
    calls = set(changes.functions)
    screens: list[Any] = []

    # Finds statements that use a variable, directly or through another.
    while names or calls:
        found = names
        found_calls = calls
        names = set()
        calls = set()

        for n in find_users(found, found_calls):
            # Each statement in Python can depend on the ones before.
            if id(n) in known and not isinstance(n, renpy.ast.Python):
                continue

            known.add(id(n))

            match n:
                case renpy.ast.Define() | renpy.ast.Transform():
                    check_statement(None, n)
                    run.append(n)
                    name = variable_name(n)

                    if name not in changes.variables:
                        changes.variables.add(name)
                        names.add(name)

                case renpy.ast.Image() | renpy.ast.Style():
                    run.append(n)
                case renpy.ast.Screen():
                    screens.append(n)
                case renpy.ast.UserStatement() if is_layered_image(n):
                    run.append(n)
                case renpy.ast.Default() | renpy.ast.TranslateString():
                    pass
                case renpy.ast.TranslateBlock() | renpy.ast.TranslatePython():
                    changes.languages.add(n.language)
                case renpy.ast.Python() if not n.hide:
                    python_nodes.append(n)
                    names |= python_users(n, python.setdefault(id(n), []), found, found_calls)
                case renpy.ast.Python() | renpy.ast.EarlyPython():
                    if any(runs_when_defined(i, found, found_calls) for i in python_body(n.code.source)):
                        raise NeedsReload(f"{describe(n)} uses a changed variable")
                case _:
                    raise NeedsReload(f"{describe(n)} uses a changed variable")

            changes.variables |= names

    running = {id(i) for i in run}
    run.extend({id(n): n for n in python_nodes if python[id(n)] and id(n) not in running}.values())
    changes.screens.update(i.screen.name for i in screens)

    if len(run) > 1:
        order = {id(n): i for i, n in enumerate(ordered_init())}
        run.sort(key=lambda n: (isinstance(n, renpy.ast.Default), order.get(id(n), len(order))))

    try:
        execute(run, first, python, changes, removed)
        refresh(changes, update)
    except (EditError, NeedsReload):
        raise
    except Exception as e:
        raise EditError([describe_error(e)])


def describe_error(e: Exception) -> str:
    te = renpy.error.TracebackException(e)
    return (
        "".join(te.format_exception_only()).strip()
        + "\n"
        + "\n".join(f'  File "{i.filename}", line {i.lineno}' for i in te.stack if not i.filename.startswith("renpy/"))
    )


def ordered_init() -> list[Any]:
    """Every init-time statement in the game, in running order."""

    rv = []

    for _priority, node in renpy.game.script.initcode:
        rv.extend(init_statements([node]))

    return rv


def execute(run: list[Any], old_nodes: dict[int, Any], python: dict[int, Any], changes: Changes, removed: Any) -> None:
    """Runs statements the way they run at init time."""

    from renpy.livereload import removal

    log = renpy.game.log
    store_dicts = renpy.python.store_dicts

    if log.current is not None:
        log.complete(False)

    renpy.python.begin_stores()

    exception_info = renpy.game.exception_info
    statement_name = renpy.ast.current_statement_name

    context = renpy.execution.Context(False)
    context.init_phase = True
    renpy.game.contexts.append(context)

    try:
        with renpy.exports.scriptexports.unlocked_config():
            removal.remove(removed, changes)

            for n in run:
                renpy.game.exception_info = f"While running {describe(n)}:"
                execute_one(n, old_nodes.get(id(n), n), python.get(id(n)), changes)

            renpy.atl.compile_all()

    finally:
        context.pop_all_dynamic()
        renpy.game.contexts.pop()
        renpy.game.exception_info = exception_info
        renpy.ast.current_statement_name = statement_name

        # Definitions belong to the game, not to a save.
        backup = renpy.python.clean_store_backup

        for name, sd in store_dicts.items():
            if sd.get("_constant", False) or name not in backup.store:
                continue

            new = renpy.pydict.DictItems(sd)
            changed = renpy.pydict.find_changes(sd.old, new, renpy.python.deleted)

            for k in changed or ():
                if k in sd and k not in sd.ever_been_changed:
                    backup.store[name][k] = sd[k]
                    backup.old[name][k] = sd[k]

            sd.begin()


def execute_one(node: Any, old: Any, python: Any, changes: Changes) -> None:
    match node:
        case renpy.ast.Define():
            replace(renpy.ast.define_statements, old if old is not None else node, None)
            node.execute()

        case renpy.ast.Transform():
            node.execute()

        case renpy.ast.Default():
            execute_default(node, old)

        case renpy.ast.Image():
            node.execute()
            changes.images.add(node.imgname)

        case renpy.ast.UserStatement():
            node.execute_init()
            changes.images.add(tuple(node.line.split(None, 1)[1].rstrip(":").split()))

        case renpy.ast.Screen():
            forget_screen(node.screen.name)
            node.execute()
            changes.screens.add(node.screen.name)

        case renpy.ast.Style():
            deferred = renpy.translation.deferred_styles
            changes.styles.add(node.style_name)

            if any(i is old for i in deferred) or (old is None and runs_deferred(node)):
                replace(deferred, old, node)
            else:
                changes.initial_styles.add(node.style_name)

        case renpy.ast.TranslateString():
            translator = renpy.game.script.translator.strings[node.language]
            translator.translations.pop(node.old, None)
            node.execute()
            changes.strings.add(node.language)

        case renpy.ast.TranslateBlock() | renpy.ast.TranslatePython():
            changes.languages.add(node.language)

        case renpy.ast.Python():
            run_python(node, python)


def replace(statements: list[Any], old: Any, new: Any) -> None:
    """Replaces a statement in a list, or adds it."""

    for i, n in enumerate(statements):
        if n is old:
            statements[i : i + 1] = [] if new is None else [new]
            return

    if new is not None:
        statements.append(new)


def replace_kept(old: Any, new: Any) -> None:
    """Replaces a statement that was parsed again without changing."""

    match new:
        case renpy.ast.Define():
            swap(renpy.ast.define_statements, old, new)
        case renpy.ast.Default() | renpy.ast.UserStatement():
            swap(renpy.ast.default_statements, old, new)
        case renpy.ast.Style():
            swap(renpy.translation.deferred_styles, old, new)


def swap(statements: list[Any], old: Any, new: Any) -> None:
    for i, n in enumerate(statements):
        if n is old:
            statements[i] = new


def execute_default(node: Any, old: Any) -> None:
    """Changes a variable the game hasn't changed itself."""

    ns, special = renpy.ast.get_namespace(node.store)

    if special and not keeps_value(node):
        raise NeedsReload(f"{describe(node)} sets up the game")

    replace(renpy.ast.default_statements, old, node)

    if special:
        ns.set_default(node.varname, renpy.python.py_eval_bytecode(node.code.bytecode))
        return

    sd = renpy.python.store_dicts[node.store]
    defaults_set = sd.get("_defaults_set", ())

    if node.varname not in defaults_set:
        # This is only set once the game started.
        if "_defaults_set" in renpy.python.store_dicts["store"]:
            node.execute_default(False)

        return

    if old is None or sd.get(node.varname) == renpy.python.py_eval_bytecode(old.code.bytecode):
        sd[node.varname] = renpy.python.py_eval_bytecode(node.code.bytecode)


################################################################################
# Python
################################################################################


# Decorators that only return their argument, or wrap it.
PLAIN_DECORATOR = re.compile(r"(renpy\.)?pure|(renpy\.)?const|(dataclasses\.)?dataclass(\(.*\))?")


def python_body(source: str) -> list[ast.stmt]:
    """Parses a Python block, which can be indented."""

    if source.startswith(" "):
        block = ast.parse("if True:\n" + source).body[0]
        assert isinstance(block, ast.If)
        return block.body

    return ast.parse(source).body


def changed_python(old: Any, new: Any) -> list[ast.stmt]:
    """The top-level Python statements that an edit changed."""

    before = [ast.dump(i) for i in python_body(old.code.source)] if old is not None else []
    rv = []

    for i in python_body(new.code.source):
        text = ast.dump(i)

        if text in before:
            before.remove(text)
        else:
            rv.append(i)

    python_names(rv)

    for i in rv:
        for d in getattr(i, "decorator_list", ()):
            if not PLAIN_DECORATOR.fullmatch(ast.unparse(d)):
                raise NeedsReload(f"{describe(new)} has a decorator that can't run again")

    return rv


def python_names(statements: list[ast.stmt], check: bool = True) -> set[str]:
    """The variables that Python statements define."""

    rv = set()

    for i in statements:
        match i:
            case ast.FunctionDef() | ast.ClassDef():
                rv.add(i.name)
            case ast.Assign(targets=[ast.Name(id=name)]) | ast.AnnAssign(target=ast.Name(id=name)):
                rv.add(name)
            case ast.Import() | ast.ImportFrom():
                rv.update(a.asname or a.name.split(".")[0] for a in i.names)
            case ast.Expr(value=ast.Constant()):
                pass
            case _ if check:
                raise NeedsReload("Python that runs when the game starts changed")
            case _:
                rv.add("*")

    return rv


def python_users(node: Any, statements: list[ast.stmt], names: set[str], calls: set[str]) -> set[str]:
    """Adds statements that use variables, returning what they define."""

    prefix = (node.store + ".").removeprefix("store.")
    known = {ast.dump(i) for i in statements}
    rv: set[str] = set()

    if prefix:
        names = names | {i.removeprefix(prefix) for i in names}
        calls = calls | {i.removeprefix(prefix) for i in calls}

    for i in python_body(node.code.source):
        if ast.dump(i) not in known and runs_when_defined(i, names, calls):
            statements.append(i)
            rv |= {prefix + j for j in python_names([i])}

    return rv


def run_python(node: Any, statements: list[ast.stmt] | None) -> None:
    """Runs changed Python, keeping the identity of functions."""

    if not statements:
        return

    code = node.code
    sd = renpy.python.store_dicts[node.store]

    # Compiling all of the code keeps its line numbers.
    tree = renpy.python.py_compile(code.source, "exec", code.filename, code.linenumber, ast_node=True)
    wanted = {ast.dump(i) for i in statements}
    body = [i for i, plain in zip(tree, python_body(code.source)) if ast.dump(plain) in wanted]

    names = python_names(statements)
    before = {i: sd[i] for i in names if i in sd}

    exec(compile(ast.Module(body, []), code.filename, "exec"), sd)

    for name, value in before.items():
        if (patched := patch(value, sd.get(name))) is not None:
            sd[name] = patched


def patch(old: Any, new: Any) -> Any:
    """Gives a function or class new code, or returns None."""

    if isinstance(old, types.FunctionType) and isinstance(new, types.FunctionType):
        if len(old.__code__.co_freevars) != len(new.__code__.co_freevars):
            return None

        old.__code__ = new.__code__
        old.__defaults__ = new.__defaults__
        old.__kwdefaults__ = new.__kwdefaults__
        old.__doc__ = new.__doc__
        old.__annotations__ = new.__annotations__

        return old

    if isinstance(old, type) and isinstance(new, type):
        if old.__bases__ != new.__bases__ or type(old) is not type(new):
            raise NeedsReload(f"the class {old.__name__} changed its bases")

        patch_class(old, new)
        return old

    return None


KEPT_ATTRIBUTES = ("__dict__", "__weakref__", "__module__", "__qualname__")


def patch_class(old: type, new: type) -> None:
    """Moves the contents of a class into the running one."""

    if old.__dict__.get("__slots__") != new.__dict__.get("__slots__"):
        raise NeedsReload(f"the class {old.__name__} changed its slots")

    for name in [i for i in vars(old) if i not in vars(new) and i not in KEPT_ATTRIBUTES]:
        delattr(old, name)

    for name, value in list(vars(new).items()):
        if name in KEPT_ATTRIBUTES:
            continue

        existing = vars(old).get(name)

        if isinstance(value, types.MemberDescriptorType):
            continue

        if isinstance(value, types.FunctionType):
            if isinstance(existing, types.FunctionType) and patch(existing, value) is not None:
                continue

            value = rebind(value, new, old)

        elif isinstance(value, (staticmethod, classmethod)):
            value = type(value)(rebind(value.__func__, new, old))

        elif isinstance(value, property):
            functions = [rebind(i, new, old) if i is not None else None for i in (value.fget, value.fset, value.fdel)]
            value = property(*functions, value.__doc__)

        setattr(old, name, value)


def rebind(function: Any, new: type, old: type) -> Any:
    """Copies a method, so super() finds the class it's in."""

    if not isinstance(function, types.FunctionType) or not function.__closure__:
        return function

    closure = tuple(types.CellType(old) if i.cell_contents is new else i for i in function.__closure__)

    rv = types.FunctionType(function.__code__, function.__globals__, function.__name__, function.__defaults__, closure)
    rv.__kwdefaults__ = function.__kwdefaults__
    rv.__dict__.update(function.__dict__)
    rv.__qualname__ = function.__qualname__
    rv.__doc__ = function.__doc__

    return rv


################################################################################
# Refreshing what's shown
################################################################################


def refresh(changes: Changes, update: Update) -> None:
    """Updates everything that was made from the old definitions."""

    language = renpy.game.preferences.language
    everything = bool(changes.styles or changes.strings & {language, None})
    screens = changes.screens

    if changes.images:
        refresh_images(changes.images)

    if changes.styles:
        refresh_styles(changes)

    if changes.languages & {language, None} or (
        changes.styles and renpy.game.script.translator.requires_init(language)
    ):
        renpy.translation.change_language(language, rebuild=True)
    elif changes.styles:
        renpy.style.build_styles()

    if screens:
        screens = refresh_screens(screens)

    if everything:
        for s in renpy.display.screen.screens.values():
            if s.ast is not None:
                s.ast.unprepare_screen()

    # Screens are prepared when they're next shown, or predicted.
    if changes.prepared:
        renpy.display.screen.analyzed = True
        renpy.display.screen.prepared = True

    shown = repoint_screens(screens, everything)

    mark_users(changes, update, shown)

    renpy.exports.restart_interaction()


def displayables() -> Iterable[tuple[Any, Any]]:
    """Every scene list entry in the game, with its context."""

    for context in renpy.game.contexts:
        for layer in context.scene_lists.layers.values():
            for entry in layer:
                yield context, entry


def refresh_images(names: set[tuple[str, ...]]) -> None:
    """Makes shown images look up their definitions again."""

    tags = {i[0] for i in names}

    def visit(d: Any) -> None:
        if isinstance(d, renpy.display.image.ImageReference) and d.target is not None:
            name = d.name if isinstance(d.name, tuple) else ()

            if name and name[0] in tags:
                d.target = None

    for _context, entry in displayables():
        entry.displayable.visit_all(visit)

    for d in list(renpy.display.image.images.values()):
        if isinstance(d, renpy.display.displayable.Displayable) and not isinstance(d, renpy.display.im.ImageBase):
            d.visit_all(visit)

    renpy.display.render.free_memory()


def runs_deferred(node: Any) -> bool:
    """True if a new style statement runs after the base."""

    deferred = {id(i) for i in renpy.translation.deferred_styles}

    for n in ordered_init():
        if id(n) in deferred:
            return True

        if n is node:
            return False

    return False


def with_takers(names: set[str], nodes: list[Any]) -> set[str]:
    """Adds the styles that take the properties of other styles."""

    rv = set(names)

    while found := {n.style_name for n in nodes if n.take in rv} - rv:
        rv |= found

    return rv


def refresh_styles(changes: Changes) -> None:
    """Runs the statements for the styles that changed."""

    translation = renpy.translation
    backup = translation.style_backup

    deferred = {id(i) for i in translation.deferred_styles}
    nodes = [n for n in ordered_init() if isinstance(n, renpy.ast.Style)]
    initial = [n for n in nodes if id(n) not in deferred]

    translation.deferred_styles[:] = [n for n in nodes if id(n) in deferred]

    base = with_takers(changes.initial_styles, initial)
    names = with_takers(changes.styles | base, nodes)

    if changed := base & python_styles():
        raise NeedsReload(f"Python changes the style {min(changed)}")

    for name in base:
        style = renpy.style.get_or_create_style(name)
        style.clear()
        style.set_parent(default_parent(name))

    for n in initial:
        if n.style_name in base:
            n.apply()

    for name in base:
        style = renpy.style.get_or_create_style(name)
        backup[(name,)] = (style.parent, renpy.style.copy_properties(style.properties))

    for name in names - base:
        style = renpy.style.get_or_create_style(name)
        parent, properties = backup.get((name,), (default_parent(name), []))

        style.clear()
        style.set_parent(parent)

        for i in properties:
            style.add_properties(i)

    for n in translation.deferred_styles:
        if n.style_name in names:
            n.apply()


changed_styles: set[str] | None = None


def default_parent(name: str) -> str | None:
    """The parent of a style that doesn't give one."""

    if name == "default":
        return None

    start, _, end = name.partition("_")
    return end if start and end else "default"


def python_styles() -> set[str]:
    """
    The styles that hold something style statements don't give them.
    """

    global changed_styles

    if changed_styles is not None:
        return changed_styles

    unknown = set()
    parents: dict[str, str | None] = {}
    keys: dict[str, list[set[str]]] = {}

    for n in ordered_init():
        if not isinstance(n, renpy.ast.Style) or not isinstance(n.style_name, str):
            continue

        if any(n is i for i in renpy.translation.deferred_styles):
            continue

        try:
            if n.variant is not None and not renpy.exports.variant(renpy.python.py_eval(n.variant)):
                continue

            found = set(n.properties)

            if "properties" in found:
                found.remove("properties")
                found.update(renpy.python.py_eval(n.properties["properties"]))
        except Exception:
            unknown.add(n.style_name)
            continue

        parents[n.style_name] = n.parent or parents.get(n.style_name, default_parent(n.style_name))
        properties = keys.setdefault(n.style_name, [])

        if n.clear:
            properties.clear()

        if n.take is not None:
            properties[:] = [set(i) for i in keys.get(n.take, ())]

        for i in properties:
            i.difference_update(n.delattr)

        if n.properties:
            properties.append(found)

    changed_styles = unknown

    for name, (parent, properties) in (renpy.translation.style_backup or {}).items():
        if len(name) == 1:
            expected = parents.get(name[0], default_parent(name[0]))

            if [set(i) for i in properties] != keys.get(name[0], []) or parent != (expected and (expected,)):
                changed_styles.add(name[0])

    return changed_styles


def forget_screen(name: str) -> None:
    """Forgets the analysis of a screen that is defined again."""

    scache = renpy.sl2.slast.scache

    for cache in (scache.const_analyzed, scache.not_const_analyzed):
        for key in [i for i in cache if i[0] == name]:
            del cache[key]


def refresh_screens(names: set[str]) -> set[str]:
    """Prepares screens, and the screens that use them."""

    screen = renpy.display.screen
    order = screen.sort_screens()

    if screen.use_cycle:
        raise EditError(["These screens use each other in a loop: " + ", ".join(screen.use_cycle)])

    names = set(names)

    for name in order:
        for s in screen.screens_by_name[name].values():
            if s.ast is not None and name not in names:
                used: list[str] = []
                s.ast.used_screens(used.append)

                if not names.isdisjoint(used):
                    names.add(name)

    screen.predict_cache.clear()

    for name in names:
        forget_screen(name)

        for s in screen.screens_by_name[name].values():
            if s.ast is not None:
                renpy.livereload.screens.reset(s.ast)

    return names


def repoint_screens(names: set[str], every: bool) -> set[str]:
    """Shows the new versions of screens, returning those shown."""

    shown = set()

    for _context, entry in displayables():
        d = entry.displayable

        if not isinstance(d, renpy.display.screen.ScreenDisplayable):
            continue

        name = d.screen_name[0]

        if not every and name not in names:
            continue

        shown.add(name)

        if (s := renpy.display.screen.get_screen_variant(name)) is None:
            continue

        d.screen = s
        d.cache = {}
        d.miss_cache = {}
        d.use_cache = {}

        d.modal = renpy.python.py_eval(s.modal, locals=d.scope)
        d.zorder = renpy.python.py_eval(s.zorder, locals=d.scope)

    renpy.display.screen.updated_screens.clear()

    return shown


def mark_users(changes: Changes, update: Update, shown: set[str]) -> None:
    """Marks statements that ran with the old definitions."""

    from renpy.livereload import catchup

    base = next((i for i in reversed(renpy.game.contexts) if i.rollback), None)

    if base is None or base.current is None:
        return

    # Dialogue and menus hold on to parts of their screens.
    if shown and base.info._current_interact_type != "screen":
        update.changed.add(base.current)

    used = changes.variables | changes.functions | changes.classes

    if not used:
        return

    wanted = wanted_words(used)
    namemap = renpy.game.script.namemap
    current = catchup.current_trace()
    sources: dict[str, list[str]] = {}

    for name in catchup.traced_names():
        node = namemap.get(name)

        if node is None or name in update.changed:
            continue

        # Dialogue that isn't shown any more looks the same.
        if isinstance(node, renpy.ast.Say) and name not in current and not renpy.store.nvl_list:
            continue

        if node.filename not in sources:
            sources[node.filename] = (edit.running_source(script_path(node.filename)) or "").split("\n")

        if not wanted.isdisjoint(words(statement_lines(node, sources[node.filename]))):
            update.changed.add(name)


def statement_lines(node: Any, lines: list[str]) -> list[str]:
    """The lines a statement was written on, without any block."""

    if not 0 < node.linenumber <= len(lines):
        return []

    first = lines[node.linenumber - 1]
    rv = [first]

    if isinstance(node, (renpy.ast.Label, renpy.ast.Menu, renpy.ast.If, renpy.ast.While)):
        return rv

    for i in lines[node.linenumber :]:
        if not edit.is_blank(i) and edit.indentation(i) <= edit.indentation(first):
            break

        rv.append(i)

    return rv
