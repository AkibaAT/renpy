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

# This code implements the ability to "warp" to a given location in
# the Ren'Py source code, given the filename and line number of the
# location.

from __future__ import division, absolute_import, with_statement, print_function, unicode_literals
from renpy.compat import PY2, basestring, bchr, bord, chr, open, pystr, range, round, str, tobytes, unicode  # *


import ast
import bisect
import contextlib
import copy
import functools
import keyword
import sys
import time

import renpy

warp_spec = None
warping = False
following_warp = False

# Elapsed time for replayed displayables so animations finish.
SHOWN_TIME = 60.0

# Seconds of replayed statements between checkpoints.
CHECKPOINT_INTERVAL = 0.03

# The arguments of the warp_to call that follow() waits for.
followed = None

# Session key storing (filename, line, variables) to follow after a reload.
FOLLOW_AFTER_RELOAD = "_follow_after_reload"

# Session keys created by reload_script() that must be cleared when a reload
# is superseded by a post-reload follow warp.
_RELOAD_SESSION_KEYS = (
    "_live_reload_saved_game",
    "_reload_slot",
    "_reload_screen",
    "_reload_screen_args",
    "_reload_screen_kwargs",
    "_main_menu_screen",
    "_main_menu_screen_args",
    "_main_menu_screen_kwargs",
    "_reload_time",
)

# Pending (target, variables, keep_scene, allow_fallback) for restart fallback.
_restart_warp = None

# Last preview variables applied by follow().
last_preview_variables = None

NOT_FOUND = renpy.object.Sentinel("NOT_FOUND")

# Original persistent values saved before follow() previews overwrite them.
saved_preview_persistent = {}

# Preview values currently applied to persistent, so real game writes aren't clobbered.
applied_preview_persistent = {}

# Per-script predecessor maps and static jump targets keyed by filename.
predecessors = {}
jump_targets = {}
predecessors_script = None


# The fields of a context that replaying statements changes.
REPLAY_FIELDS = (
    "current",
    "next_node",
    "say_attributes",
    "temporary_attributes",
    "translate_identifier",
    "alternate_translate_identifier",
    "translated",
    "deferred_translate_identifier",
)


def get_replay_state(ctx):
    return {name: getattr(ctx, name) for name in REPLAY_FIELDS}


def set_replay_state(ctx, state):
    for name, value in state.items():
        setattr(ctx, name, value)


def replay_translate(node, remaining):
    """
    Replays a translation block. Returns the nodes that the translation
    replaces, or None if `remaining` doesn't have the whole block.
    """

    ctx = renpy.game.context()
    source = translation_nodes(node.next)

    # Do not replay the target early when it is inside a block.
    if not remaining.issuperset(source):
        return None

    replay_node(node)

    if ctx.next_node is node.next:
        return ()

    replay_translation(ctx.next_node)
    return source


def reconstruct(nodes, checkpoint=None):
    """
    Reconstructs state along a warp path, executing warpable statements and
    simple literal assignments.

    `checkpoint`
        If given, called periodically with the number of statements replayed.
    """

    global warping

    ctx = renpy.game.context()
    old_state = get_replay_state(ctx)
    old_warping = warping
    old_skipping = renpy.config.skipping

    warping = True
    renpy.config.skipping = "fast"

    checkpoint_time = time.perf_counter() + CHECKPOINT_INTERVAL

    try:
        remaining = set(nodes)
        replaced = set()

        for i, node in enumerate(nodes):
            # A translation block can't be continued from its middle.
            if (
                checkpoint is not None
                and time.perf_counter() > checkpoint_time
                and node not in replaced
                and ctx.translate_identifier is None
                and not renpy.character.multiple_count
            ):
                state = get_replay_state(ctx)
                set_replay_state(ctx, old_state)
                checkpoint(i)
                set_replay_state(ctx, state)

                checkpoint_time = time.perf_counter() + CHECKPOINT_INTERVAL

            remaining.discard(node)

            if node in replaced:
                continue

            if not isinstance(node, renpy.ast.Translate):
                replay_node(node)
            else:
                source = replay_translate(node, remaining)
                if source is not None:
                    replaced.update(source)
                else:
                    replay_node(node)

                    # A partial source block has no unambiguous translated prefix.
                    ctx.translated = False
    finally:
        set_replay_state(ctx, old_state)
        renpy.config.skipping = old_skipping
        warping = old_warping


def start_animation(d):
    if isinstance(d, renpy.atl.ATLTransformBase) and d.atl_st_offset is None:
        d.atl_st_offset = 0


def finish_animation(d):
    """
    Advances nested transforms to SHOWN_TIME so their animations finish.
    """

    while isinstance(d, renpy.display.transform.Transform):
        start_animation(d)

        # Initialize event handlers before advancing st/at.
        d.update_state()

        d.st = max(d.st, SHOWN_TIME)
        d.at = max(d.at, SHOWN_TIME)
        d.update_state()
        d = d.child


def finish_animations():
    """
    Advances animations started by replayed statements to their final state.
    """

    scene_lists = renpy.game.context().scene_lists
    scene_lists.set_times(renpy.display.core.get_time() - SHOWN_TIME)

    for entries in scene_lists.layers.values():
        for i in entries:
            if not isinstance(i.displayable, renpy.display.screen.ScreenDisplayable):
                try:
                    finish_animation(i.displayable)
                    i.displayable.visit_all(start_animation)
                except renpy.game.CONTROL_EXCEPTIONS:
                    raise
                except Exception:
                    renpy.display.log.write("While finishing warp animation:")
                    renpy.display.log.exception()


_NUMERIC_AUG_TYPES = (int, float, bool)


def _aug_result_type(lhs_type, op_kind, rhs_type):
    if op_kind == "+":
        if lhs_type in _NUMERIC_AUG_TYPES and rhs_type in _NUMERIC_AUG_TYPES:
            return float if float in (lhs_type, rhs_type) else int
        if lhs_type is str and rhs_type is str:
            return str
        if lhs_type is bytes and rhs_type is bytes:
            return bytes
        if lhs_type is tuple and rhs_type is tuple:
            return tuple
        if lhs_type in (list, renpy.revertable.RevertableList) and rhs_type in (
            list,
            renpy.revertable.RevertableList,
            tuple,
        ):
            return list
        return None

    if op_kind == "-":
        if lhs_type in _NUMERIC_AUG_TYPES and rhs_type in _NUMERIC_AUG_TYPES:
            return float if float in (lhs_type, rhs_type) else int
        if lhs_type in (set, renpy.revertable.RevertableSet) and rhs_type in (
            set,
            renpy.revertable.RevertableSet,
        ):
            return set
        return None

    return None


@functools.lru_cache(maxsize=512)
def _parse_literal_assignments(source):
    """
    Parses `source` and returns a tuple of (name, op_kind, value_type) for each
    target if the source contains only literal assignments or augmented literal
    assignments to simple names, otherwise None.
    """

    try:
        body = ast.parse(source).body
        if not body:
            return None

        rv = []
        for i in body:
            if isinstance(i, ast.Assign):
                targets = i.targets
                op_kind = None
            elif isinstance(i, ast.AugAssign):
                if isinstance(i.op, ast.Add):
                    op_kind = "+"
                elif isinstance(i.op, ast.Sub):
                    op_kind = "-"
                else:
                    return None
                targets = [i.target]
            else:
                return None

            if not all(isinstance(t, ast.Name) for t in targets):
                return None

            value = ast.literal_eval(i.value)
            value_type = type(value)
            for t in targets:
                rv.append((t.id, op_kind, value_type))

    except (SyntaxError, TypeError, ValueError):
        return None

    return tuple(rv)


def assigns_literals(node):
    """
    Returns true if `node` is a Python statement containing only literal
    assignments or augmented literal assignments (such as `+=`) to safe
    variable names in the default store.
    """

    if not isinstance(node, renpy.ast.Python) or node.hide or node.store != "store":
        return False

    targets = _parse_literal_assignments(node.code.source)
    if targets is None:
        return False

    constants = renpy.pyanalysis.constants
    assigned_types = {}

    for name, op_kind, value_type in targets:
        if name.startswith("_") or name in RESERVED_PREVIEW_NAMES or name in constants:
            return False

        existing = renpy.store.__dict__.get(name, NOT_FOUND)
        if isinstance(existing, renpy.python.StoreModule):
            return False

        if op_kind is None:
            assigned_types[name] = value_type
        else:
            if name in assigned_types:
                lhs_type = assigned_types[name]
            elif existing is not NOT_FOUND:
                lhs_type = type(existing)
            else:
                return False

            result_type = _aug_result_type(lhs_type, op_kind, value_type)
            if result_type is None:
                return False
            assigned_types[name] = result_type

    return True


def replay_node(node):
    ctx = renpy.game.context()
    ctx.current = node.name
    ctx.next_node = node.next

    last_say_fields = (
        "_last_say_who",
        "_last_say_what",
        "_last_say_args",
        "_last_say_kwargs",
        "_last_raw_what",
        "_side_image_attributes",
        "_side_image_attributes_reset",
    )
    missing = object()
    old_say = {name: getattr(renpy.store, name, missing) for name in last_say_fields}
    old_multiple = renpy.character.multiple_count
    old_attributes = ctx.say_attributes, ctx.temporary_attributes
    old_deferred = ctx.deferred_translate_identifier
    old_translation = ctx.translate_identifier, ctx.alternate_translate_identifier, ctx.translated
    old_retained = None

    try:
        if isinstance(node, renpy.ast.Say):
            old_retained = set(renpy.exports.get_showing_tags(renpy.store.bubble.retain_layer))

        if node.can_warp():
            node.execute()

            # The next transform of the layer continues from this one.
            if isinstance(node, (renpy.ast.ShowLayer, renpy.ast.Camera)):
                scene_lists = ctx.scene_lists
                # Create layer_transform/camera_transform before finishing them.
                scene_lists.transform_layer(node.layer, renpy.display.layout.Null())
                finish_animation(scene_lists.layer_transform[node.layer])
                finish_animation(scene_lists.camera_transform[node.layer])

            # TranslateSay.execute can redirect without executing the say.
            if isinstance(node, renpy.ast.TranslateSay) and ctx.next_node is not node.next:
                translated = ctx.next_node
                if isinstance(translated, renpy.ast.TranslateSay):
                    replay_node(translated)
                else:
                    replay_translation(translated)

        elif isinstance(node, (renpy.ast.Translate, renpy.ast.EndTranslate)):
            node.execute()
        elif assigns_literals(node):
            renpy.python.py_exec_bytecode(node.code.bytecode)
            clear_retain_for_node(node)
        else:
            clear_retain_for_node(node)

    except renpy.game.CONTROL_EXCEPTIONS:
        raise
    except Exception:
        ctx.translate_identifier, ctx.alternate_translate_identifier, ctx.translated = old_translation
        for name, value in old_say.items():
            if value is missing:
                if hasattr(renpy.store, name):
                    delattr(renpy.store, name)
            else:
                setattr(renpy.store, name, value)
        renpy.character.multiple_count = old_multiple
        if old_retained is not None:
            layer = renpy.store.bubble.retain_layer
            for tag in renpy.exports.get_showing_tags(layer):
                if tag.startswith("_retain_") and tag not in old_retained:
                    renpy.exports.hide_screen(tag, layer=layer, immediately=True)
        renpy.exports.write_log(
            "While warping, ignoring statement at %s:%s:",
            getattr(node, "filename", "<unknown>"),
            getattr(node, "linenumber", 0),
        )
        renpy.display.log.exception()
    finally:
        ctx.say_attributes, ctx.temporary_attributes = old_attributes
        ctx.deferred_translate_identifier = old_deferred
        renpy.config.skipping = "fast"


def translation_nodes(node):
    nodes = []
    seen = set()
    while node is not None and node not in seen:
        seen.add(node)
        nodes.append(node)
        if isinstance(node, (renpy.ast.EndTranslate, renpy.ast.TranslateSay)):
            break
        node = node.next
    return nodes


def replay_translation(node):
    for translated in translation_nodes(node):
        replay_node(translated)


def clear_retain_for_node(node):
    # Menus and screens remain skipped, but still delimit retained dialogue.
    bubble = renpy.store.bubble
    if bubble.statement_callback not in renpy.config.statement_callbacks:
        return

    if isinstance(node, renpy.ast.Menu):
        name = "menu"
        if node.arguments is not None and node.arguments.evaluate()[1].get("nvl") is True:
            name = "menu-nvl"
        if node.has_caption or renpy.config.choice_empty_window:
            name += "-with-caption"
    elif isinstance(node, renpy.ast.UserStatement):
        name = node.get_name()
    else:
        info = node.diff_info()
        name = getattr(info[0], "__name__", "").lower()

    bubble.statement_callback(name)


def next_statement(n):
    """
    Returns the next statement after `n`, or None.
    """

    if isinstance(n, renpy.ast.UserStatement):
        return n.get_next()

    return getattr(n, "next", None)


def followers(n):
    """
    Yields successor statements reachable from `n`.
    """

    if isinstance(n, renpy.ast.Menu):
        yield from (i[2][0] for i in n.items if i[2] is not None)

    elif isinstance(n, renpy.ast.Jump):
        if not n.expression and n.target in renpy.game.script.namemap:
            yield renpy.game.script.namemap[n.target]
        return

    elif isinstance(n, renpy.ast.While):
        yield n.block[0]

    elif isinstance(n, renpy.ast.If):
        yield from (block[0] for _condition, block in n.entries)

        if any(condition == "True" for condition, _block in n.entries):
            return

    following = next_statement(n)

    if following is not None:
        yield following


def forget_paths(filenames=None):
    """
    Called when scripts were edited.

    `filenames`
        The scripts, or None if other scripts can now lead elsewhere.
    """

    if filenames is None:
        predecessors.clear()
        jump_targets.clear()
    else:
        for i in filenames:
            predecessors.pop(i, None)
            jump_targets.pop(i, None)

        script = renpy.game.script
        if script is not None and predecessors:
            labels = set()
            for fn in filenames:
                for n in renpy.script.collapse_stmts(script.file_stmts.get(fn, ())):
                    if isinstance(n.name, str):
                        labels.add(n.name)

            for other in list(predecessors):
                targets = jump_targets.get(other, ())
                if any(target in labels or target not in script.namemap for target in targets):
                    predecessors.pop(other, None)
                    jump_targets.pop(other, None)


def clear_preview_variables():
    """
    Clears cached cursor-follow preview variables and restores persistent overrides.
    """

    global last_preview_variables

    last_preview_variables = None
    restore_preview_persistent()


def closer(a, b, node):
    """
    Returns the statement that's more likely to lead to `node`.
    """

    for fn in (
        lambda i: i.filename == node.filename,
        lambda i: i.linenumber <= node.linenumber,
        lambda i: i.linenumber,
    ):
        a_key = fn(a)
        b_key = fn(b)

        if a_key != b_key:
            return a if a_key > b_key else b

    return a


def _iter_story_stmts(stmts):
    """
    Yields statements in `stmts`, skipping Testcase nodes and foreign-language
    Translate/TranslateSay subtrees so translation files don't leak into
    story predecessor graphs.
    """

    stack = list(reversed(stmts))
    while stack:
        n = stack.pop()
        if isinstance(n, renpy.ast.Testcase):
            continue
        if isinstance(n, (renpy.ast.Translate, renpy.ast.TranslateSay)) and n.language:
            continue

        yield n

        if isinstance(n, (renpy.ast.Init, renpy.ast.Label, renpy.ast.While, renpy.ast.Translate, renpy.ast.TranslateBlock)):
            if n.block:
                stack.extend(reversed(n.block))
        elif isinstance(n, renpy.ast.Menu):
            for _label, _condition, block in reversed(n.items):
                if block:
                    stack.extend(reversed(block))
        elif isinstance(n, renpy.ast.If):
            for _condition, block in reversed(n.entries):
                if block:
                    stack.extend(reversed(block))


def _find_predecessors_and_jumps(stmts):
    rv = {}
    jumps = set()

    for n in _iter_story_stmts(stmts):
        if isinstance(n, renpy.ast.Jump) and not n.expression:
            jumps.add(n.target)

        for i in followers(n):
            old = rv.get(i.name)
            rv[i.name] = n if old is None else closer(n, old, i)

    return rv, jumps


def get_predecessors():
    """
    Returns the per-script predecessor maps keyed by filename.
    """

    global predecessors_script

    script = renpy.game.script

    if predecessors_script is not script:
        predecessors.clear()
        jump_targets.clear()
        predecessors_script = script

    for filename, stmts in script.file_stmts.items():
        if filename not in predecessors:
            predecessors[filename], jump_targets[filename] = _find_predecessors_and_jumps(stmts)

    return predecessors


def predecessor(node, scripts):
    """
    Returns the predecessor of `node`, or None.

    `scripts`
        Predecessor mapping returned by `get_predecessors()`.
    """

    rv = scripts.get(node.filename, {}).get(node.name)

    if rv is not None:
        return rv

    for i in scripts.values():
        n = i.get(node.name)

        if n is not None:
            rv = n if rv is None else closer(n, rv, node)

    return rv


def find_path(node):
    """
    Returns the statements preceding `node` in execution order.
    """

    scripts = get_predecessors()
    seen = {node.name}
    rv = []

    node = predecessor(node, scripts)
    while node is not None:
        if node.name in seen:
            break

        rv.append(node)
        seen.add(node.name)
        node = predecessor(node, scripts)

    rv.reverse()

    return rv


def join(start, end, added):
    """
    Returns the `added` statements that lead from `start` to `end`, or None.
    """

    # Maps each statement to the one before it.
    reached = {start: None}
    todo = [start]

    for n in todo:
        following = list(followers(n))

        if end in following:
            break

        for i in following:
            if i.name in added and i not in reached:
                reached[i] = n
                todo.append(i)
    else:
        return None

    rv = []

    while n is not start:
        rv.append(n)
        n = reached[n]

    rv.reverse()

    return rv


def mend_path(path, node, added):
    """
    Fits a path to an edited script, or returns None.
    """

    rv = []

    for start, end in zip(path, [*path[1:], node]):
        joined = join(start, end, added)

        if joined is None:
            return None

        rv.append(start)
        rv.extend(joined)

    return rv


def is_warped():
    """
    Returns true if the current game was entered by cursor-follow warping.
    """

    if following_warp:
        return True

    contexts = renpy.game.contexts
    return bool(contexts and contexts[0].warped)


def _preview_value_matches(current, expected):
    if current is expected:
        return True
    if current is NOT_FOUND or expected is NOT_FOUND:
        return False
    try:
        return bool(current == expected)
    except Exception:
        return False


def restore_preview_persistent():
    """
    Restores persistent attributes that cursor-follow previews overwrote,
    preserving any attributes that game code subsequently modified.
    """

    if not saved_preview_persistent:
        applied_preview_persistent.clear()
        return

    persistent = renpy.game.persistent
    if persistent is not None:
        for attr, original in saved_preview_persistent.items():
            if attr in applied_preview_persistent:
                current = persistent.__dict__.get(attr, NOT_FOUND)
                if not _preview_value_matches(current, applied_preview_persistent[attr]):
                    continue
            if original is NOT_FOUND:
                persistent.__dict__.pop(attr, None)
            else:
                setattr(persistent, attr, original)

    saved_preview_persistent.clear()
    applied_preview_persistent.clear()


@contextlib.contextmanager
def without_preview_persistent():
    """
    Temporarily restores preview-overridden persistent attributes so real
    persistent changes can be detected and saved without leaking previews.
    """

    persistent = renpy.game.persistent
    if not saved_preview_persistent or persistent is None:
        yield
        return

    overrides = {}
    before = {}
    for attr, original in list(saved_preview_persistent.items()):
        current = persistent.__dict__.get(attr, NOT_FOUND)
        if attr in applied_preview_persistent and not _preview_value_matches(current, applied_preview_persistent[attr]):
            saved_preview_persistent.pop(attr, None)
            applied_preview_persistent.pop(attr, None)
            continue
        overrides[attr] = current
        if original is NOT_FOUND:
            persistent.__dict__.pop(attr, None)
        else:
            setattr(persistent, attr, original)
        before[attr] = persistent.__dict__.get(attr, NOT_FOUND)

    if not overrides:
        yield
        return

    try:
        yield
    finally:
        for attr, value in overrides.items():
            if attr not in saved_preview_persistent:
                continue
            after = persistent.__dict__.get(attr, NOT_FOUND)
            try:
                changed = bool(after != before[attr])
            except Exception:
                changed = after is not before[attr]
            if changed:
                saved_preview_persistent[attr] = after
            if value is NOT_FOUND:
                persistent.__dict__.pop(attr, None)
            else:
                setattr(persistent, attr, value)


RESERVED_PREVIEW_NAMES = frozenset({
    "config",
    "renpy",
    "store",
    "persistent",
    "build",
    "gui",
    "preferences",
    "style",
    "ui",
    "im",
    "audio",
    "achievement",
    "updater",
    "main_menu",
    "say",
    "menu",
    "narrator",
    "adv",
    "nvl",
    "nvl_list",
    "extend",
    "centered",
    "suppress_overlay",
    "save_name",
})


def _to_revertable(value):
    if isinstance(value, dict) and not isinstance(value, renpy.revertable.RevertableDict):
        return renpy.revertable.RevertableDict({k: _to_revertable(v) for k, v in value.items()})
    if isinstance(value, list) and not isinstance(value, renpy.revertable.RevertableList):
        return renpy.revertable.RevertableList([_to_revertable(v) for v in value])
    if isinstance(value, set) and not isinstance(value, renpy.revertable.RevertableSet):
        return renpy.revertable.RevertableSet({_to_revertable(v) for v in value})
    if type(value) is tuple:
        return tuple(_to_revertable(v) for v in value)
    return value


def apply_preview_variables(variables):
    """
    Applies preview variables to the store after a warp reconstruction.
    """

    restore_preview_persistent()

    if not variables:
        return

    constants = renpy.pyanalysis.constants

    for name, value in variables.items():
        parts = name.split(".")

        if not all(i.isidentifier() and not keyword.iskeyword(i) and not i.startswith("_") for i in parts):
            continue

        if len(parts) == 1:
            if (
                parts[0] in RESERVED_PREVIEW_NAMES
                or parts[0] in constants
                or isinstance(renpy.store.__dict__.get(parts[0]), renpy.python.StoreModule)
            ):
                continue
            setattr(renpy.store, parts[0], _to_revertable(value))
        elif parts[0] == "persistent" and len(parts) == 2:
            if renpy.game.persistent is not None:
                original = renpy.game.persistent.__dict__.get(parts[1], NOT_FOUND)
                saved_preview_persistent.setdefault(parts[1], original)
                try:
                    applied_preview_persistent[parts[1]] = copy.deepcopy(value)
                except Exception:
                    applied_preview_persistent[parts[1]] = value
                setattr(renpy.game.persistent, parts[1], value)
        else:
            if parts[0] in RESERVED_PREVIEW_NAMES or name in constants:
                continue
            store_dict = renpy.python.store_dicts.get("store." + ".".join(parts[:-1]))

            if (
                store_dict is not None
                and not store_dict.get("_constant")
                and not isinstance(store_dict.get(parts[-1]), renpy.python.StoreModule)
            ):
                store_dict[parts[-1]] = _to_revertable(value)


def warp_to(node, path=None, start=0, variables=None, keep_scene=False, allow_fallback=False):
    """
    Replays the statements leading to `node`, then jumps there.

    `start`
        How many statements of the path have run.

    `variables`
        If given, a dict of store, persistent, or substore values to set after
        replaying.

    `keep_scene`
        If true, returning from the target label keeps its final scene on
        screen at ``_warp_end`` until clicked.

    `allow_fallback`
        If true, enables fallback placeholders for unresolved interpolations
        and dynamic speaker names (used by cursor-follow previews).
    """

    global warping, following_warp

    if path is None:
        path = find_path(node)[-renpy.config.warp_limit :]

    # Restore any previous preview persistent overrides before replaying so
    # rollback-based follow() reconstructs against real persistent state.
    restore_preview_persistent()

    if allow_fallback:
        renpy.game.context().warped = True
    checkpoint = renpy.livereload.catchup.record_warp(
        path,
        node,
        start,
        variables=dict(variables) if variables else None,
        keep_scene=keep_scene,
        allow_fallback=allow_fallback,
    )
    old_warping = warping
    old_following_warp = following_warp
    warping = True
    following_warp = allow_fallback
    try:
        reconstruct(path[start:], checkpoint)
        finish_animations()
    finally:
        following_warp = old_following_warp
        warping = old_warping
    apply_preview_variables(variables)

    # Now, return the name of the place where we will warp to. This
    # becomes the new starting point of the game.

    renpy.config.skipping = None
    renpy.game.after_rollback = True

    renpy.exports.block_rollback()

    if keep_scene:
        # Returning from the target label keeps the final scene on screen until clicked.
        renpy.game.context().call(node.name, return_site="_warp_end")
    else:
        renpy.game.context().goto_label(node.name)
    renpy.game.context().come_from(node.name, "_after_warp")
    raise renpy.execution.RestartContext()


def find_statement(filename, line):
    """
    Returns the statement at `filename:line`, or None.
    """

    nodes = [
        n
        for n in renpy.script.collapse_stmts(renpy.game.script.file_stmts.get(filename, []))
        if not isinstance(n, renpy.ast.Testcase)
    ]
    nodes.sort(key=lambda n: n.linenumber)

    count = bisect.bisect_right(nodes, line, key=lambda n: n.linenumber)

    if not count:
        return None

    linenumber = nodes[count - 1].linenumber
    first = bisect.bisect_left(nodes, linenumber, 0, count, key=lambda n: n.linenumber)
    node = nodes[first]

    if linenumber == line or count == len(nodes):
        return node

    # Choices and conditions have no statements of their own.
    for n in reversed(nodes[:count]):
        if isinstance(n, renpy.ast.Menu):
            if any(block and block[0] is nodes[count] for _label, _condition, block in n.items):
                return n

        elif isinstance(n, renpy.ast.If) and any(block and block[0] is nodes[count] for _condition, block in n.entries):
            return nodes[count]

    return node


def _resolve_follow_target(filename, line):
    """
    Resolves `filename:line` to `(node, path)` if it is inside a label, or None.
    """

    node = find_statement(filename, line)

    if node is None or isinstance(
        node,
        (
            renpy.ast.Init,
            renpy.ast.EarlyPython,
            renpy.ast.RPY,
            renpy.ast.TranslateBlock,
            renpy.ast.TranslatePython,
            renpy.ast.TranslateString,
        ),
    ):
        return None

    if isinstance(node, (renpy.ast.Translate, renpy.ast.TranslateSay)) and node.language is not None:
        return None

    path = find_path(node)

    if not any(isinstance(i, renpy.ast.Label) for i in (*path, node)):
        return None

    # The arguments of the label are unknown.
    if isinstance(node, renpy.ast.Label) and node.parameters is not None:
        if node.next is None:
            return None
        path.append(node)
        node = node.next

    return node, path


def _clear_reload_session():
    for key in _RELOAD_SESSION_KEYS:
        renpy.session.pop(key, None)


def follow(filename, line, variables=None):
    """
    Warps the running game to `filename:line` if it is inside a label.
    Returns false otherwise.
    """

    global followed, last_preview_variables

    if not renpy.config.developer:
        return False

    resolved = _resolve_follow_target(filename, line)
    if resolved is None:
        return False

    node, path = resolved

    normalized = dict(variables) if variables else None
    catchup = renpy.livereload.catchup
    limit = renpy.config.warp_limit
    entry = None
    start = 0

    full_path = path

    if len(renpy.game.contexts) == 1 and renpy.game.contexts[0].rollback:
        if catchup.is_at(node) and normalized == last_preview_variables:
            return True

        entry, offset, start = catchup.find_warp(full_path, limit)
        path = full_path[offset:]
    else:
        path = full_path[-limit:]

    if entry is not None:
        log = renpy.game.log
        if log is None or not log.log or not any(rb is entry for rb in log.log):
            entry = None
        elif not renpy.game.script.has_label(entry.context.current):
            entry = None

        if entry is None:
            start = 0
            path = full_path[-limit:]

    catchup.clear()
    last_preview_variables = normalized
    followed = (node, path, start, normalized)
    renpy.config.skipping = None

    if entry is None:
        renpy.exports.full_restart()

    raise renpy.rollback.RollbackException(0, greedy=False, entry=entry)


def warp():
    """
    Given a filename and line number, this attempts to warp the user
    to that filename and line number.
    """

    global warp_spec, followed, _restart_warp, last_preview_variables

    if _restart_warp is not None:
        target, variables, keep_scene, allow_fallback = _restart_warp
        _restart_warp = None
        warp_to(target, None, 0, variables=variables, keep_scene=keep_scene, allow_fallback=allow_fallback)

    if followed is not None:
        args = followed
        followed = None
        warp_to(*args, keep_scene=True, allow_fallback=True)

    pending_follow = renpy.session.pop(FOLLOW_AFTER_RELOAD, None)
    if pending_follow is not None and renpy.config.developer:
        filename, line, variables = pending_follow
        resolved = _resolve_follow_target(filename, line)
        if resolved is not None:
            node, full_path = resolved
            normalized = dict(variables) if variables else None
            _clear_reload_session()
            renpy.livereload.catchup.clear()
            last_preview_variables = normalized
            renpy.config.skipping = None
            debugger = None
            if (debugger_mod := sys.modules.get("renpy.debugger")) is not None:
                debugger = debugger_mod.get_debugger()
            if debugger is not None:
                debugger.begin_follow()
            try:
                warp_to(
                    node,
                    full_path[-renpy.config.warp_limit :],
                    0,
                    variables=normalized,
                    keep_scene=True,
                    allow_fallback=True,
                )
            except renpy.game.CONTROL_EXCEPTIONS:
                raise
            except Exception:
                if debugger is not None:
                    debugger.end_follow()
                raise

    spec = warp_spec
    warp_spec = None

    if spec is not None:
        clear_preview_variables()

    if spec is None:
        warp_again = renpy.livereload.catchup.take_warp()

        if warp_again is not None:
            target, path, start, variables, keep_scene, allow_fallback = warp_again
            warp_to(target, path, start, variables=variables, keep_scene=keep_scene, allow_fallback=allow_fallback)

        return

    if ":" not in spec:
        raise Exception("No : found in warp location.")

    filename, line = spec.split(":", 1)
    line = int(line)

    if not renpy.config.developer:
        raise Exception("Can't warp, developer mode disabled.")

    if not filename.startswith("game/"):
        filename = "game/" + filename

    # Now, attempt to find a statement preceding the line that the
    # user wants to warp to.

    # The namemap is in source order, with each statement before the ones it contains.
    candidates = [n for n in renpy.game.script.namemap.values() if n.filename == filename and n.linenumber <= line]

    # We didn't find any candidate statements, so give up the warp.
    if not candidates:
        raise Exception("Could not find a statement to warp to. ({})".format(spec))

    # Pick the first statement on the closest line at or before the requested line. Several statements can share a
    # line: a Translate, the statements it wraps, and an EndTranslate that has the location of the first wrapped
    # statement but follows the last, which may be on a later line. The first is the one that starts the line.
    linenumber = max(n.linenumber for n in candidates)
    node = next(n for n in candidates if n.linenumber == linenumber)

    warp_to(node)
