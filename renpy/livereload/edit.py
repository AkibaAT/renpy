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


"""Replaces statements in the running script."""

import bisect
import dataclasses
import difflib
import io
import re
from collections.abc import Callable, Iterable
from typing import Any

import renpy

type Name = str | tuple[Any, ...]


class NeedsReload(Exception):
    """The edit can only be applied by a full reload."""


class Widen(Exception):
    """The edit needs the whole file to be parsed."""


class Extend(Exception):
    """The region has to include the next statement."""


class EditError(Exception):
    """The edited script has errors."""

    def __init__(self, messages: list[str]):
        super().__init__("\n\n".join(messages))
        self.messages = messages


# Script text matching the running script, by path.
sources: dict[str, str] = {}

# Files whose .rpyc is older than the running script.
stale_files: set[str] = set()


def is_script(fn: str) -> bool:
    return fn.endswith((".rpy", "_ren.py"))


def read_source(fn: str) -> str:
    """Reads a script with the newlines the lexer sees."""
    with open(fn, "r", encoding="utf-8") as f:
        return f.read()


def decode(data: bytes) -> str:
    """Decodes a script the way read_source does."""
    with io.TextIOWrapper(io.BytesIO(data), encoding="utf-8") as f:
        return f.read()


def forget_source(fn: str) -> None:
    """Called when the running script is changed by something else."""

    fn = renpy.lexer.unelide_filename(fn).replace("\\", "/")
    sources.pop(fn, None)
    renpy.game.script.sources.pop(fn, None)


def running_source(fn: str) -> str | None:
    """The text of a running script, if it's known."""

    if (data := renpy.game.script.sources.pop(fn, None)) is not None:
        sources[fn] = decode(data)

    return sources.get(fn)


################################################################################
# Finding statements in the text
################################################################################


def indentation(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def is_blank(line: str) -> bool:
    line = line.strip()
    return not line or line.startswith("#")


def changed_lines(old: list[str], new: list[str]) -> tuple[int, int, int]:
    """The (start, old end, new end) of differing lines."""
    limit = min(len(old), len(new))
    start = 0
    step = limit

    # Slices compare quickly, so halve the step until lines differ.
    while step and start < limit:
        if old[start : start + step] == new[start : start + step]:
            start += step
        else:
            step //= 2

    limit -= start
    same = 0
    step = limit

    while step and same < limit:
        old_end = len(old) - same
        new_end = len(new) - same
        size = min(step, limit - same)

        if old[old_end - size : old_end] == new[new_end - size : new_end]:
            same += size
        else:
            step //= 2

    return start, len(old) - same, len(new) - same


def collapse_untranslated(statements: list[Any]) -> list[Any]:
    """Flattens statements, leaving out the blocks of translations."""
    return renpy.script.collapse_stmts([
        i for i in statements if not isinstance(i, renpy.ast.Translate) or i.language is None
    ])


@dataclasses.dataclass
class Region:
    """A run of statements, and the text replacing them."""

    path: list[tuple[list[Any], int]]
    "The blocks enclosing `block`, with the index followed into each."

    block: list[Any]
    start: int
    end: int

    first_line: int
    "The number of the region's first line."

    old_lines: list[str]
    new_lines: list[str]

    indent: int
    whole: bool

    @property
    def container(self) -> Any:
        if not self.path:
            return None

        block, index = self.path[-1]
        return block[index]

    def following(self) -> Any:
        """The statement control reaches after the region."""
        if self.end < len(self.block):
            return self.block[self.end]

        for block, index in reversed(self.path):
            if index + 1 < len(block):
                return block[index + 1]

        return None

    def trailing(self) -> list[Any]:
        """The statements found below the region in the file."""
        rv = self.block[self.end :]

        for block, index in reversed(self.path):
            rv.extend(block[index + 1 :])

        return rv

    def preceding_flat(self) -> Iterable[Any]:
        """The statements found above the region, nearest first."""
        yield from reversed(collapse_untranslated(self.block[: self.start]))

        for block, index in reversed(self.path):
            yield block[index]
            yield from reversed(collapse_untranslated(block[:index]))


def whole_region(root: list[Any], old: list[str], new: list[str]) -> Region:
    # The last statement is the implicit return.
    return Region([], root, 0, len(root) - 1, 1, old, new, 0, True)


def start_line(node: Any, lines: list[str]) -> int:
    """The line a statement starts on."""

    line = node.linenumber

    # Only the dialogue is kept from a translate statement.
    if isinstance(node, renpy.ast.TranslateSay) and node.language is not None:
        while line > 1 and not lines[line - 1].lstrip().startswith("translate "):
            line -= 1

    return line


def start_lines(block: list[Any], lines: list[str]) -> list[int]:
    """The line each statement in a block starts on."""

    rv = [start_line(i, lines) for i in block]

    # The caption of a menu comes before the menu.
    for i in range(len(rv) - 1, 0, -1):
        rv[i - 1] = min(rv[i - 1], rv[i])

    return rv


def group_start(numbers: list[int], index: int) -> int:
    """The first of the statements that share a line."""
    return bisect.bisect_left(numbers, numbers[index])


def group_end(numbers: list[int], index: int) -> int:
    return bisect.bisect_right(numbers, numbers[index])


def joins_dialogue(block: list[Any], index: int) -> bool:
    """True if dialogue at index joins the preceding translation."""
    if index < 2 or not isinstance(block[index - 1], renpy.ast.EndTranslate):
        return False

    translate = block[index - 2]

    return (
        isinstance(translate, renpy.ast.Translate)
        and translate.language is None
        and not (translate.block and isinstance(translate.block[-1], renpy.ast.Say))
    )


def find_region(root: list[Any], old: list[str], new: list[str], extend: int = 0) -> Region:
    """Finds the smallest run of statements that covers the edit."""

    start, old_end, new_end = changed_lines(old, new)
    delta = new_end - old_end

    path: list[tuple[list[Any], int]] = []
    block = root
    limit = len(root) - 1
    top = 1
    bottom = len(old) + 1

    while True:
        numbers = start_lines(block[:limit], old)

        if not numbers:
            raise Widen("the block is empty")

        indent = indentation(old[numbers[0] - 1])

        first = bisect.bisect_right(numbers, start + 1) - 1
        inserted = start == old_end

        if inserted and first >= 0 and numbers[first] == start + 1:
            first = last = group_start(numbers, first)
        elif old_end < numbers[0] and all(is_blank(i) for i in old[top - 1 : numbers[0] - 1]):
            first = last = 0
        else:
            first = group_start(numbers, max(first, 0))
            last = bisect.bisect_right(numbers, max(old_end, start + 1))
            last = max(last, group_end(numbers, first))

            if inserted and last == group_end(numbers, first) and not joins_dialogue(block, last):
                head = next((i for i in new[start:new_end] if not is_blank(i)), None)
                end = (numbers[last] if last < limit else bottom) - 1

                # A new statement can follow the end of a block.
                if head is not None and indentation(head) == indent and all(is_blank(i) for i in old[start:end]):
                    text = new[start : end + delta]
                    return Region(path, block, last, last, start + 1, old[start:end], text, indent, False)

        def text_top() -> int:
            return numbers[first] if 0 < first < limit else (bottom if first else top)

        def new_text(end: int) -> list[str]:
            end_line = numbers[end] if end < limit else bottom
            return new[text_top() - 1 : end_line - 1 + delta]

        # Text indented more deeply continues the statement above it.
        while first:
            head = next((i for i in new_text(last) if not is_blank(i)), None)

            if head is not None and indentation(head) != indent:
                first = group_start(numbers, first - 1)
            else:
                break

        if joins_dialogue(block, first):
            first = group_start(numbers, first - 1)

        # Statements in a lone label can be edited separately.
        if last - first == 1 and isinstance(block[first], renpy.ast.Label) and block[first].block:
            label = block[first]
            inner = label.block
            inner_end = numbers[last] if last < limit else bottom

            if start + 1 > label.linenumber and start_lines(inner, old)[0] > label.linenumber:
                path.append((block, first))
                block = inner
                limit = len(inner)
                top = label.linenumber + 1
                bottom = inner_end
                continue

        for _i in range(extend):
            if last >= limit:
                break

            last = group_end(numbers, last)

        old_bottom = numbers[last] if last < limit else bottom

        return Region(
            path,
            block,
            first,
            last,
            text_top(),
            old[text_top() - 1 : old_bottom - 1],
            new_text(last),
            indent,
            False,
        )


################################################################################
# Comparing statements
################################################################################


def link_names(node: Any) -> tuple[Any, ...]:
    """The names of the statements that can follow a statement."""

    rv = [node.next]

    if isinstance(node, renpy.ast.Menu):
        rv.extend(i[2][0] for i in node.items if i[2])
    elif isinstance(node, renpy.ast.If):
        rv.extend(i[1][0] for i in node.entries if i[1])
    elif isinstance(node, renpy.ast.While):
        rv.extend(node.block[:1])

    return tuple(None if i is None else i.name for i in rv)


def argument_key(info: Any) -> Any:
    return None if info is None else info.get_code()


def own_text(lines: list[tuple[str, int, str]], numbers: list[int], start: int, end: int) -> tuple[str, ...]:
    """A statement's logical lines, up to a line number."""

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


def content_keys(nodes: list[Any], lines: list[tuple[str, int, str]]) -> list[Any]:
    """A value for each statement that changes with its content."""

    numbers = [i[1] for i in lines]
    starts = sorted({i.linenumber for i in nodes})
    rv: list[Any] = []

    for n in nodes:
        key: Any

        match n:
            case renpy.ast.Say():
                key = (
                    n.who,
                    n.what,
                    n.with_,
                    n.interact,
                    n.attributes,
                    n.temporary_attributes,
                    argument_key(n.arguments),
                    n.identifier if n.explicit_identifier else None,
                )
            case renpy.ast.Menu():
                key = (
                    tuple((i[0], i[1], i[2] is None) for i in n.items),
                    n.set,
                    n.with_,
                    argument_key(n.arguments),
                    tuple(argument_key(i) for i in n.item_arguments or ()),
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
                key = own_text(lines, numbers, n.linenumber, starts[end] if end < len(starts) else 1 << 60)

        kind = renpy.ast.Say if isinstance(n, renpy.ast.Say) else type(n)
        rv.append((kind, key))

    return rv


def is_wrapper(node: Any) -> bool:
    """True if the translation system made the statement."""
    return isinstance(node, (renpy.ast.Translate, renpy.ast.EndTranslate)) and (
        isinstance(node.name, tuple) and node.name[-1] in ("translate", "end_translate")
    )


def match_statements(old: list[Any], new: list[Any], old_keys: list[Any], new_keys: list[Any]) -> dict[int, int]:
    """Maps each new statement's index to its old counterpart."""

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
            autojunk=len(old_range) > 1000,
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
        (lambda i: old[i].diff_info(), lambda i: new[i].diff_info()),
        (lambda i: old_keys[i][0], lambda i: new_keys[i][0]),
    ]

    match(range(len(old)), range(len(new)), 0)

    return rv


################################################################################
# Moving statements to other lines
################################################################################

ATOMS = (str, int, float, bool, bytes, type(None), type)


def fields_of(value: Any) -> list[str]:
    rv = list(getattr(value, "__dict__", ()))

    for cls in type(value).__mro__:
        rv.extend(cls.__dict__.get("__slots__", ()))

    return rv


def shift_value(value: Any, delta: int, seen: set[int]) -> Any:
    """Moves the locations found in a value, returning its replacement."""

    kind = type(value)

    if kind is renpy.astsupport.PyExpr:
        if id(value) not in seen:
            seen.add(id(value))
            value.linenumber += delta

        return value

    if kind in ATOMS:
        return value

    if kind is tuple:
        if len(value) == 2 and type(value[0]) is str and type(value[1]) is int and is_script(value[0]):
            return (value[0], value[1] + delta)

        moved = tuple([shift_value(i, delta, seen) for i in value])

        if isinstance(value, tuple) and all(a is b for a, b in zip(value, moved)):
            return value

        return moved

    if id(value) in seen:
        return value

    seen.add(id(value))

    if isinstance(value, renpy.lexer.GroupedLine):
        return value._replace(number=value.number + delta, block=shift_value(value.block, delta, seen))

    if kind is list:
        value[:] = [shift_value(i, delta, seen) for i in value]
    elif isinstance(value, dict):
        for k, v in value.items():
            value[k] = shift_value(v, delta, seen)
    elif isinstance(value, renpy.ast.PyCode):
        shift_value(value.source, delta, seen)
        value.linenumber += delta
        value.bytecode = value.MOVED
    elif isinstance(value, shifted_classes()):
        if isinstance(value, renpy.sl2.slast.SLScreen):
            for loaded in renpy.livereload.screens.loaded_fields(value):
                shift_value(loaded, delta, seen)

        for k in fields_of(value):
            # This is the screen that a use statement shows.
            if k == "ast":
                continue

            v = getattr(value, k, None)
            moved = shift_value(v, delta, seen)

            if moved is not v:
                setattr(value, k, moved)

    return value


SHIFTED_CLASSES: tuple[type, ...] = ()


def shifted_classes() -> tuple[type, ...]:
    """The classes of objects that contain locations."""

    global SHIFTED_CLASSES

    if not SHIFTED_CLASSES:
        SHIFTED_CLASSES = (
            renpy.sl2.slast.SLNode,
            renpy.atl.RawStatement,
            renpy.parameter.Parameter,
            renpy.parameter.Signature,
            renpy.parameter.ArgumentInfo,
            renpy.lexer.SubParse,
        )

    return SHIFTED_CLASSES


# Slots that hold no locations of their own.
UNSHIFTED = {"_name", "name_version", "name_serial", "next", "after", "filename", "statement_start", "parent"}


def shift_nodes(nodes: list[Any], delta: int) -> None:
    """Moves statements, and everything inside them, by delta lines."""

    seen: set[int] = set()

    for n in renpy.script.collapse_stmts(nodes):
        n.linenumber += delta

        for name, slot in slots_of(type(n)):
            value = slot.__get__(n, type(n))

            if type(value) in ATOMS or isinstance(value, renpy.ast.Node):
                continue

            moved = shift_value(value, delta, seen)

            if moved is not value:
                setattr(n, name, moved)


slot_cache: dict[type, list[tuple[str, Any]]] = {}


def slots_of(cls: type) -> list[tuple[str, Any]]:
    rv = slot_cache.get(cls)

    if rv is None:
        rv = slot_cache[cls] = [(i, getattr(cls, i)) for i in cls._cslot_fields if i not in UNSHIFTED]  # type: ignore

    return rv


################################################################################
# Loading an edit
################################################################################


@dataclasses.dataclass
class Edit:
    """A parsed edit, ready to replace part of a file."""

    filename: str
    elided: str
    text: str
    region: Region
    stmts: list[Any]

    old_flat: list[Any]
    new_flat: list[Any]

    changed: set[Name]
    "Statements with different content, and removed statements."

    added: set[Name]

    moved: dict[Name, Name]
    "Maps each removed statement to the one in its place."

    pairs: list[tuple[Any, Any]]
    "Matching old and new statements with different content."

    label: str | None
    "The label the region is under."

    old_init: list[Any]
    "The init-time statements being replaced."


@dataclasses.dataclass
class Update:
    """What changed in the running script."""

    changed: set[Name] = dataclasses.field(default_factory=set)
    relinked: set[Name] = dataclasses.field(default_factory=set)
    added: set[Name] = dataclasses.field(default_factory=set)
    moved: dict[Name, Name] = dataclasses.field(default_factory=dict)

    init: list[tuple[Any, Any]] = dataclasses.field(default_factory=list)
    "Pairs of old and new init-time statements, or None."

    kept: list[tuple[Any, Any]] = dataclasses.field(default_factory=list)
    "Pairs of init-time statements with the same content."


def label_state(statements: Iterable[Any]) -> tuple[str | None, str | None]:
    """The labels that translation identifiers after statements use."""

    alternate = None

    for n in statements:
        if isinstance(n, renpy.ast.Label) and not n.hide and isinstance(n.name, str):
            if n.name.startswith("_"):
                alternate = alternate or n.name
            else:
                return n.name, alternate

    return None, alternate


def global_label(region: Region) -> str | None:
    """The global label that local labels in the region use."""

    siblings = reversed(region.block[: region.start])

    for n in [*siblings, region.container]:
        if isinstance(n, renpy.ast.Label) and isinstance(n.name, str) and not n.hide:
            return n.name.split(".")[0]

    return None


INIT_OFFSET = re.compile(r"^( *)init +offset *= *(-?\d+)", re.MULTILINE)

# Statements that change how the rest of a file parses.
FILE_STATE = re.compile(r"^ *rpy +", re.MULTILINE)


def has_file_state(text: str) -> bool:
    return "rpy " in text and FILE_STATE.search(text) is not None


def init_offset(region: Region, old: list[str], new: list[str]) -> int:
    """The init offset at the start of the region."""

    if not any("offset" in i for i in (*old, *region.new_lines)):
        return 0

    before = "\n".join(old[: region.first_line - 1])
    inside = "\n".join([*region.old_lines, *region.new_lines])

    if INIT_OFFSET.search(inside):
        raise Widen("the init offset changed")

    rv = 0

    for m in INIT_OFFSET.finditer(before):
        if m.group(1):
            raise Widen("an init offset is set in a block")

        rv = int(m.group(2))

    return rv


def parse_region(fn: str, region: Region, offset: int) -> list[Any]:
    """Parses the text of a region."""

    text = "\n".join(region.new_lines) + "\n"

    if region.whole:
        # Skips the implicit return.
        stmts = renpy.parser.parse(fn, text)
        return stmts[:-1] if stmts else []

    lines = renpy.lexer.list_logical_lines(fn, text, region.first_line)

    if not lines:
        return []

    if region.indent:
        lines.insert(0, (lines[0][0], region.first_line, "label region:"))

    block = renpy.lexer.group_logical_lines(lines)

    if region.indent:
        if len(block) != 1:
            raise Widen("the indentation changed")

        block = block[0].block

    if any(i.indent != region.indent for i in block):
        raise Widen("the indentation changed")

    lexer = renpy.lexer.Lexer(block, init_offset=offset, global_label=global_label(region))

    return renpy.parser.parse_block(lexer)


# Expressions known to compile, as hashes and modes, by script.
checked: dict[str, set[tuple[int, str]]] = {}


def unchecked_expressions() -> list[Any]:
    """Returns the parsed expressions that aren't known to compile."""

    parsed = renpy.parser.parsed_expressions

    # Finding what the game compiled takes longer than compiling these.
    if len(parsed) < 200:
        return parsed

    filename = parsed[0][0].filename

    if filename not in checked:
        cache = renpy.python.compile_cache.new_bytecode_cache
        checked[filename] = {(k[0], k[3]) for k in cache if k[2] == filename}

    known = checked[filename]
    return [i for i in parsed if (i[0].hashcode, "eval" if i[1] == "unknown" else i[1]) not in known]


def take_errors() -> list[str]:
    """Returns and clears the errors found while parsing."""
    renpy.game.script.all_pycode = []
    renpy.parser.parsed_expressions = []
    return renpy.parser.get_parse_errors()


def logical_lines(fn: str, lines: list[str], first: int) -> list[tuple[str, int, str]]:
    return renpy.lexer.list_logical_lines(fn, "\n".join(lines) + "\n", first)


def prepare_region(fn: str, text: str, region: Region, old: list[str], new: list[str]) -> Edit:
    """Parses and compiles a region without changing the running script."""

    script = renpy.game.script
    offset = 0 if region.whole else init_offset(region, old, new)

    take_errors()

    try:
        stmts = parse_region(fn, region, offset)
        script.update_bytecode(unchecked_expressions())
    except renpy.lexer.ParseError as e:
        renpy.parser.parse_errors.append(e.message)
        stmts = []

    messages = take_errors()

    if messages:
        raise EditError(messages)

    if not region.whole:
        if stmts and stmts[-1].translatable and not isinstance(stmts[-1], renpy.ast.Say):
            raise Extend()

        if region.path and not stmts and region.end - region.start == len(region.block):
            raise Widen("the block is empty")

    old_stmts = region.block[region.start : region.end]
    old_flat = renpy.script.collapse_stmts(old_stmts)
    new_flat = renpy.script.collapse_stmts(stmts)

    if any(isinstance(i, (renpy.ast.RPY, renpy.ast.Testcase)) for i in [*old_flat, *new_flat]):
        old_text = [i.strip() for i in region.old_lines if FILE_STATE.match(i)]
        new_text = [i.strip() for i in region.new_lines if FILE_STATE.match(i)]

        if old_text != new_text or any(isinstance(i, renpy.ast.Testcase) for i in [*old_flat, *new_flat]):
            raise NeedsReload("the file has testcases, or its rpy statements changed")

    old_nodes = [i for i in old_flat if not is_wrapper(i)]
    old_keys = content_keys(old_nodes, logical_lines(fn, region.old_lines, region.first_line))
    new_keys = content_keys(new_flat, logical_lines(fn, region.new_lines, region.first_line))

    matches = match_statements(old_nodes, new_flat, old_keys, new_keys)

    used: set[Name] = set()
    changed: set[Name] = set()
    pairs = []

    for index, node in enumerate(new_flat):
        old_node = old_nodes[matches[index]] if index in matches else None

        if old_node is None:
            continue

        if node.name is None and isinstance(old_node.name, tuple) and old_node.name not in used:
            node.name = old_node.name
            used.add(node.name)

        if old_keys[matches[index]] != new_keys[index]:
            changed.add(old_node.name)
            pairs.append((old_node, node))

    elided = renpy.lexer.elide_filename(fn)
    old_names = {i.name for i in old_flat}

    if new_flat:
        script.assign_names(stmts, elided)

    new_names = {i.name for i in new_flat}

    labels: dict[str, Any] = {}

    for node in new_flat:
        if not isinstance(node.name, str):
            continue

        other = labels.get(node.name)

        if other is None and node.name not in old_names:
            other = script.namemap.get(node.name)

        if other is not None:
            error = renpy.lexer.ParseError(
                f"The label {node.name} is also defined at {other.filename}:{other.linenumber}.",
                node.filename,
                node.linenumber,
            )
            raise EditError([error.message])

        labels[node.name] = node

    # Removed statements lead to whatever is in their place.
    follow = region.following()
    follow_name = follow.name if follow is not None else None
    reverse = {v: k for k, v in matches.items()}
    moved: dict[Name, Name] = {}
    position = 0

    for index, node in enumerate(old_nodes):
        if index in reverse:
            position = reverse[index] + 1

            if node.name in new_names:
                continue

            place = reverse[index]
        else:
            place = position
            position += 1 if position < len(new_flat) and position not in matches else 0

        name = new_flat[place].name if place < len(new_flat) else follow_name

        if node.name not in new_names and name is not None:
            moved[node.name] = name

    changed |= {i.name for i in old_nodes} - new_names

    label, alternate = label_state(region.preceding_flat())

    renpy.translation.Restructurer(stmts, label=label, alternate=alternate, replaced=old_flat)

    if not region.whole:
        old_labels = label_state(reversed(collapse_untranslated(old_stmts)))
        new_labels = label_state(reversed(collapse_untranslated(stmts)))

        if old_labels != new_labels and uses_label(region.trailing()):
            raise Widen("the labels changed")

        if renumbers(old_flat, renpy.script.collapse_stmts(stmts), region.first_line):
            raise Widen("a line appears more than once")

    parsed_names = [i.name for i in new_flat]
    new_flat = renpy.script.collapse_stmts(stmts)
    new_names = {i.name for i in new_flat}

    # Combining statements can remove names.
    places = {}
    place_name = follow_name

    for name in reversed(parsed_names):
        if name in new_names:
            place_name = name
        else:
            places[name] = place_name

    moved = {k: places.get(v, v) for k, v in moved.items()}

    for node in old_flat:
        if is_wrapper(node) and node.name not in new_names:
            inner = node.name[:-1]
            inner = moved.get(inner, inner)
            wrapped = (*inner, node.name[-1]) if isinstance(inner, tuple) else None
            moved[node.name] = wrapped if wrapped in new_names else inner

    return Edit(
        fn,
        elided,
        text,
        region,
        stmts,
        old_flat,
        new_flat,
        changed,
        new_names - old_names,
        moved,
        pairs,
        label,
        renpy.livereload.definitions.init_statements(old_stmts),
    )


def prepare(fn: str, text: str) -> Edit | None:
    """Parses an edit, or returns None if nothing changed."""

    elided = renpy.lexer.elide_filename(fn)
    root = renpy.game.script.file_stmts.get(elided)

    if root is None or (running := running_source(fn)) is None:
        raise NeedsReload(f"{elided} is new, or was removed")

    if text == running:
        return None

    if len(root) < 2:
        raise NeedsReload(f"{elided} was empty")

    old = running.split("\n")
    new = text.split("\n")

    # The lexer only skips a byte order mark up front.
    marked = running.startswith("\ufeff") != text.startswith("\ufeff")

    if not (marked or elided.endswith("_ren.py") or has_file_state(running) or has_file_state(text)):
        for extend in range(5):
            try:
                region = find_region(root, old, new, extend)
                return prepare_region(fn, text, region, old, new)
            except Extend:
                continue
            except (Widen, EditError) as e:
                renpy.display.log.write("Live reload is parsing all of %s: %s", elided, e)
                break

    edit = prepare_region(fn, text, whole_region(root, old, new), old, new)

    if not edit.stmts:
        raise NeedsReload(f"{elided} is empty")

    return edit


TRANSLATES = (renpy.ast.Translate, renpy.ast.TranslateSay)


def uses_label(statements: list[Any]) -> bool:
    """True if statements depend on the label before them."""

    for i in statements:
        for n in collapse_untranslated([i]):
            if isinstance(n, renpy.ast.Label) and isinstance(n.name, str) and not n.hide:
                if "." in n.name:
                    return True

                if not n.name.startswith("_"):
                    return False

            elif isinstance(n, TRANSLATES) and n.language is None:
                return True

            elif isinstance(n, (renpy.ast.Jump, renpy.ast.Call)) and n.expression:
                return True

    return False


SUFFIXED = re.compile(r"(.*[0-9a-f]{8})_\d+")


def by_text(statements: list[Any]) -> dict[str, list[str]]:
    """Groups the identifiers that differ only in their number."""

    rv: dict[str, list[str]] = {}

    for n in statements:
        if isinstance(n, TRANSLATES) and n.language is None:
            m = SUFFIXED.fullmatch(n.identifier)
            rv.setdefault(m.group(1) if m else n.identifier, []).append(n.identifier)

    return rv


def renumbers(old: list[Any], new: list[Any], line: int) -> bool:
    """True if an edit renumbers the identifiers below it."""

    translates = renpy.game.script.translator.default_translates
    replaced = {id(i) for i in old}
    old_groups = by_text(old)
    new_groups = by_text(new)

    alternates = by_text([i for i in (*old, *new) if isinstance(i, TRANSLATES) and i.alternate])

    for base in old_groups.keys() | new_groups.keys():
        # Alternate identifiers are only known to the whole file.
        if base not in alternates and old_groups.get(base) == new_groups.get(base):
            continue

        identifier = base
        number = 0
        start = 0 if base in alternates else line

        while (n := translates.get(identifier)) is not None:
            if id(n) not in replaced and n.linenumber >= start:
                return True

            number += 1
            identifier = f"{base}_{number}"

    return False


################################################################################
# Changing the running script
################################################################################


def commit(edit: Edit, update: Update) -> None:
    """Replaces the edited statements."""

    script = renpy.game.script
    translator = script.translator
    region = edit.region
    stmts = edit.stmts

    old_stmts = region.block[region.start : region.end]
    old_flat = edit.old_flat
    old_links = {i.name: link_names(i) for i in old_flat}
    old_first = old_stmts[0] if old_stmts else region.following()
    trailing = region.trailing()

    new_flat = renpy.script.collapse_stmts(stmts)
    continuing = [i for i in renpy.game.contexts if continues(i)]

    translator.forget_translates(old_flat)

    for n in old_flat:
        if script.namemap.get(n.name) is n:
            del script.namemap[n.name]

    region.block[region.start : region.end] = stmts
    region.end = region.start + len(stmts)

    delta = len(region.new_lines) - len(region.old_lines)

    if delta:
        shift_nodes(trailing, delta)

    if len(trailing) == 1:
        trailing[0].linenumber = last_line(edit) + 1

    # Link the statements before, inside, and after the region.
    following = region.following()
    first = stmts[0] if stmts else following
    linked: list[Any] = []
    translated: list[Any] = []

    if region.start:
        previous = region.block[region.start - 1]
        above = renpy.script.collapse_stmts([previous])
        linked = [i for i in above if i.next is old_first]
        translated = [i for i in above if isinstance(i, TRANSLATES) and i.language is not None]
    elif region.container is not None:
        linked = [region.container]

    linked_names = [link_names(i) for i in linked]

    if region.start:
        previous.chain(first)
    elif region.container is not None:
        region.container.next = first

    for n, names in zip(linked, linked_names):
        if link_names(n) != names:
            update.relinked.add(n.name)

    renpy.ast.chain_block(stmts, following)

    for n in new_flat:
        script.namemap[n] = n

        if n.name in old_links and old_links[n.name] != link_names(n):
            update.relinked.add(n.name)

    translator.take_translates(new_flat, edit.label)
    translator.rechain([*linked, *translated, *new_flat])

    # Discards deferred errors, which were checked when parsing.
    renpy.parser.get_parse_errors()

    removed = {id(i) for i in old_flat}
    replace_initcode(removed, new_flat)

    replaced_stmts.append((old_flat, new_flat))

    # Statement chains are too long to be freed recursively.
    for n in old_flat:
        n.next = None

    replace_references(old_flat, edit.moved)

    for i in continuing:
        if (node := script.namemap.get(i.current)) is not None:
            i.next_node = node.next

    update.changed |= edit.changed
    update.added |= edit.added
    update.moved.update(edit.moved)

    renpy.livereload.scripts.replace(edit.filename, old_flat, new_flat)

    for n in new_flat:
        n.analyze()
        n._compress()

    renpy.livereload.definitions.collect(edit, new_flat, update)

    sources[edit.filename] = edit.text
    stale_files.add(edit.filename)
    renpy.scriptedit.forget_lines(edit.elided)


# Old and new statements that Script.all_stmts has yet to swap.
replaced_stmts: list[tuple[list[Any], list[Any]]] = []


def replace_all_stmts() -> None:
    """Updates the list of every statement in the game."""

    script = renpy.game.script

    if script.all_stmts is not None:
        script.all_stmts.extend(i for _old, new in replaced_stmts for i in new)

        removed = {id(i) for old, _new in replaced_stmts for i in old}
        script.all_stmts = [i for i in script.all_stmts if id(i) not in removed]

    replaced_stmts.clear()


def replace_initcode(removed: set[int], new_flat: list[Any]) -> None:
    """Replaces init-time statements, keeping the order they run in."""

    script = renpy.game.script
    added = [(priority, i) for i in new_flat if (priority := i.get_init()) is not None]

    if added or any(id(i[1]) in removed for i in script.initcode):
        script.initcode[:] = [i for i in script.initcode if id(i[1]) not in removed]

    ranks = {fn: i for i, fn in enumerate(script.file_stmts)}

    def is_later(entry: tuple[int, Any], priority: int, node: Any) -> bool:
        other_priority, other = entry

        if other_priority != priority:
            return other_priority > priority

        if other.filename != node.filename:
            return ranks.get(other.filename, -1) > ranks.get(node.filename, -1)

        return other.linenumber > node.linenumber

    for priority, node in added:
        place = (i for i, entry in enumerate(script.initcode) if is_later(entry, priority, node))
        script.initcode.insert(next(place, len(script.initcode)), (priority, node))


def continues(context: Any) -> bool:
    """True if a context continues with the next statement."""

    node = renpy.game.script.namemap.get(context.current)
    return node is not None and node.next is not None and context.next_node is node.next


def last_line(edit: Edit) -> int:
    """The number of the last logical line of the file."""

    region = edit.region
    lines = logical_lines(edit.filename, region.new_lines, region.first_line)

    if not lines:
        first = next((i.linenumber for i in region.preceding_flat()), 1)
        above = edit.text.split("\n")[first - 1 : region.first_line - 1]
        lines = logical_lines(edit.filename, above, first)

    return lines[-1][1] if lines else 1


def replace_references(old_flat: list[Any], moved: dict[Name, Name]) -> None:
    """Points the statements being executed at their replacements."""

    namemap = renpy.game.script.namemap
    replaced = {id(i): i for i in old_flat}
    by_name = {i.name: i for i in old_flat}

    for context in renpy.game.contexts:
        following = context.next_node

        if id(following) in replaced:
            context.next_node = namemap.get(moved.get(following.name, following.name))

        old = by_name.get(context.current)
        new = namemap.get(context.current)

        if old is None or new is None:
            continue

        fields = type(old)._cslot_fields

        for name in type(new)._cslot_fields:
            if name in fields:
                setattr(old, name, getattr(new, name))

        old.linenumber = new.linenumber
