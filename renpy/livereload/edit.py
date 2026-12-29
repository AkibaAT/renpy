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
import collections
import dataclasses
import difflib
import io
import re
import sys
from collections.abc import Callable
from typing import Any

import renpy

type Name = str | tuple[Any, ...]


class NeedsReload(Exception):
    """
    The edit can only be applied by a full reload.
    """


class EditError(Exception):
    """
    The edited script has errors.
    """

    def __init__(self, messages: list[str]):
        super().__init__("\n\n".join(messages))
        self.messages = messages


# Script text matching the running script, by path.
sources: dict[str, str] = {}

# Live executing statements kept in sync across multiple edits.
active_nodes: dict[Name, list[Any]] = {}

# Files whose .rpyc is older than the running script.
stale_files: set[str] = set()

# Statements that change how the rest of a file parses.
FILE_STATE = re.compile(r"^ *rpy +", re.MULTILINE)

TRANSLATES = (renpy.ast.Translate, renpy.ast.TranslateSay)


def is_script(fn: str) -> bool:
    return fn.endswith((".rpy", "_ren.py"))


def read_source(fn: str) -> str:
    """
    Reads a script with the newlines the lexer sees.
    """
    try:
        with open(fn, "r", encoding="utf-8") as f:
            return f.read()
    except UnicodeDecodeError as e:
        raise EditError([f"{fn}: invalid UTF-8 ({e})"]) from e


def decode(data: bytes) -> str:
    """
    Decodes a script the way read_source does.
    """
    with io.TextIOWrapper(io.BytesIO(data), encoding="utf-8") as f:
        return f.read()


def forget_source(fn: str) -> None:
    """
    Called when the running script is changed by something else.
    """

    fn = renpy.lexer.unelide_filename(fn).replace("\\", "/")
    sources.pop(fn, None)
    renpy.game.script.sources.pop(fn, None)


def running_source(fn: str) -> str | None:
    """
    The text of a running script, if it's known.
    """

    if (data := renpy.game.script.sources.pop(fn, None)) is not None:
        sources[fn] = decode(data)

    return sources.get(fn)


def indentation(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


################################################################################
# Comparing statements
################################################################################


def link_names(node):
    """
    The names of the statements that can follow a statement.
    """

    rv = [node.next]

    if isinstance(node, renpy.ast.Menu):
        rv.extend(i[2][0] for i in node.items if i[2])
    elif isinstance(node, renpy.ast.If):
        rv.extend(i[1][0] for i in node.entries if i[1])
    elif isinstance(node, renpy.ast.While):
        rv.extend(node.block[:1])

    return tuple(None if i is None else i.name for i in rv)


def argument_key(info):
    return None if info is None else info.get_code()


def menu_choice_key(menu):
    return (
        tuple((i[0], i[1], i[2] is None) for i in menu.items),
        tuple(argument_key(i) for i in menu.item_arguments or ()),
    )


def own_text(lines: list[tuple[str, int, str]], numbers: list[int], start: int, end: int) -> tuple[str, ...]:
    """
    A statement's logical lines, up to a line number.
    """

    first = max(bisect.bisect_right(numbers, start) - 1, 0)
    texts = [i[2] for i in lines[first : bisect.bisect_left(numbers, end)]]

    if not texts:
        return ()

    indent = indentation(texts[0])
    rv = [texts[0][indent:]]

    for i in texts[1:]:
        if indentation(i) <= indent:
            break

        rv.append(i[indent:])

    return tuple(rv)


def content_keys(nodes, lines: list[tuple[str, int, str]]):
    """
    A value for each statement that changes with its content.
    """

    numbers = [i[1] for i in lines]
    starts = sorted({i.linenumber for i in nodes})
    rv: list[Any] = []

    for n in nodes:
        key: Any

        match n:
            case renpy.ast.Say():
                language = getattr(n, "language", None)
                identifier = n.identifier if (language is not None or n.explicit_identifier) else None
                key = (
                    n.who,
                    n.what,
                    n.with_,
                    n.interact,
                    n.attributes,
                    n.temporary_attributes,
                    argument_key(n.arguments),
                    identifier,
                    language,
                    n.rollback,
                )
            case renpy.ast.Menu():
                key = (
                    menu_choice_key(n),
                    n.has_caption,
                    n.set,
                    n.with_,
                    argument_key(n.arguments),
                    n.rollback,
                )
            case renpy.ast.If():
                key = tuple(i[0] for i in n.entries)
            case renpy.ast.While():
                key = n.condition
            case renpy.ast.Label():
                key = (n.name, str(n.parameters), n.hide)
            case renpy.ast.Init():
                key = n.priority
            case renpy.ast.Translate():
                key = (n.identifier, n.language)
            case renpy.ast.TranslateString():
                key = (n.language, n.old, n.new)
            case renpy.ast.EndTranslate():
                key = None
            case _:
                end = bisect.bisect_right(starts, n.linenumber)
                key = own_text(lines, numbers, n.linenumber, starts[end] if end < len(starts) else sys.maxsize)

        kind = renpy.ast.Say if isinstance(n, renpy.ast.Say) else type(n)
        rv.append((kind, key))

    return rv


def is_wrapper(node) -> bool:
    """
    True if the translation system made the statement.
    """
    return isinstance(node, (renpy.ast.Translate, renpy.ast.EndTranslate)) and (
        isinstance(node.name, tuple) and node.name[-1] in ("translate", "end_translate")
    )


def diff_info(node):
    """
    Returns diff_info normalized so default-language TranslateSay matches Say.
    """

    if isinstance(node, renpy.ast.TranslateSay) and node.language is None:
        return (renpy.ast.Say, node.who, node.what)
    return node.diff_info()


def match_statements(old, new, old_keys, new_keys) -> dict[int, int]:
    """
    Maps each new statement's index to its old counterpart.
    """

    rv: dict[int, int] = {}

    def match(old_range: range, new_range: range, stage: int) -> None:
        while old_range and new_range and old_keys[old_range[0]] == new_keys[new_range[0]]:
            rv[new_range[0]] = old_range[0]
            old_range, new_range = old_range[1:], new_range[1:]

        tail = []

        while old_range and new_range and old_keys[old_range[-1]] == new_keys[new_range[-1]]:
            tail.append((new_range[-1], old_range[-1]))
            old_range, new_range = old_range[:-1], new_range[:-1]

        rv.update(tail)

        if not old_range or not new_range or stage == len(stages):
            return

        old_values, new_values = stages[stage]
        sm = difflib.SequenceMatcher(
            None,
            [old_values(i) for i in old_range],
            [new_values(i) for i in new_range],
            autojunk=len(new_range) > 1000,
        )

        old_pos = new_pos = 0

        for old_start, new_start, size in sm.get_matching_blocks():
            match(old_range[old_pos:old_start], new_range[new_pos:new_start], stage + 1)

            for i in range(size):
                rv[new_range[new_start + i]] = old_range[old_start + i]

            old_pos = old_start + size
            new_pos = new_start + size

    stages: list[tuple[Callable[[int], Any], Callable[[int], Any]]] = [
        (old_keys.__getitem__, new_keys.__getitem__),
        (lambda i: diff_info(old[i]), lambda i: diff_info(new[i])),
        (lambda i: old_keys[i][0], lambda i: new_keys[i][0]),
    ]

    match(range(len(old)), range(len(new)), 0)

    return rv


################################################################################
# Loading an edit
################################################################################


@dataclasses.dataclass
class Edit:
    """
    A parsed edit, ready to replace a file's statements.
    """

    filename: str
    elided: str
    text: str
    root: list[Any]
    stmts: list[Any]

    old_flat: list[Any]
    new_flat: list[Any]

    changed: set[Name]
    "Statements with different content, and removed statements."

    added: set[Name]

    moved: dict[Name, Name]
    "Maps each removed statement to the one in its place."

    changed_menus: set[Name]
    "Menu statements whose choices changed."

    pairs: list[tuple[Any, Any]]
    "Matching old and new statements with different content."

    old_init: list[Any]
    "The init-time statements being replaced."


@dataclasses.dataclass
class Update:
    """
    What changed in the running script.
    """

    changed: set[Name] = dataclasses.field(default_factory=set)
    relinked: set[Name] = dataclasses.field(default_factory=set)
    added: set[Name] = dataclasses.field(default_factory=set)
    moved: dict[Name, Name] = dataclasses.field(default_factory=dict)
    changed_menus: set[Name] = dataclasses.field(default_factory=set)

    init: list[tuple[Any, Any]] = dataclasses.field(default_factory=list)
    "Pairs of old and new init-time statements, or None."

    kept: list[tuple[Any, Any]] = dataclasses.field(default_factory=list)
    "Pairs of init-time statements with the same content."


# Expressions known to compile, as (hashcode, mode) pairs, by script.
checked: dict[str, set[tuple[int, str]]] = {}


def unchecked_expressions():
    """
    Returns the parsed expressions that aren't known to compile.
    """

    parsed = renpy.parser.parsed_expressions

    # Finding what the game compiled takes longer than compiling these.
    if len(parsed) < 200:
        return parsed

    cache = renpy.python.compile_cache.new_bytecode_cache
    rv = []

    for item in parsed:
        expr = item[0]
        mode = "eval" if item[1] == "unknown" else item[1]
        filename = expr.filename
        if filename not in checked:
            checked[filename] = {(k[0], k[3]) for k in cache if k[2] == filename}
        if (expr.hashcode, mode) not in checked[filename]:
            rv.append(item)

    return rv


def take_errors() -> list[str]:
    """
    Returns and clears the errors found while parsing.
    """
    renpy.game.script.all_pycode = []
    renpy.parser.parsed_expressions = []
    return renpy.parser.get_parse_errors()


def logical_lines(fn: str, text: str) -> list[tuple[str, int, str]]:
    return renpy.lexer.list_logical_lines(fn, text)


def compile_file(fn: str, text: str):
    """
    Parses and compiles the text of a file, omitting the implicit trailing Return.
    """

    take_errors()
    old_deferred = renpy.parser.deferred_parse_errors
    old_flags = dict(renpy.python.file_compiler_flags)
    renpy.parser.deferred_parse_errors = collections.defaultdict(list)

    try:
        try:
            parsed = renpy.parser.parse(fn, text)
            stmts = parsed[:-1] if parsed else []
            renpy.game.script.update_bytecode(unchecked_expressions())
        except renpy.lexer.ParseError as e:
            renpy.parser.parse_errors.append(e.message)
            stmts = []

        messages = take_errors()
    finally:
        renpy.parser.deferred_parse_errors = old_deferred
        renpy.python.file_compiler_flags.clear()
        renpy.python.file_compiler_flags.update(old_flags)

    if messages:
        raise EditError(messages)

    return stmts


def check_file_state(old_text: str, new_text: str, statements) -> None:
    """
    Raises NeedsReload if an edit changes how files are parsed.
    """

    if not any(isinstance(i, (renpy.ast.RPY, renpy.ast.Testcase)) for i in statements):
        return

    old_rpy = [i.strip() for i in old_text.splitlines() if FILE_STATE.match(i)]
    new_rpy = [i.strip() for i in new_text.splitlines() if FILE_STATE.match(i)]

    if old_rpy != new_rpy or any(isinstance(i, renpy.ast.Testcase) for i in statements):
        raise NeedsReload("the file has testcases, or its rpy statements changed")


def reuse_names(matched) -> None:
    """
    Names new statements like the old ones they match.
    """

    used: set[Name] = set()

    for old, new in matched:
        if new.name is None and isinstance(old.name, tuple) and old.name not in used:
            new.name = old.name
            used.add(new.name)


def _check_labels(new_flat, old_names: set[Name], seen: dict[str, Any] | None = None) -> None:
    """
    Raises EditError if a label is defined twice.
    """

    if renpy.config.allow_duplicate_labels:
        return

    labels: dict[str, Any] = {} if seen is None else seen

    for node in new_flat:
        if not isinstance(node.name, str):
            continue

        other = labels.get(node.name)

        if other is None and node.name not in old_names:
            other = renpy.game.script.namemap.get(node.name)

        if other is not None:
            error = renpy.lexer.ParseError(
                f"The label {node.name} is also defined at {other.filename}:{other.linenumber}.",
                node.filename,
                node.linenumber,
            )
            raise EditError([error.message])

        labels[node.name] = node


def check_duplicate_ids(new_flat, replaced_ids: set[int], seen: dict[str, Any] | None = None) -> None:
    """
    Raises EditError if a translation identifier is defined twice.
    """

    translator = renpy.game.script.translator
    ids: dict[str, Any] = {} if seen is None else seen

    for node in new_flat:
        if not isinstance(node, TRANSLATES) or node.language is not None:
            continue

        other = ids.get(node.identifier)
        if other is None:
            existing = translator.default_translates.get(node.identifier)
            if existing is not None and id(existing) not in replaced_ids:
                other = existing

        if other is not None:
            error = renpy.lexer.ParseError(
                f"Line with id {node.identifier} appears twice. "
                f"The other line is {other.filename}:{other.linenumber}",
                node.filename,
                node.linenumber,
            )
            raise EditError([error.message])

        ids[node.identifier] = node


def check_batch_labels(edits: list[Edit]) -> None:
    """
    Validates label and translation-id uniqueness across a multi-file batch so
    definitions can move between files or within a file.
    """

    removed_names = {i.name for e in edits for i in e.old_flat if isinstance(i.name, str)}
    replaced_ids = {id(i) for e in edits for i in e.old_flat}
    seen_labels: dict[str, Any] = {}
    seen_ids: dict[str, Any] = {}

    for e in edits:
        _check_labels(e.new_flat, removed_names, seen_labels)
        check_duplicate_ids(e.new_flat, replaced_ids, seen_ids)


def find_moved(old_nodes, new_flat, matches: dict[int, int], end) -> dict[Name, Name]:
    """
    Maps statements that were removed to what is in their place.

    `end`
        The name of the trailing Return statement.
    """

    new_names = {i.name for i in new_flat}
    reverse = {v: k for k, v in matches.items()}
    rv: dict[Name, Name] = {}
    position = 0

    for index, node in enumerate(old_nodes):
        if index in reverse:
            place = reverse[index]
            position = place + 1
        else:
            place = position

            if position < len(new_flat) and position not in matches:
                position += 1

        name = new_flat[place].name if place < len(new_flat) else end

        if node.name not in new_names and name is not None:
            rv[node.name] = name

    return rv


def follow_combined(moved: dict[Name, Name], parsed: list[Name], new_names: set[Name], end) -> dict[Name, Name]:
    """
    Leads past names that were lost by combining statements.
    """

    places = {}
    place = end

    for name in reversed(parsed):
        if name in new_names:
            place = name
        else:
            places[name] = place

    return {k: places.get(v, v) for k, v in moved.items()}


def add_wrappers(moved: dict[Name, Name], old_flat, new_names: set[Name]) -> None:
    """
    Adds statements that the translation system made.
    """

    for node in old_flat:
        if is_wrapper(node) and node.name not in new_names:
            inner = node.name[:-1]
            inner = moved.get(inner, inner)
            wrapped = (*inner, node.name[-1]) if isinstance(inner, tuple) else None
            moved[node.name] = wrapped if wrapped in new_names else inner


def prepare(fn: str, text: str, check_labels: bool = True) -> Edit | None:
    """
    Parses an edit, or returns None if nothing changed.
    """

    elided = renpy.lexer.elide_filename(fn)
    root = renpy.game.script.file_stmts.get(elided)

    if root is None or (running := running_source(fn)) is None:
        raise NeedsReload(f"{elided} is new, or was removed")

    if text == running:
        return None

    if len(root) < 2:
        raise NeedsReload(f"{elided} was empty")

    stmts = compile_file(fn, text)

    if not stmts:
        raise NeedsReload(f"{elided} is empty")

    old_stmts = root[:-1]
    old_flat = renpy.script.collapse_stmts(old_stmts)
    new_flat = renpy.script.collapse_stmts(stmts)

    check_file_state(running, text, [*old_flat, *new_flat])

    old_nodes = [i for i in old_flat if not is_wrapper(i)]
    old_keys = content_keys(old_nodes, logical_lines(fn, running))
    new_keys = content_keys(new_flat, logical_lines(fn, text))

    matches = match_statements(old_nodes, new_flat, old_keys, new_keys)
    matched = sorted(matches.items())
    pairs = [(old_nodes[o], new_flat[n]) for n, o in matched if old_keys[o] != new_keys[n]]

    reuse_names([(old_nodes[o], new_flat[n]) for n, o in matched])

    old_names = {i.name for i in old_flat}
    renpy.game.script.assign_names(stmts, elided)

    if check_labels:
        _check_labels(new_flat, old_names)

    parsed = [i.name for i in new_flat]
    changed = {i.name for i, _new in pairs} | ({i.name for i in old_nodes} - set(parsed))
    changed_menus = {
        a.name
        for a, b in pairs
        if isinstance(a, renpy.ast.Menu) and isinstance(b, renpy.ast.Menu) and menu_choice_key(a) != menu_choice_key(b)
    }

    end = root[-1].name
    moved = find_moved(old_nodes, new_flat, matches, end)

    renpy.translation.Restructurer(stmts, replaced=old_flat)

    new_flat = renpy.script.collapse_stmts(stmts)
    new_names = {i.name for i in new_flat}

    if check_labels:
        check_duplicate_ids(new_flat, {id(i) for i in old_flat})

    # Combining statements can remove names.
    moved = follow_combined(moved, parsed, new_names, end)
    add_wrappers(moved, old_flat, new_names)

    return Edit(
        fn,
        elided,
        text,
        root,
        stmts,
        old_flat,
        new_flat,
        changed,
        new_names - old_names,
        moved,
        changed_menus,
        pairs,
        renpy.livereload.definitions.init_statements(old_stmts),
    )


################################################################################
# Changing the running script
################################################################################


def check_commit(edit: Edit) -> None:
    """
    Raises NeedsReload if committing `edit` cannot be done in place.
    """

    old_flat = edit.old_flat
    new_by_name = {n.name: n for n in edit.new_flat if n.name is not None}

    if any(isinstance(b, renpy.ast.Init) for _a, b in edit.pairs):
        raise NeedsReload("an init priority changed")

    for context in renpy.game.contexts:
        if not context.rollback:
            old_menu = next((n for n in old_flat if n.name == context.current and isinstance(n, renpy.ast.Menu)), None)
            new_menu = new_by_name.get(context.current)
            if old_menu is not None and (
                not isinstance(new_menu, renpy.ast.Menu) or menu_choice_key(old_menu) != menu_choice_key(new_menu)
            ):
                raise NeedsReload("menu choices changed without rollback")


def commit(edit: Edit, update: Update, check: bool = True) -> None:
    """
    Replaces the edited statements.
    """

    script = renpy.game.script
    translator = script.translator
    root = edit.root
    stmts = edit.stmts

    old_flat = edit.old_flat
    old_links = {i.name: link_names(i) for i in old_flat}

    new_flat = edit.new_flat
    new_by_name = {n.name: n for n in new_flat if n.name is not None}

    if check:
        check_commit(edit)

    # Analyze new nodes before mutating namemap or detaching old statements.
    for n in new_flat:
        n.analyze()

    continuing = [i for i in renpy.game.contexts if continues(i)]
    active_names = {i.current for i in renpy.game.contexts if i.current is not None}

    # Keep choice blocks of active Menus (including suspended instances across
    # repeated edits) whose choices changed alive in case rollback is deferred.
    protected = set(active_names)
    active_changed_menus: list[tuple[Any, Any]] = []
    seen_menus: set[int] = set()
    active_candidates = [n for n in old_flat if n.name in active_names]
    for name in active_names:
        active_candidates.extend(active_nodes.get(name, ()))

    for n in active_candidates:
        if id(n) in seen_menus or not isinstance(n, renpy.ast.Menu):
            continue
        seen_menus.add(id(n))
        new_menu = new_by_name.get(n.name)
        if not isinstance(new_menu, renpy.ast.Menu) or menu_choice_key(n) != menu_choice_key(new_menu):
            active_changed_menus.append((n, new_menu))
            for _label, _cond, block in n.items:
                if block is not None:
                    protected.update(c.name for c in renpy.script.collapse_stmts(block))

    translator.forget_translates(old_flat)

    for n in old_flat:
        if script.namemap.get(n.name) is n:
            del script.namemap[n.name]

    trailing_return = root[-1]
    root[:-1] = stmts
    trailing_return.linenumber = last_line(edit) + 1

    renpy.ast.chain_block(stmts, trailing_return)

    for n in new_flat:
        if n.name is not None:
            script.namemap[n] = n

        if n.name in old_links and old_links[n.name] != link_names(n):
            update.relinked.add(n.name)

    translator.take_translates(new_flat)
    translator.rechain(new_flat)

    # Clear parser error buffers after re-registering already-validated translates.
    renpy.parser.get_parse_errors()

    removed = {id(i) for i in old_flat}
    replace_initcode(removed, new_flat)

    replaced_stmts.append((old_flat, new_flat))

    # Relink tails of preserved active-menu choice blocks to the live continuation before detaching old_flat.
    for old_menu, new_menu in active_changed_menus:
        after_menu = (
            new_menu.next
            if new_menu is not None
            else script.namemap.get(resolve_moved(old_menu.name, edit.moved))
        )
        for _label, _cond, block in old_menu.items:
            if block is None:
                continue
            block_stmts = renpy.script.collapse_stmts(block)
            block_ids = {id(c) for c in block_stmts}
            for c in block_stmts:
                if c.next is not None and id(c.next) in removed and id(c.next) not in block_ids:
                    c.next = after_menu

    # Statement chains are too long to be freed recursively, except active nodes still executing.
    for n in old_flat:
        if n.name not in protected:
            n.next = None

    replace_references(old_flat, edit.moved)

    for i in continuing:
        if (node := script.namemap.get(i.current)) is not None:
            i.next_node = node.next

    update.changed |= edit.changed
    update.added |= edit.added
    update.moved.update(edit.moved)
    update.changed_menus |= edit.changed_menus

    for n in new_flat:
        n._compress()

    renpy.livereload.definitions.collect(edit, update)

    sources[edit.filename] = edit.text
    stale_files.add(edit.filename)
    renpy.scriptedit.forget_lines(edit.elided)


# Old and new statements that Script.all_stmts has yet to swap.
replaced_stmts: list[tuple[list[Any], list[Any]]] = []


def replace_all_stmts() -> None:
    """
    Updates the list of every statement in the game.
    """

    script = renpy.game.script

    if script.all_stmts is not None:
        script.all_stmts.extend(i for _old, new in replaced_stmts for i in new)

        removed = {id(i) for old, _new in replaced_stmts for i in old}
        script.all_stmts = [i for i in script.all_stmts if id(i) not in removed]

    replaced_stmts.clear()


def replace_initcode(removed: set[int], new_flat) -> None:
    """
    Replaces init-time statements, keeping the order they run in.
    """

    script = renpy.game.script
    added = [(priority, i) for i in new_flat if (priority := i.get_init()) is not None]

    if added or any(id(i[1]) in removed for i in script.initcode):
        script.initcode[:] = [i for i in script.initcode if id(i[1]) not in removed]

    ranks = {fn: i for i, fn in enumerate(script.file_stmts)}

    def is_later(entry, priority: int, node) -> bool:
        other_priority, other = entry

        if other_priority != priority:
            return other_priority > priority

        if other.filename != node.filename:
            return ranks.get(other.filename, -1) > ranks.get(node.filename, -1)

        return other.linenumber > node.linenumber

    for priority, node in added:
        place = (i for i, entry in enumerate(script.initcode) if is_later(entry, priority, node))
        script.initcode.insert(next(place, len(script.initcode)), (priority, node))


def continues(context) -> bool:
    """
    True if a context continues with the next statement.
    """

    node = renpy.game.script.namemap.get(context.current)
    return node is not None and node.next is not None and context.next_node is node.next


def last_line(edit: Edit) -> int:
    """
    The number of the last logical line of the file.
    """

    lines = logical_lines(edit.filename, edit.text)
    return lines[-1][1] if lines else 1


def resolve_moved(name: Name, moved: dict[Name, Name]) -> Name:
    namemap = renpy.game.script.namemap
    seen = set()
    while name in moved and name not in seen and name not in namemap:
        seen.add(name)
        name = moved[name]
    return name


def replace_references(old_flat, moved: dict[Name, Name]) -> None:
    """
    Points the statements being executed at their replacements.
    """

    namemap = renpy.game.script.namemap
    replaced = {id(i) for i in old_flat}
    by_name = {i.name: i for i in old_flat}

    live_currents = {c.current for c in renpy.game.contexts if c.current is not None}
    for name in list(active_nodes):
        if name not in live_currents:
            del active_nodes[name]

    def update_live(old, new, current_name: Name) -> None:
        if new is None:
            target = namemap.get(resolve_moved(current_name, moved))
            if target is not None:
                old.next = target
            return

        if type(old) is type(new):
            if isinstance(old, renpy.ast.Menu) and menu_choice_key(old) != menu_choice_key(new):
                old.next = new.next
                old.linenumber = new.linenumber
            else:
                for field in type(new)._cslot_fields:
                    setattr(old, field, getattr(new, field))
        else:
            old.next = new.next
            old.linenumber = new.linenumber

    for context in renpy.game.contexts:
        following = context.next_node

        if id(following) in replaced:
            context.next_node = namemap.get(resolve_moved(following.name, moved))

        if context.current is None:
            continue

        old = by_name.get(context.current)
        tracked = active_nodes.get(context.current)

        if old is None and not tracked:
            continue

        new = namemap.get(context.current)
        instances: list[Any] = list(tracked or ())
        if old is not None and not any(i is old for i in instances):
            instances.append(old)

        for instance in instances:
            update_live(instance, new, context.current)

        active_nodes[context.current] = instances
