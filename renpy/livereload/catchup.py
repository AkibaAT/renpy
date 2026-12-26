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


"""Returns the game to where it was, running edited statements."""

import dataclasses
from typing import Any

import renpy
from renpy.livereload.edit import Name, Update

# The most statement names kept for each rollback entry.
TRACE_LENGTH = 1000


@dataclasses.dataclass
class CatchUp:
    """Runs from an earlier statement to the current one."""

    anchor: Name | None
    "The statement to stop at."

    forward: int
    "How much of the forward log is left at the anchor."

    known: set[Name]
    "Statements that can run without the player."

    changed: set[Name]

    @property
    def arriving(self) -> bool:
        """True once every recorded answer has been given."""
        return len(renpy.game.log.forward) <= self.forward


# The catch up in progress, or None.
current: CatchUp | None = None

# An update to follow when the main context returns.
pending: Update | None = None

# The rollback entry of the warp to repeat, or None.
warp_entry: Any = None


def get_traces() -> dict[Any, list[Name]]:
    """The statements run in each rollback entry, by identifier."""
    return renpy.session.setdefault("_live_reload_traces", {})


def get_warps() -> dict[Any, tuple[Name, int]]:
    """The targets and path lengths of warps, by entry identifier."""
    return renpy.session.setdefault("_live_reload_warps", {})


def current_trace() -> set[Name]:
    """The statements run since the last interaction."""

    log = renpy.game.log
    return set(get_traces().get(log.log[-1].identifier, ())) if log.log else set()


def infer_trace(entry: Any, end: Name | None) -> list[Name]:
    """The statements that can run before the next entry."""

    script = renpy.game.script
    returns = entry.context.return_stack[-1:]
    todo = [entry.context.current]
    rv: dict[Name, None] = {}

    while todo and len(rv) < TRACE_LENGTH:
        name = todo.pop()
        node = script.namemap.get(name)

        if node is None or name in rv:
            continue

        rv[name] = None

        if isinstance(node, (renpy.ast.Say, renpy.ast.Menu)):
            continue

        if isinstance(node, renpy.ast.Return):
            todo.extend(returns)
            continue

        names = [i.name for i in renpy.warp.followers(node)]

        if isinstance(node, renpy.ast.Call) and not node.expression:
            names.append(node.label)

        todo.extend(i for i in names if i != end)

    return list(rv)


def log_traces() -> list[list[Name]]:
    """The statements run in each rollback entry."""

    entries = renpy.game.log.log
    ends = [*(i.context.current for i in entries[1:]), None]
    traces = get_traces()

    # Saves from other sessions have entries without traces.
    return [traces.get(i.identifier) or infer_trace(i, end) for i, end in zip(entries, ends)]


def traced_names() -> set[Name]:
    """The statements run in any rollback entry."""
    return {name for trace in log_traces() for name in trace}


def before_statement(context: Any, node: Any) -> None:
    """Called before each statement runs."""

    if not context.rollback or renpy.game.log.current is None:
        return

    traces = get_traces()
    identifier = renpy.game.log.current.identifier
    trace = traces.get(identifier)

    if trace is None:
        trace = traces[identifier] = []

        if len(traces) > 2 * renpy.config.rollback_length + 16:
            used = {i.identifier for i in renpy.game.log.log}

            for i in [i for i in traces if i not in used]:
                del traces[i]
                get_warps().pop(i, None)

    # A warp can fill the trace by itself.
    limit = TRACE_LENGTH + renpy.config.warp_limit if identifier in get_warps() else TRACE_LENGTH

    if len(trace) < limit:
        trace.append(node.name)

    if current is not None:
        advance(node)


def record_warp(nodes: list[Any], target: Any) -> None:
    """Gives a warp a rollback entry, to repeat it from."""

    if not renpy.livereload.available():
        return

    log = renpy.game.log
    name = renpy.game.context().current

    if log.current.context.current != name:
        log.begin(force=True)

    identifier = log.current.identifier
    get_traces()[identifier] = [name, *(i.name for i in nodes)]
    get_warps()[identifier] = (target.name, len(nodes))


def take_warp() -> tuple[Any, list[Any] | None] | None:
    """The target and path of the warp to repeat."""

    global warp_entry

    identifier, warp_entry = warp_entry, None
    namemap = renpy.game.script.namemap
    name, length = get_warps().get(identifier, (None, 0))
    target = namemap.get(name)

    if current is None or target is None:
        return None

    # The trace goes on with what ran after the warp.
    path = [namemap[i] for i in get_traces()[identifier][1 : length + 1] if i in namemap]

    return target, renpy.warp.mend_path(path, target, current.changed)


def advance(node: Any) -> None:
    """Checks if a statement ends the catch up."""

    global current

    assert current is not None

    if not current.arriving:
        return

    if node.name == current.anchor:
        # Timed pauses end at once after a rollback.
        if not isinstance(node, renpy.ast.Say):
            renpy.game.after_rollback = False

        current = None

    elif node.name in current.changed and isinstance(node, renpy.ast.With):
        renpy.game.interface.suppress_transition = False


def answer(roll_forward: Any, trans_pause: bool) -> tuple[Any] | None:
    """The result of an interaction, or None to run it."""

    global current

    if current is None or trans_pause:
        return None

    context = renpy.game.context()

    if not context.rollback:
        return None

    log = renpy.game.log

    if not current.arriving:
        value = roll_forward

        if value is None and context.info._current_interact_type == "screen":
            value = log.forward_info()

        if value is not None:
            return (renpy.exports.roll_forward_core(value),)

    if context.current != current.anchor and context.current in current.known:
        node = renpy.game.script.namemap.get(context.current)

        if isinstance(node, renpy.ast.Say):
            return (False,)

    current = None

    return None


def quiet() -> bool:
    """True if sounds shouldn't play."""

    if current is None:
        return False

    return renpy.game.context().current not in current.changed


def keeps_forward() -> bool:
    """True if unmatched statements leave the forward log alone."""
    return current is not None


def rename(update: Update) -> None:
    """Points saved positions at the statements replacing removed ones."""

    moved = update.moved

    if not moved:
        return

    def new_name(name: Any) -> Any:
        seen = set()

        while name in moved and name not in seen and name not in renpy.game.script.namemap:
            seen.add(name)
            name = moved[name]

        return name

    log = renpy.game.log

    for context in [*renpy.game.contexts, *(i.context for i in log.log)]:
        if context.current is not None:
            context.current = new_name(context.current)

        context.come_from_name = new_name(context.come_from_name)
        context.return_stack[:] = [new_name(i) for i in context.return_stack]
        context.call_location_stack[:] = [new_name(i) for i in context.call_location_stack]

    for i in log.forward:
        i.name = new_name(i.name)

    warps = get_warps()
    warps.update({k: (new_name(target), length) for k, (target, length) in warps.items()})

    log.identifier_cache = None


def find_entry(update: Update) -> Any:
    """Returns the earliest rollback entry that ran edited statements."""

    log = renpy.game.log
    traces = get_traces()
    has_label = renpy.game.script.has_label

    base = next((i for i in reversed(renpy.game.contexts) if i.rollback), None)

    if base is None or not log.log:
        return None

    running = base.current
    linked = update.changed | update.relinked
    first = None

    for index, (entry, trace) in enumerate(zip(log.log, log_traces())):
        if index == len(log.log) - 1 and trace and trace[-1] == running:
            dirty = running in update.changed or not linked.isdisjoint(trace[:-1])
        else:
            dirty = not linked.isdisjoint(trace)

        if dirty and has_label(entry.context.current):
            first = index
            break

    if first is None:
        return None

    # Entries left by earlier rollbacks hold nothing.
    while first and log.log[first - 1].identifier not in traces and not log.log[first - 1].checkpoint:
        if not has_label(log.log[first - 1].context.current):
            break

        first -= 1

    return log.log[first]


def start(entry: Any, update: Update) -> None:
    """Rolls back to entry, then runs to the current statement."""

    global current, warp_entry

    log = renpy.game.log
    base = next(i for i in reversed(renpy.game.contexts) if i.rollback)

    known = set(update.added)

    for i in log_traces()[log.log.index(entry) :]:
        known.update(i)

    # The forward log can shrink before control arrives.
    current = CatchUp(base.current, len(log.forward), known, update.changed | update.added)

    warp_entry = entry.identifier

    renpy.config.skipping = None

    raise renpy.rollback.RollbackException(0, greedy=False, entry=entry)
