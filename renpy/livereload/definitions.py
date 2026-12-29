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

import bisect
import operator
import re
from collections.abc import Callable, Iterable
from typing import Any

import renpy
from renpy.livereload import edit
from renpy.livereload.edit import Edit, EditError, NeedsReload, Update

# Stores whose variables are only read when the game starts.
FIXED_STORES = ("store.config", "store.build", "store.preferences", "store.persistent", "store._errorhandling")

# User statements that only define an image.
IMAGE_STATEMENTS = ("layeredimage",)


def layered_image_name(node) -> str | None:
    parsed = node.parsed
    if isinstance(parsed, tuple) and len(parsed) > 1 and hasattr(parsed[1], "name"):
        return parsed[1].name
    parts = node.line.split("#", 1)[0].split(None, 1)
    if len(parts) > 1:
        return parts[1].rstrip().removesuffix(":").strip()
    return None


def layered_image_tuple(node) -> tuple[str, ...] | None:
    name = layered_image_name(node)
    return tuple(name.split()) if name is not None else None


def _user_statement_identity(node):
    if is_layered_image(node) and (imgname := layered_image_tuple(node)) is not None:
        return ("layeredimage", " ".join(imgname))
    return node.line


def is_layered_image(node) -> bool:
    return isinstance(node, renpy.ast.UserStatement) and node.get_name() in IMAGE_STATEMENTS


INIT_ONLY = (
    renpy.ast.TranslateString,
    renpy.ast.TranslateBlock,
    renpy.ast.TranslatePython,
    renpy.ast.EarlyPython,
)


def init_statements(statements):
    """
    The statements that run at init time, in source order.
    """

    rv: list[Any] = []

    def visit(block, init: bool) -> None:
        for n in block:
            if isinstance(n, renpy.ast.Init):
                visit(n.block, True)
            elif init:
                rv.append(n)
                if isinstance(n, renpy.ast.If):
                    for _cond, entry_block in n.entries:
                        visit(entry_block, True)
                elif isinstance(n, renpy.ast.While):
                    visit(n.block, True)
                elif isinstance(n, renpy.ast.Menu):
                    for _label, _cond, item_block in n.items:
                        if item_block is not None:
                            visit(item_block, True)
            elif n.get_init() is not None or isinstance(n, INIT_ONLY):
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


def collect(change: Edit, update: Update) -> None:
    """
    Finds the init-time statements that an edit changed.
    """

    global all_indexed

    all_indexed = False

    new = init_statements(change.stmts)
    old = change.old_init

    if not new and not old:
        return

    pairs = {id(b): a for a, b in change.pairs}
    changed_old = {id(a) for a, _b in change.pairs}
    by_name = {i.name: i for i in old}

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


STORE_PREFIX = "store."
RENPY_STORE_PREFIX = "renpy.store."


def strip_store_prefix(name: str) -> str:
    if name.startswith(RENPY_STORE_PREFIX):
        return name.removeprefix(RENPY_STORE_PREFIX)
    return name.removeprefix(STORE_PREFIX)


def store_prefix(node) -> str:
    store = getattr(node, "store", None)
    return (store + ".").removeprefix(STORE_PREFIX) if store else ""


def variable_name(node) -> str:
    return store_prefix(node) + node.varname


# A variable or dotted attribute reference in script text.
WORD = re.compile(r"(?<![\w.])([^\W\d]\w*(?:\.[^\W\d]\w*)*)")


def words(lines: Iterable[str]) -> frozenset[str]:
    """
    The variables lines can use.
    """

    rv = set()

    for name in WORD.findall("\n".join(i for i in lines if not i.lstrip().startswith("#"))):
        name = strip_store_prefix(name)
        rv.add(name)

        while "." in name:
            name = name.rpartition(".")[0]
            rv.add(name)

    return frozenset(rv)


def wanted_words(names: Iterable[str], prefix: str = "") -> set[str]:
    """
    The words that show a use of variables, optionally within a named store `prefix`.
    """

    rv = set(names)
    if prefix:
        for name in names:
            if name.startswith(prefix):
                rv.add(name.removeprefix(prefix))
                # Also match sub-store relative names when a deeper store is active.
                sub = prefix
                while "." in sub[:-1]:
                    sub = sub.split(".", 1)[1]
                    if name.startswith(sub):
                        rv.add(name.removeprefix(sub))

    return rv


def script_path(elided: str) -> str:
    return renpy.lexer.unelide_filename(elided).replace("\\", "/")


# Each script's path, text, and init-time statements with their words.
index: dict[str, tuple[str, str | None, list[tuple[Any, frozenset[str]]]]] = {}


def is_indexed(elided: str) -> bool:
    entry = index.get(elided)
    return entry is not None and edit.running_source(entry[0]) is entry[1]


def rollback_context():
    """
    Returns the innermost context that participates in rollback, or None.
    """

    return next((i for i in reversed(renpy.game.contexts) if i.rollback), None)


def indexed_statements(elided: str):
    """
    Returns a script's init-time statements and the words they use.
    """

    if is_indexed(elided):
        return index[elided][2]

    path = script_path(elided)
    text = edit.running_source(path)
    root = renpy.game.script.file_stmts[elided]
    rv = []

    if text is not None and (statements := init_statements(root)):
        lines = text.split("\n")
        all_nodes = renpy.script.collapse_stmts(root)
        block_children: set[int] = set()
        for n in statements:
            if isinstance(n, renpy.ast.TranslateBlock):
                block_children.update(id(c) for c in renpy.script.collapse_stmts(n.block))

        starts = sorted({i.linenumber for i in all_nodes if id(i) not in block_children})

        for n in statements:
            if isinstance(n, (renpy.ast.Python, renpy.ast.EarlyPython)) and getattr(n, "code", None) is not None:
                stmt_lines = n.code.source.splitlines()
            else:
                place = bisect.bisect_right(starts, n.linenumber)
                end = starts[place] if place < len(starts) else len(lines) + 1
                stmt_lines = lines[n.linenumber - 1 : end - 1]
            rv.append((n, words(stmt_lines)))

    index[elided] = (path, text, rv)

    return rv


# The scripts that index_next still has to index.
unindexed: list[str] = []

# True once every script in file_stmts has been indexed since the last edit.
all_indexed: bool = False
_indexed_script_count: int = 0


def index_next() -> None:
    """
    Indexes a script while the game is idle.
    """

    global all_indexed, _indexed_script_count

    file_stmts = renpy.game.script.file_stmts
    if all_indexed and len(file_stmts) == _indexed_script_count:
        return

    if not unindexed:
        unindexed.extend(fn for fn in reversed(file_stmts) if not is_indexed(fn))

    if unindexed:
        indexed_statements(unindexed.pop())
        if not unindexed:
            all_indexed = True
            _indexed_script_count = len(file_stmts)
    else:
        all_indexed = True
        _indexed_script_count = len(file_stmts)


def find_users(names: set[str]):
    """
    The init-time statements that use variables.
    """

    wanted = wanted_words(names)
    by_prefix: dict[str, set[str]] = {}
    rv = []

    for elided in renpy.game.script.file_stmts:
        for n, used in indexed_statements(elided):
            if not wanted.isdisjoint(used):
                rv.append(n)
                continue
            prefix = store_prefix(n)
            if prefix:
                local_wanted = by_prefix.get(prefix)
                if local_wanted is None:
                    local_wanted = by_prefix[prefix] = wanted_words(names, prefix)
                if not local_wanted.isdisjoint(used):
                    rv.append(n)

    return rv


################################################################################
# Running definitions
################################################################################


class Changes:
    """
    What has to be refreshed after definitions run.
    """

    def __init__(self):
        self.variables: set[str] = set()
        self.images: set[tuple[str, ...]] = set()
        self.screens: set[str] = set()
        self.strings: set[str | None] = set()

        # Defining a screen makes the game prepare every screen.
        self.prepared: bool = renpy.display.screen.prepared


# Statements that can run again without a full reload.
RUNS_AGAIN = (
    renpy.ast.Transform,
    renpy.ast.Image,
    renpy.ast.Screen,
    renpy.ast.TranslateString,
)


def screen_keys(node) -> set[tuple[str, str | None]]:
    """
    The names and variants that a screen is known by.
    """

    try:
        variant = renpy.python.py_eval(node.screen.variant)
    except renpy.game.CONTROL_EXCEPTIONS:
        raise
    except Exception as e:
        raise EditError([describe_error(e)]) from e

    if variant is None or isinstance(variant, str):
        variant = [variant]

    return {(node.screen.name, i) for i in variant}


def same_definition(old, new) -> bool:
    if isinstance(old, renpy.ast.Screen):
        return (
            screen_keys(old) == screen_keys(new)
            and old.screen.tag == new.screen.tag
            and old.screen.layer == new.screen.layer
        )

    return defined_name(old) == defined_name(new)


def check_statement(old, new) -> None:
    """
    Raises NeedsReload if a statement can't run again in place.
    """

    if new is None:
        raise NeedsReload(f"{describe(old)} was removed")

    if old is not None and (type(old) is not type(new) or not same_definition(old, new)):
        raise NeedsReload(f"{describe(old)} was replaced or renamed")

    if isinstance(new, renpy.ast.TranslateEarlyBlock) or (
        not isinstance(new, RUNS_AGAIN) and not is_layered_image(new)
    ):
        raise NeedsReload(f"{describe(new)} runs when the game starts")

    store = getattr(new, "store", None)

    if store is None:
        return

    if store in FIXED_STORES:
        raise NeedsReload(f"{describe(new)} sets up the game")

    if store not in renpy.python.store_dicts:
        raise NeedsReload(f"{describe(new)} creates a store")


def describe(node) -> str:
    return f"the {type(node).__name__} statement at {node.filename}:{node.linenumber}"


# What two statements share if one replaces the other.
IDENTITIES: dict[type, Callable[[Any], Any]] = {
    renpy.ast.Image: operator.attrgetter("imgname"),
    renpy.ast.Screen: operator.attrgetter("screen.name", "screen.variant", "screen.tag", "screen.layer"),
    renpy.ast.TranslateString: operator.attrgetter("language", "old"),
    renpy.ast.UserStatement: _user_statement_identity,
}


def defined_name(node):
    if isinstance(node, (renpy.ast.Define, renpy.ast.Default, renpy.ast.Transform)):
        return variable_name(node)

    identity = IDENTITIES.get(type(node))
    return identity(node) if identity is not None else None


# Pairs of old and new statements that raised an error.
unfinished: list[tuple[Any, Any]] = []


def merge_unfinished(update: Update) -> None:
    """
    Adds statements that raised errors to an update.
    """

    by_old = {id(old): i for i, (old, _new) in enumerate(update.init) if old is not None}
    by_name = {
        defined_name(new): i
        for i, (_old, new) in enumerate(update.init)
        if new is not None and defined_name(new) is not None
    }
    kept = {id(old): new for old, new in update.kept}

    for old, new in unfinished:
        if new is not None and (index := by_old.get(id(new))) is not None:
            update.init[index] = (old, update.init[index][1])
        elif new is None and old is not None and defined_name(old) in by_name:
            continue
        else:
            update.init.append((old, kept.get(id(new), new) if new is not None else None))

    update.init[:] = [i for i in update.init if i != (None, None)]
    unfinished.clear()


def apply(update: Update) -> None:
    """
    Runs the edited definitions, and what depends on them.
    """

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
    """
    Runs init-time statements in the order the game would.
    """

    for old, new in update.init:
        check_statement(old, new)

    changes = Changes()
    first = {id(new): old for old, new in update.init if new is not None}
    run = [new for _old, new in update.init if new is not None]

    for new in run:
        if isinstance(new, renpy.ast.Transform):
            changes.variables.add(variable_name(new))

    add_users(changes, run)

    if len(run) > 1:
        order = {id(n): i for i, n in enumerate(ordered_init())}
        run.sort(key=lambda n: order.get(id(n), len(order)))

    try:
        execute(run, first, changes)
    except renpy.game.CONTROL_EXCEPTIONS:
        raise
    except (EditError, NeedsReload):
        raise
    except Exception as e:
        if changes.screens or changes.images:
            refresh(changes, update)
        raise EditError([describe_error(e)]) from e

    try:
        refresh(changes, update)
    except renpy.game.CONTROL_EXCEPTIONS:
        raise
    except (EditError, NeedsReload):
        raise
    except Exception as e:
        raise EditError([describe_error(e)]) from e


def add_users(changes: Changes, run: list[Any]) -> None:
    """
    Plans statements that use what changed, directly or through another.
    """

    known = {id(i) for i in run}
    names = set(changes.variables)

    while names:
        found = names
        names = set()

        for n in find_users(found):
            if id(n) in known:
                continue

            known.add(id(n))
            names |= add_user(n, changes, run)
            changes.variables |= names


def add_user(node, changes: Changes, run: list[Any]) -> set[str]:
    """
    Plans a statement, returning the variables this changes.
    """

    match node:
        case renpy.ast.Transform():
            check_statement(None, node)
            run.append(node)
            return {variable_name(node)} - changes.variables
        case renpy.ast.Image():
            run.append(node)
        case renpy.ast.UserStatement() if is_layered_image(node):
            run.append(node)
        case renpy.ast.Screen():
            changes.screens.add(node.screen.name)
        case _ if not isinstance(node, renpy.ast.TranslateString):
            raise NeedsReload(f"{describe(node)} uses a changed variable")

    return set()


def describe_error(e: Exception) -> str:
    te = renpy.error.TracebackException(e)
    return (
        "".join(te.format_exception_only()).strip()
        + "\n"
        + "\n".join(
            f'  File "{i.filename}", line {i.lineno}'
            for i in te.stack
            if not i.filename.replace("\\", "/").startswith("renpy/")
        )
    )


def ordered_init():
    """
    Every init-time statement in the game, in running order.
    """

    rv = []

    for _priority, node in renpy.game.script.initcode:
        rv.extend(init_statements([node]))

    return rv


def execute(run, old_nodes, changes: Changes) -> None:
    """
    Runs statements the way they run at init time.
    """

    log = renpy.game.log
    store_dicts = renpy.python.store_dicts

    if log.current is not None:
        prev_ebc = {name: set(keys) for name, keys in log.current.delta_ebc.items()}
        log.complete(True)
        for name, keys in prev_ebc.items():
            log.current.delta_ebc.setdefault(name, set()).update(keys)
    else:
        for sd in store_dicts.values():
            sd.get_changes(True, None)

    renpy.python.begin_stores()

    exception_info = renpy.game.exception_info
    statement_name = renpy.ast.current_statement_name

    context = renpy.execution.Context(False)
    context.init_phase = True
    renpy.game.contexts.append(context)

    try:
        for n in run:
            renpy.game.exception_info = f"While running {describe(n)}:"
            execute_one(n, old_nodes.get(id(n), n), changes)

        renpy.atl.compile_all()

    finally:
        context.pop_all_dynamic()
        renpy.game.contexts.pop()
        renpy.game.exception_info = exception_info
        renpy.ast.current_statement_name = statement_name

        # Sync any definition changes that ran into clean_store_backup (even if
        # a later statement raised) before advancing sd.old, so retries stay consistent.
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


def _dedupe_image_names(name) -> None:
    full_name = " ".join(name)
    image_names = renpy.display.image.image_names
    seen = False
    kept = []
    for item in image_names:
        if item == full_name:
            if seen:
                continue
            seen = True
        kept.append(item)
    if len(kept) != len(image_names):
        image_names[:] = kept


def execute_one(node, old, changes: Changes) -> None:
    match node:
        case renpy.ast.Transform():
            if getattr(node, "atl", None) is not None:
                node.atl.forget_analysis()
                node.analyze()
            node.execute()

        case renpy.ast.Image():
            if getattr(node, "atl", None) is not None:
                node.atl.forget_analysis()
                node.analyze()
            node.execute()
            _dedupe_image_names(node.imgname)
            changes.images.add(node.imgname)

        case renpy.ast.UserStatement():
            node.execute_init()
            if (imgname := layered_image_tuple(node)) is not None:
                _dedupe_image_names(imgname)
                changes.images.add(imgname)

        case renpy.ast.Screen():
            old_variants = renpy.display.screen.screens_by_name.get(node.screen.name, {})
            for old_screen in list(old_variants.values()):
                if old_screen.ast is not None:
                    renpy.livereload.screens.reset(old_screen.ast)
            forget_screen(node.screen.name)
            node.execute()
            changes.screens.add(node.screen.name)

        case renpy.ast.TranslateString():
            translator = renpy.game.script.translator.strings[node.language]
            if old is not None:
                translator.translations.pop(node.old, None)
                translator.translation_loc.pop(node.old, None)
            node.execute()
            changes.strings.add(node.language)


def replace_kept(old, new) -> None:
    """
    Replaces a statement that was parsed again without changing.
    """

    match new:
        case renpy.ast.Define():
            swap(renpy.ast.define_statements, old, new)
        case renpy.ast.Default() | renpy.ast.UserStatement():
            swap(renpy.ast.default_statements, old, new)
        case renpy.ast.Style():
            swap(renpy.translation.deferred_styles, old, new)


def swap(statements, old, new) -> None:
    for i, n in enumerate(statements):
        if n is old:
            statements[i] = new
            return


################################################################################
# Refreshing what's shown
################################################################################


def refresh(changes: Changes, update: Update) -> None:
    """
    Updates everything that was made from the old definitions.
    """

    language = renpy.game.preferences.language
    everything = bool(changes.strings & {language, None})
    screens = changes.screens

    if changes.images:
        refresh_images(changes.images)

    if screens:
        screens = refresh_screens(screens)

    if everything:
        refresh_texts()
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


def displayables():
    """
    Every scene list entry in the game, with its context.
    """

    for context in renpy.game.contexts:
        for layer in context.scene_lists.layers.values():
            for entry in layer:
                yield context, entry


def refresh_texts() -> None:
    """
    Makes shown Text displayables re-translate and re-layout after string
    translation edits.
    """

    sentinel = object()

    def visit(d) -> None:
        if isinstance(d, renpy.text.text.Text):
            d.language = sentinel

    for _context, entry in displayables():
        entry.displayable.visit_all(visit)

    renpy.display.render.free_memory()


def refresh_images(names: set[tuple[str, ...]]) -> None:
    """
    Makes shown images look up their definitions again.
    """

    tags = {i[0] for i in names}

    def visit(d) -> None:
        if isinstance(d, renpy.display.image.ImageReference) and (d.target is not None or d.param_target is not None):
            name = d.name if isinstance(d.name, tuple) else ()

            if name and name[0] in tags:
                d.target = None
                d.param_target = None
        elif isinstance(d, renpy.display.image.DynamicImage) and (d.target is not None or d.raw_target is not None):
            d.target = None
            d.raw_target = None

    for _context, entry in displayables():
        entry.displayable.visit_all(visit)

    for d in renpy.display.image.images.values():
        if isinstance(d, renpy.display.displayable.Displayable) and not isinstance(d, renpy.display.im.ImageBase):
            d.visit_all(visit)

    renpy.display.render.free_memory()


def forget_screen(name: str) -> None:
    """
    Forgets the analysis of a screen that is defined again.
    """

    scache = renpy.sl2.slast.scache

    for cache in (scache.const_analyzed, scache.not_const_analyzed):
        for key in [i for i in cache if i[0] == name]:
            del cache[key]


def add_screen_users(names: set[str], order: list[str]) -> None:
    screens = renpy.display.screen.screens_by_name

    for name in order:
        for s in screens[name].values():
            if s.ast is None or name in names:
                continue

            used: list[str] = []
            s.ast.used_screens(used.append)

            if not names.isdisjoint(used):
                names.add(name)


def refresh_screens(names):
    """
    Clears caches for `names` and screens that use them.
    """

    screen = renpy.display.screen
    order = screen.sort_screens()

    if screen.use_cycle:
        cycle = ", ".join(sorted(screen.use_cycle))
        raise EditError([f"The following screens use each other in a loop: {cycle}. This is not allowed."])

    names = set(names)
    add_screen_users(names, order)

    screen.predict_cache.clear()

    for name in names:
        forget_screen(name)

        for s in screen.screens_by_name[name].values():
            if s.ast is not None:
                renpy.livereload.screens.reset(s.ast)

    return names


def repoint_screens(names: set[str], every: bool) -> set[str]:
    """
    Shows the new versions of screens, returning those shown.
    """

    shown = set()
    planned = []

    for context, entry in displayables():
        d = entry.displayable

        if not isinstance(d, renpy.display.screen.ScreenDisplayable):
            continue

        name = d.screen_name[0]

        if not every and name not in names:
            continue

        shown.add(name)

        if (s := renpy.display.screen.get_screen_variant(name)) is None:
            continue

        old_screen = d.screen
        old_default_zorder = None
        old_zorder_failed = False
        if old_screen is not None:
            try:
                old_default_zorder = renpy.python.py_eval(old_screen.zorder, locals=d.scope)
            except renpy.game.CONTROL_EXCEPTIONS:
                raise
            except Exception:
                old_zorder_failed = True

        new_defaults = {}
        eval_scope = dict(d.scope)
        if old_screen is not None and old_screen.parameters is not None:
            old_params = old_screen.parameters.parameters
            new_params = s.parameters.parameters if s.parameters is not None else {}
            has_varkw = any(p.kind == p.VAR_KEYWORD for p in new_params.values())
            if not has_varkw:
                for p_name, p in old_params.items():
                    if p.kind not in (p.VAR_POSITIONAL, p.VAR_KEYWORD) and p_name not in new_params:
                        raise NeedsReload(f"screen {name} removed parameter {p_name}")

        if s.parameters is not None:
            for p_name, param in s.parameters.parameters.items():
                if p_name not in eval_scope:
                    if param.kind in (param.VAR_POSITIONAL, param.VAR_KEYWORD):
                        continue
                    if param.default is None:
                        raise NeedsReload(f"screen {name} added required parameter {p_name}")
                    value = renpy.python.py_eval(param.default, locals=eval_scope)
                    new_defaults[p_name] = value
                    eval_scope[p_name] = value

        new_modal = renpy.python.py_eval(s.modal, locals=eval_scope)
        new_zorder = renpy.python.py_eval(s.zorder, locals=eval_scope)
        planned.append(
            (context, entry, d, s, new_defaults, new_modal, new_zorder, old_default_zorder, old_zorder_failed)
        )

    zorder_changed: set[tuple[Any, str]] = set()
    for context, entry, d, s, new_defaults, new_modal, new_zorder, old_default_zorder, old_zorder_failed in planned:
        d.screen = s
        d._location = s.location
        d.cache = {}
        d.miss_cache = {}
        d.use_cache = {}
        d.scope.update(new_defaults)
        d.modal = new_modal

        if new_zorder != d.zorder and not old_zorder_failed and (
            old_default_zorder is None or d.zorder == old_default_zorder
        ):
            d.zorder = new_zorder
            if d.layer and d.layer in context.scene_lists.layers:
                layer_list = context.scene_lists.layers[d.layer]
                for idx, item in enumerate(layer_list):
                    if item is entry:
                        updated = entry.copy()
                        updated.zorder = new_zorder
                        layer_list[idx] = updated
                        break
                zorder_changed.add((context, d.layer))

    for context, layer in zorder_changed:
        sl = context.scene_lists
        if layer in sl.layers:
            sl.layers[layer].sort(key=lambda sle: sle.zorder)

    renpy.display.screen.updated_screens.clear()

    return shown


def mark_users(changes: Changes, update: Update, shown: set[str]) -> None:
    """
    Marks statements that ran with the old definitions.
    """

    catchup = renpy.livereload.catchup

    base = rollback_context()

    if base is None or base.current is None:
        return

    # Dialogue and menus hold on to parts of their screens.
    if shown and base.info._current_interact_type != "screen":
        update.changed.add(base.current)

    used = changes.variables

    if not used:
        return

    wanted = wanted_words(used)
    by_prefix: dict[str, set[str]] = {}
    namemap = renpy.game.script.namemap
    current = catchup.current_trace()
    sources: dict[str, list[str]] = {}

    for name in catchup.traced_names() - update.changed:
        node = namemap.get(name)

        # Dialogue that isn't shown any more looks the same.
        if node is None or (
            isinstance(node, renpy.ast.Say) and name not in current and not getattr(renpy.store, "nvl_list", None)
        ):
            continue

        stmt_words = words(statement_lines(node, source_lines(node.filename, sources)))
        matched = not wanted.isdisjoint(stmt_words)
        if not matched and (prefix := store_prefix(node)):
            local_wanted = by_prefix.get(prefix)
            if local_wanted is None:
                local_wanted = by_prefix[prefix] = wanted_words(used, prefix)
            matched = not local_wanted.isdisjoint(stmt_words)

        if matched:
            if getattr(node, "atl", None) is not None:
                node.atl.forget_analysis()
                node.analyze()
            update.changed.add(name)


def is_blank(line: str) -> bool:
    line = line.strip()
    return not line or line.startswith("#")


def advance_triple_quote(line: str, state: str | None) -> str | None:
    """
    Scans `line` for triple-quoted strings, returning the updated open delimiter
    state (or None when outside a triple-quoted string).
    """

    i = 0
    n = len(line)
    in_single: str | None = None

    while i < n:
        ch = line[i]
        if state is not None:
            if ch == "\\":
                i += 2
                continue
            if line.startswith(state, i):
                state = None
                i += 3
                continue
            i += 1
        elif in_single is not None:
            if ch == "\\":
                i += 2
                continue
            if ch == in_single:
                in_single = None
            i += 1
        elif ch == "#":
            break
        elif line.startswith('"""', i) or line.startswith("'''", i):
            state = line[i : i + 3]
            i += 3
        elif ch in ('"', "'"):
            in_single = ch
            i += 1
        else:
            i += 1

    return state


def source_lines(filename: str, sources: dict[str, list[str]]) -> list[str]:
    """
    The lines of a running script, which `sources` keeps.
    """

    if filename not in sources:
        sources[filename] = (edit.running_source(script_path(filename)) or "").split("\n")

    return sources[filename]


def statement_lines(node, lines: list[str]) -> list[str]:
    """
    The lines a statement was written on, without any block.
    """

    if isinstance(node, (renpy.ast.Python, renpy.ast.EarlyPython)) and getattr(node, "code", None) is not None:
        return node.code.source.splitlines()

    if not 0 < node.linenumber <= len(lines):
        return []

    first = lines[node.linenumber - 1]
    base_indent = edit.indentation(first)
    rv = [first]

    if isinstance(node, (renpy.ast.Label, renpy.ast.While)):
        return rv

    if isinstance(node, renpy.ast.If):
        for line in lines[node.linenumber :]:
            if is_blank(line):
                continue
            indent = edit.indentation(line)
            if indent < base_indent:
                break
            stripped = line.lstrip()
            if indent == base_indent:
                if stripped.startswith(("elif ", "else:")):
                    rv.append(line)
                else:
                    break
        return rv

    if isinstance(node, renpy.ast.Menu):
        choice_indent: int | None = None
        for line in lines[node.linenumber :]:
            if is_blank(line):
                continue
            indent = edit.indentation(line)
            if indent <= base_indent:
                break
            if choice_indent is None:
                choice_indent = indent
            if indent == choice_indent:
                rv.append(line)
        return rv

    in_triple = advance_triple_quote(first, None)

    for i in lines[node.linenumber :]:
        if in_triple is None and not is_blank(i) and edit.indentation(i) <= base_indent:
            break

        rv.append(i)
        in_triple = advance_triple_quote(i, in_triple)

    return rv
