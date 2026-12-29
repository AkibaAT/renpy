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

import dataclasses
import sys
from collections.abc import Callable
from typing import Any

import renpy
from renpy.livereload.edit import Name, Update, resolve_moved

# The most statement names kept for each rollback entry.
TRACE_LENGTH = 1000

TRACES = "_live_reload_traces"
WARPS = "_live_reload_warps"


@dataclasses.dataclass
class Warp:
    """
    What a rollback entry does to repeat a warp.
    """

    target: Name

    path: list[Name]
    "The statements run to get to the target."

    start: int
    "How much of the path ran before the entry."

    variables: dict[str, Any] | None = None
    "Preview variables applied during the warp, if any."

    keep_scene: bool = False
    allow_fallback: bool = False


@dataclasses.dataclass
class CatchUp:
    """
    Runs from an earlier statement to the current one.
    """

    anchor: Name | None
    "The statement to stop at."

    forward: int
    "How much of the forward log is left at the anchor."

    known: set[Name]
    "Statements that can run without the player."

    changed: set[Name]

    @property
    def arriving(self) -> bool:
        """
        True once every recorded answer has been given.
        """
        return len(renpy.game.log.forward) <= self.forward


# The catch up in progress, or None.
current: CatchUp | None = None

# An update to follow when the main context returns.
pending: Update | None = None

# The rollback entry of the warp to repeat, or None.
warp_entry: Any = None


def clear() -> None:
    """
    Clears an in-progress catch-up, e.g. when a rollback target cannot be reached.
    """

    global current, warp_entry

    current = None
    warp_entry = None


def get_traces():
    return renpy.session.setdefault(TRACES, {})


def get_warps():
    return renpy.session.setdefault(WARPS, {})


def current_trace() -> set[Name]:
    """
    The statements run since the last interaction.
    """

    log = renpy.game.log
    return set(get_traces().get(log.log[-1].identifier, ())) if log.log else set()


def infer_trace(entry, end: Name | None) -> list[Name]:
    """
    The statements that can run before the next entry.
    """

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

        if name != entry.context.current and isinstance(node, (renpy.ast.Say, renpy.ast.Menu)):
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
    """
    The statements run in each rollback entry.
    """

    entries = renpy.game.log.log
    ends = [*(i.context.current for i in entries[1:]), None]
    traces = get_traces()

    # Saves from other sessions have entries without traces.
    return [traces.get(i.identifier) or infer_trace(i, end) for i, end in zip(entries, ends, strict=True)]


def traced_names() -> set[Name]:
    return {name for trace in log_traces() for name in trace}


def _prune_session_maps(keep_identifier) -> None:
    """
    Prunes session trace/warp maps when they grow beyond rollback history,
    even when live reload is inactive.
    """

    traces = get_traces()
    warps = get_warps()
    limit = 2 * renpy.config.rollback_length + 16
    if len(traces) <= limit and len(warps) <= limit:
        return

    log = renpy.game.log
    used = {i.identifier for i in (log.log if log is not None else ())} | {keep_identifier}

    for i in [i for i in traces if i not in used]:
        del traces[i]
    for i in [i for i in warps if i not in used]:
        del warps[i]


def before_statement(context, node) -> None:
    """
    Called before each statement runs.
    """

    if not context.rollback or renpy.game.log.current is None:
        return

    traces = get_traces()
    identifier = renpy.game.log.current.identifier
    trace = traces.get(identifier)

    if trace is None:
        trace = traces[identifier] = []
        _prune_session_maps(identifier)

    # A warp can fill the trace by itself.
    warp = get_warps().get(identifier)
    limit = TRACE_LENGTH if warp is None else TRACE_LENGTH + len(warp.path) - warp.start

    if len(trace) < limit:
        trace.append(node.name)

    if current is not None:
        advance(node)


def record_warp(
    path,
    target,
    start: int = 0,
    variables: dict[str, Any] | None = None,
    keep_scene: bool = False,
    allow_fallback: bool = False,
) -> Callable[[int], None] | None:
    """
    Gives a warp a rollback entry, to repeat it from.

    Returns a function that adds an entry after some statements.
    """

    if not renpy.config.developer:
        return None

    debugger_mod = sys.modules.get("renpy.debugger")
    has_debugger = debugger_mod is not None and debugger_mod.get_debugger() is not None
    if not renpy.livereload.active() and not has_debugger:
        return None

    log = renpy.game.log
    traces = get_traces()
    first = start
    names = [i.name for i in path]
    name = renpy.game.context().current

    def record(start: int, entry_name=None) -> None:
        identifier = log.current.identifier
        traces[identifier] = [name if entry_name is None else entry_name, *names[start:]]
        get_warps()[identifier] = Warp(
            target.name,
            names,
            start,
            variables=variables,
            keep_scene=keep_scene,
            allow_fallback=allow_fallback,
        )
        _prune_session_maps(identifier)

    def checkpoint(count: int) -> None:
        nonlocal start

        # The next entry runs the rest.
        del traces[log.current.identifier][1 + first + count - start :]
        start = first + count
        log.begin(force=True)
        record(start, entry_name=names[start - 1] if start > 0 else name)

    if log.current is None:
        return None

    if log.current.context.current != name:
        log.begin(force=True)

    record(start)

    return checkpoint


def take_warp():
    """
    The target and path of the warp to repeat, and its start.
    """

    global warp_entry

    identifier, warp_entry = warp_entry, None
    warp = get_warps().get(identifier)

    if current is None or warp is None:
        return None

    namemap = renpy.game.script.namemap
    target = namemap.get(warp.target)

    if target is None:
        return None

    def fallback_from_start():
        """
        Handles an unmendable warp. If we rolled back to a mid-warp entry
        (start > 0), replaying from 0 on top of it would double-execute
        statements 0..start-1, so roll back to a start==0 entry or restart.
        """

        global warp_entry

        if warp.start == 0:
            return target, None, 0, warp.variables, warp.keep_scene, warp.allow_fallback

        warps = get_warps()
        for entry in reversed(renpy.game.log.log):
            other = warps.get(entry.identifier)
            if (
                other is not None
                and other.start == 0
                and renpy.game.script.has_label(entry.context.current)
            ):
                warp_entry = entry.identifier
                raise renpy.rollback.RollbackException(0, greedy=False, entry=entry)

        clear()
        renpy.warp._restart_warp = (target, warp.variables, warp.keep_scene, warp.allow_fallback)
        renpy.exports.full_restart()

    path = [namemap[i] for i in warp.path[warp.start :] if i in namemap]
    mended = renpy.warp.mend_path(path, target, current.changed)

    if mended is None:
        return fallback_from_start()

    prefix = []
    for i in warp.path[: warp.start]:
        node = namemap.get(i)
        if node is None:
            return fallback_from_start()
        prefix.append(node)

    return target, [*prefix, *mended], warp.start, warp.variables, warp.keep_scene, warp.allow_fallback


def is_at(target) -> bool:
    """
    True if the game is at a statement it warped to.
    """

    if renpy.game.context().current == target.name:
        return True

    warps = get_warps()

    for entry in reversed(renpy.game.log.log):
        if entry.hard_checkpoint:
            return False

        if entry.identifier in warps:
            return warps[entry.identifier].target == target.name

    return False


def find_warp(path, limit: int):
    """
    Finds the rollback entry that's closest to the end of a path.

    Returns it, the offset into the path that its warp begins at, and how
    many statements ran from there.
    """

    names = [i.name for i in path]
    warps = get_warps()

    for entry in reversed(renpy.game.log.log):
        warp = warps.get(entry.identifier)

        if warp is None:
            continue

        if not warp.start:
            return entry, max(0, len(path) - limit), 0

        if warp.path[0] not in names:
            continue

        offset = names.index(warp.path[0])
        end = offset + warp.start

        if len(path) - end <= limit and names[offset:end] == warp.path[: warp.start]:
            return entry, offset, warp.start

    return None, max(0, len(path) - limit), 0


def advance(node) -> None:
    """
    Checks if a statement ends the catch up.
    """

    global current

    if not current.arriving:
        return

    if node.name == current.anchor:
        # Timed pauses end at once after a rollback.
        if not isinstance(node, renpy.ast.Say):
            renpy.game.after_rollback = False

        current = None

    elif node.name in current.changed and isinstance(node, renpy.ast.With):
        renpy.game.interface.suppress_transition = False


def answer(roll_forward, trans_pause: bool):
    """
    The result of an interaction, or None to run it.
    """

    global current

    if current is None:
        return None

    if trans_pause:
        return None

    context = renpy.game.context()

    if not context.rollback:
        current = None
        return None

    if current.arriving and context.current == current.anchor:
        current = None
        return None

    log = renpy.game.log

    if not current.arriving:
        value = roll_forward

        if value is None and context.info._current_interact_type == "screen":
            value = log.forward_info()

        if value is not None:
            return (renpy.exports.roll_forward_core(value),)

    if context.current in current.known:
        node = renpy.game.script.namemap.get(context.current)

        if isinstance(node, renpy.ast.Say):
            return (False,)

    if not current.arriving:
        renpy.game.after_rollback = False
    current = None

    return None


def quiet() -> bool:
    """
    True if sounds shouldn't play.
    """

    if current is None:
        return False

    return renpy.game.context().current not in current.changed


def keeps_forward() -> bool:
    return current is not None


def rename(update: Update) -> None:
    """
    Points saved positions at the statements replacing removed ones, and drops
    stale roll-forward answers for deleted statements or edited menus.
    """

    moved = update.moved
    changed_menus = update.changed_menus

    if not moved and not changed_menus:
        return

    def new_name(name):
        return resolve_moved(name, moved)

    log = renpy.game.log
    entries = list(log.log)
    if log.current is not None and not any(i is log.current for i in entries):
        entries.append(log.current)

    contexts = [*renpy.game.contexts, *(i.context for i in entries)]

    moved_entries = set()
    if moved:
        for rb in entries:
            if (
                rb.context is not None
                and rb.context.current is not None
                and new_name(rb.context.current) != rb.context.current
            ):
                moved_entries.add(id(rb))

        for context in contexts:
            if context is None:
                continue

            if context.current is not None:
                context.current = new_name(context.current)

            if context.come_from_name is not None:
                context.come_from_name = new_name(context.come_from_name)
            context.return_stack[:] = [new_name(i) for i in context.return_stack]
            context.call_location_stack[:] = [new_name(i) for i in context.call_location_stack]

    for rb in entries:
        if rb.forward is None or rb.context is None:
            continue
        cur = rb.context.current
        if cur in changed_menus or id(rb) in moved_entries:
            rb.forward = None

    new_forward = []
    for i in log.forward:
        target = new_name(i.name) if moved else i.name
        if target in changed_menus or target != i.name:
            continue
        i.name = target
        new_forward.append(i)
    log.forward[:] = new_forward

    if moved:
        for warp in get_warps().values():
            warp.target = new_name(warp.target)
            warp.path[:] = [new_name(i) for i in warp.path]

        traces = get_traces()
        for trace in traces.values():
            trace[:] = [new_name(i) for i in trace]

        log.identifier_cache = None


def first_edited(update: Update, running: Name) -> int | None:
    """
    The index of the first rollback entry that ran an edit.
    """

    entries = renpy.game.log.log
    linked = update.changed | update.relinked

    for index, (entry, trace) in enumerate(zip(entries, log_traces(), strict=True)):
        if index == len(entries) - 1 and trace and trace[-1] == running:
            edited = running in update.changed or not linked.isdisjoint(trace[:-1])
        else:
            edited = not linked.isdisjoint(trace)

        if edited and renpy.game.script.has_label(entry.context.current):
            return index

    return None


def find_entry(update: Update):
    """
    Returns the earliest rollback entry that ran edited statements.
    """

    entries = renpy.game.log.log
    base = renpy.livereload.definitions.rollback_context()

    if base is None or not entries or (first := first_edited(update, base.current)) is None:
        return None

    traces = get_traces()

    # Entries left by earlier rollbacks hold nothing.
    while first and entries[first - 1].identifier not in traces and not entries[first - 1].checkpoint:
        if not renpy.game.script.has_label(entries[first - 1].context.current):
            break

        first -= 1

    return entries[first]


def start(entry, update: Update) -> None:
    """
    Rolls back to entry, then runs to the current statement.
    """

    global current, warp_entry

    log = renpy.game.log
    base = renpy.livereload.definitions.rollback_context()
    if base is None:
        return

    known = set(update.added)

    for i in log_traces()[log.log.index(entry) :]:
        known.update(i)

    # The forward log can shrink before control arrives.
    current = CatchUp(base.current, len(log.forward), known, update.changed | update.added)

    warp_entry = entry.identifier

    renpy.config.skipping = None

    raise renpy.rollback.RollbackException(0, greedy=False, entry=entry)
