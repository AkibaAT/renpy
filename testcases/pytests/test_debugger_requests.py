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

"""
Tests for custom DAP inspector requests.
"""

import base64
from types import SimpleNamespace

import pytest

import renpy
from renpy.debugger import (
    breakpoints,
    formatting,
    image_preview,
    requests,
    rollback_history,
    variables,
)
from renpy.debugger.core import DebuggerState

from .debugger_harness import line


def test_requests_answer_with_a_body(game):
    renpy.game.context().rollback = True
    renpy.game.log.begin(force=True)
    body = requests.handle(game.debugger, "getRollbackHistory", {})
    assert body["count"] == 1
    assert len(body["checkpoints"]) == 1


@pytest.mark.parametrize(
    "name, arguments, message",
    [
        ("gotoCheckpoint", {"index": 99}, "Checkpoint 99 not found"),
        ("followLine", {"file": "/other.rpy", "line": 1}, "Not a script of this game: /other.rpy"),
    ],
)
def test_requests_explain_what_is_wrong(game, name, arguments, message):
    with pytest.raises(ValueError, match=message):
        requests.handle(game.debugger, name, arguments)


def test_rollback_history_shows_changes(game):
    renpy.game.context().rollback = True
    renpy.python.store_dicts["store"]["_begin_rollback"] = True
    game.set_breakpoints(line("$ after = count"))
    history = []
    game.actions.append(lambda: history.extend(rollback_history.find_changes("count", "store")))
    game.run("start")

    assert history[-1]["newValue"] == "1"


def test_followed_line_runs_past_breakpoints(game, mocker):
    lines = []

    def follow(filename, number, variables=None):
        lines.append((filename, number, variables))
        raise renpy.game.JumpException("add")

    mocker.patch.object(renpy.warp, "follow", follow)
    mocker.patch.object(renpy.game.script, "file_stmts", {"game/script.rpy": []})
    game.set_breakpoints(line("$ count = increase"))

    with pytest.raises(renpy.game.JumpException):
        requests.handle(game.debugger, "followLine", {"file": game.path, "line": 3, "variables": {"route": "Mike"}})

    assert lines == [("game/script.rpy", 3, {"route": "Mike"})]

    with pytest.raises(ValueError, match="variables must be an object"):
        requests.handle(game.debugger, "followLine", {"file": game.path, "line": 3, "variables": "bad"})

    renpy.python.store_dicts["store"]["count"] = 0
    assert game.run("add") == []

    if renpy.display.core._debugger_start_interact is not None:
        renpy.display.core._debugger_start_interact()

    assert game.run("add") == [("breakpoint", line("$ count = increase"))]


def test_stopped_game_follows_no_lines(game, mocker):
    follow = mocker.patch.object(renpy.warp, "follow")
    errors = []

    def move():
        with pytest.raises(ValueError, match="The game is stopped") as e:
            requests.handle(game.debugger, "followLine", {"file": game.path, "line": 3})
        errors.append(e)

    game.set_breakpoints(line("$ count = 0"))
    game.actions.append(move)
    game.run("start")

    assert errors
    follow.assert_not_called()


def test_current_file_is_reported(game, mocker):
    events = []
    mocker.patch.object(game.debugger, "_send_event", side_effect=lambda name, body: events.append((name, body)))

    game_node = SimpleNamespace(filename="game/script.rpy", linenumber=12)
    engine_node = SimpleNamespace(filename="renpy/common/00start.rpy", linenumber=4)

    game.debugger.current_node = game_node
    game.debugger._on_interact()
    game.debugger._on_interact()
    assert events == [("renpyLocation", {"file": game.path, "line": 12})]

    game.debugger.current_node = engine_node
    game.debugger._on_interact()
    assert len(events) == 1

    game.debugger.current_node = SimpleNamespace(filename="game/script.rpy", linenumber=15)
    game.debugger._on_interact()
    assert events[-1] == ("renpyLocation", {"file": game.path, "line": 15})

    state = requests.handle(game.debugger, "getSceneState", {})
    assert state["currentFile"] == game.path
    assert state["currentLine"] == 15


def test_formatting_truncates_large_instance_repr_inside_containers():
    """Formatter.repr_instance enforces maxother so huge objects inside containers stay bounded."""

    class Huge:
        def __repr__(self):
            return "X" * 500

    text = formatting.format_value([Huge()], size=40)
    assert len(text) <= 43
    assert "..." in text


def test_script_index_excludes_testcase_and_init_python_from_get_label(game):
    """get_label() returns None for init python functions and ignores ast.Testcase names."""

    idx = renpy.debugger.script_index.get_index()
    assert idx.get_label(game.path, line("value += step")) is None
    assert idx.get_label(game.path, line("$ count = 0")) == "start"


def test_breakpoints_share_resolved_line():
    """
    Multiple breakpoints resolving to the same executable line are kept, checked, and re-resolved.
    """

    manager = breakpoints.BreakpointManager()
    bps = manager.set_breakpoints("game/script.rpy", [{"line": 1}, {"line": 2}], lambda _f, _l: 5)
    assert len(bps) == 2
    assert len(manager.check_breakpoints("game/script.rpy", 5)) == 2
    bps[0].hit_count = 3

    # Re-sending the same breakpoints preserves IDs and hit counts.
    resubmitted = manager.set_breakpoints("game/script.rpy", [{"line": 1}, {"line": 2}], lambda _f, _l: 5)
    assert resubmitted[0].id == bps[0].id
    assert resubmitted[0].hit_count == 3

    changed = manager.resolve_again(lambda _f, requested: 10 if requested == 1 else 20)
    assert sorted(bp.line for bp in changed) == [10, 20]

    # Missing lines preserve DAP response array length parity.
    padded = manager.set_breakpoints("game/script.rpy", [{"line": 0}, {"line": 2}], lambda _f, _l: 5)
    assert len(padded) == 2
    assert padded[0].verified is False
    assert padded[1].verified is True


def test_hit_condition_equals_and_invalid():
    bp = breakpoints.Breakpoint(id=1, file="a.rpy", line=1, requested_line=1, verified=True, hit_condition="= 2")
    bp.hit_count = 1
    assert bp.matches_hit_count() is False
    bp.hit_count = 2
    assert bp.matches_hit_count() is True
    bad = breakpoints.Breakpoint(id=2, file="a.rpy", line=1, requested_line=1, verified=True, hit_condition="bogus")
    bad.hit_count = 1
    assert bad.matches_hit_count() is False


def test_frames_rejects_non_frame_object():
    """
    set_function_local raises TypeError when given a non-frame object.
    """

    with pytest.raises(TypeError, match="Expected a frame object"):
        variables.set_function_local(object(), "x", 1)


def test_script_index_resolves_unprepared_screen_breakpoints(mocker, tmp_path):
    """Breakpoints inside an unprepared screen stay inside the screen rather than sliding to the next label."""

    script_file = tmp_path / "script.rpy"
    script_file.write_text("screen hud():\n    text 'hi'\nlabel start:\n    pass\n")
    child = SimpleNamespace(location=(str(script_file), 2), children=(), entries=(), block=None)
    screen_ast = SimpleNamespace(
        name="hud",
        prepared=False,
        location=(str(script_file), 1),
        children=[child],
        entries=(),
        block=None,
        const_ast=None,
        not_const_ast=None,
    )
    screen_node = renpy.ast.Screen((str(script_file), 1), screen_ast)
    screen_node.name = ("screen", 1)
    label_node = renpy.ast.Label((str(script_file), 3), "start", [], None)
    pass_node = renpy.ast.Pass((str(script_file), 4))
    pass_node.name = ("pass", 4)

    mocker.patch.object(
        renpy.game,
        "script",
        SimpleNamespace(namemap={screen_node.name: screen_node, "start": label_node, pass_node.name: pass_node}),
    )
    renpy.debugger.script_index.forget_index()
    try:
        assert renpy.debugger.script_index.get_index().resolve_line(str(script_file), 2) == 2
    finally:
        renpy.debugger.script_index.forget_index()


def test_run_to_line_preserves_call_return_stack_depth(game, mocker):
    """run_to_line computes base_depth using context[0]'s return_stack when jumping inside a call."""

    game.debugger.attach(mocker.Mock())
    ctx = renpy.game.contexts[0]
    ctx.return_stack.append("caller_return")
    mocker.patch.object(game.debugger, "_jump", side_effect=lambda *_args: None)
    mocker.patch.object(renpy.display.interface, "timeout", mocker.Mock(), create=True)

    result = game.debugger.run_to_line(game.path, 4)
    assert result["success"] is True
    game.debugger._run_pending()

    assert game.debugger._run_to is not None
    assert game.debugger._run_to[3] == (1, len(ctx.return_stack))


def test_scene_state_handles_broken_displayable_and_audio_tags(game, mocker):
    """getSceneState isolates displayable errors, preserves multi-word screen names, and strips audio tags."""

    from renpy.debugger import scene

    class BrokenDisplayable:
        def get_placement(self):
            raise RuntimeError("boom")

        def visit_all(self, _cb):
            raise RuntimeError("boom")

    class FakeScreen(renpy.display.screen.ScreenDisplayable):
        def __init__(self):
            self.screen_name = ("hud", "overlay")
            self._location = ("game/screens.rpy", 10)
            self.screen = None

    broken = BrokenDisplayable()
    fake_screen = FakeScreen()
    fake_sl = SimpleNamespace(
        layers={"master": [], "screens": []},
        get_displayable_by_tag=lambda layer, tag: broken if layer == "master" else fake_screen,
    )
    mocker.patch.object(renpy.exports, "scene_lists", return_value=fake_sl)
    mocker.patch.object(
        renpy.exports,
        "get_showing_tags",
        side_effect=lambda layer, sort=True: ["eileen"] if layer == "master" else ["hud"],
    )
    mocker.patch.object(renpy.exports, "get_attributes", return_value=())
    mocker.patch.object(renpy.audio.audio, "channels", {"music": object()})
    mocker.patch.object(renpy.audio.music, "get_playing", return_value="<from 5.0>audio/theme.ogg")

    state = scene.get_state(game.debugger)

    assert state["images"][0]["tag"] == "eileen"
    assert state["images"][0]["position"] == {}
    assert state["images"][0]["file"] is None
    assert state["screens"][0]["name"] == "hud overlay"
    assert state["audio"] == {"music": "theme.ogg"}


def test_rollback_history_tracks_nested_container_mutation(game, mocker):
    """Rollback Walker reports mutations inside nested containers owned by a store variable."""

    from renpy.debugger import rollback_history

    inner = renpy.revertable.RevertableList(["sword"])
    inv = renpy.revertable.RevertableDict({"items": inner})

    store = renpy.python.store_dicts["store"]
    mocker.patch.dict(store, {"inv": inv})
    mocker.patch.object(store, "ever_been_changed", set(store.ever_been_changed) | {"inv"})
    mocker.patch.object(store, "old", renpy.pydict.DictItems(store))

    rb = renpy.rollback.Rollback()
    rb.context = renpy.game.contexts[0].rollback_copy()
    rb.checkpoint = True
    rb.hard_checkpoint = True
    rb.objects = [(inner, [])]

    log = renpy.rollback.RollbackLog()
    log.log = [rb]
    log.current = renpy.rollback.Rollback()
    log.current.context = renpy.game.contexts[0].rollback_copy()
    mocker.patch.object(renpy.game, "log", log)

    changes = rollback_history.find_changes("inv", "store")

    assert len(changes) == 1
    assert changes[0]["oldValue"] == "{'items': []}"
    assert changes[0]["newValue"] == "{'items': ['sword']}"


# --- Layered image inspector & image preview requests ---


class _FakeAttr:
    def __init__(self, attribute: str, group: str | None = None, default: bool = False):
        self.attribute = attribute
        self.group = group
        self.default = default


class _FakeLayer:
    def __init__(self, attribute: str | None, group: str | None, displayable):
        self.attribute = attribute
        self.group = group
        self._displayable = displayable

    def get_displayable(self, active: set[str]):
        if self.attribute is None or self.attribute in active:
            return self._displayable
        return None


class _FakeLayeredImage:
    def __init__(self, attributes, groups=None, layers=None, attribute_function=None):
        self.attributes = attributes
        self.group_to_attributes = groups or {}
        self.layers = layers or []
        self.attribute_function = attribute_function

    def get_banned(self, active: set[str]) -> set[str]:
        banned = set()
        for group_attrs in self.group_to_attributes.values():
            if active & set(group_attrs):
                banned |= set(group_attrs) - active
        return banned


class _FakeLayeredImageProxy:
    def __init__(self, name: str, target):
        self.name = name
        self._target = target

    @property
    def image(self):
        if isinstance(self._target, Exception):
            raise self._target
        return self._target


def test_layered_image_list_shown_and_details_support_proxies_and_aliases(game, mocker):
    """Layered image queries include LayeredImageProxy definitions and aliased `as <tag>` images."""

    eileen = _FakeLayeredImage(
        attributes=[
            _FakeAttr("happy", group="mood", default=True),
            _FakeAttr("sad", group="mood", default=False),
            _FakeAttr("glasses", group=None, default=False),
        ],
        groups={"mood": ["happy", "sad"]},
    )
    proxy = _FakeLayeredImageProxy("eileen glasses", eileen)
    broken_proxy = _FakeLayeredImageProxy("missing", RuntimeError("not found"))

    mocker.patch.object(renpy.store, "LayeredImage", _FakeLayeredImage, create=True)
    mocker.patch.object(renpy.store, "LayeredImageProxy", _FakeLayeredImageProxy, create=True)
    mocker.patch.dict(
        renpy.display.image.images,
        {("eileen",): eileen, ("side", "eileen"): proxy, ("broken",): broken_proxy},
        clear=True,
    )

    sles = {
        "master": [
            SimpleNamespace(tag="clone", name=("eileen", "sad")),
            SimpleNamespace(tag="side", name=("side", "eileen")),
        ]
    }
    mocker.patch.object(renpy.exports, "scene_lists", return_value=SimpleNamespace(layers=sles))
    mocker.patch.object(renpy.exports, "get_showing_tags", return_value=["clone", "side"])
    mocker.patch.object(
        renpy.exports,
        "get_attributes",
        side_effect=lambda tag, layer: ("sad",) if tag == "clone" else ("eileen",),
    )

    listed = requests.handle(game.debugger, "getLayeredImages", {})
    assert listed == {
        "images": [
            {"name": "eileen", "attributeCount": 3, "groupCount": 1},
            {"name": "side eileen", "attributeCount": 3, "groupCount": 1},
        ],
        "count": 2,
    }

    shown = requests.handle(game.debugger, "getShownLayeredImages", {})
    assert shown["images"] == [
        {
            "tag": "clone",
            "layer": "master",
            "baseName": "eileen",
            "fullName": "clone sad",
            "activeAttributes": ["sad"],
        },
        {
            "tag": "side",
            "layer": "master",
            "baseName": "side eileen",
            "fullName": "side eileen",
            "activeAttributes": ["glasses", "happy"],
        },
    ]

    details = requests.handle(game.debugger, "getLayeredImageDetails", {"imageName": "eileen"})
    assert details == {
        "name": "eileen",
        "attributes": [
            {"name": "happy", "group": "mood", "isActive": False, "isDefault": True},
            {"name": "sad", "group": "mood", "isActive": True, "isDefault": False},
            {"name": "glasses", "group": None, "isActive": False, "isDefault": False},
        ],
    }


def test_layered_image_mutations_toggle_preview_and_reject_when_paused(game, mocker):
    """setLayeredImageAttribute and previewLayeredImage update shown state and fail cleanly while paused."""

    from renpy.debugger.core import DebuggerState

    eileen = _FakeLayeredImage(
        attributes=[
            _FakeAttr("happy", group="mood", default=True),
            _FakeAttr("sad", group="mood", default=False),
            _FakeAttr("glasses", group=None, default=False),
        ],
        groups={"mood": ["happy", "sad"]},
    )
    mocker.patch.object(renpy.store, "LayeredImage", _FakeLayeredImage, create=True)
    mocker.patch.object(renpy.store, "LayeredImageProxy", _FakeLayeredImageProxy, create=True)
    mocker.patch.dict(renpy.display.image.images, {("eileen",): eileen}, clear=True)

    current_attrs: list[str] = ["happy"]

    def fake_show(name, tag=None, layer=None):
        for token in name[1:]:
            if token.startswith("-"):
                attr = token[1:]
                if attr in current_attrs:
                    current_attrs.remove(attr)
            else:
                if token in ("happy", "sad"):
                    current_attrs[:] = [a for a in current_attrs if a not in ("happy", "sad")]
                if token not in current_attrs:
                    current_attrs.append(token)

    def make_sl():
        return SimpleNamespace(layers={"master": [SimpleNamespace(tag="eileen", name=("eileen", *current_attrs))]})

    mocker.patch.object(renpy.exports, "scene_lists", side_effect=make_sl)
    mocker.patch.object(renpy.exports, "showing", return_value=True)
    mocker.patch.object(renpy.exports, "get_attributes", side_effect=lambda _t, _l: tuple(current_attrs))
    show_mock = mocker.patch.object(renpy.exports, "show", side_effect=fake_show)
    restart_mock = mocker.patch.object(renpy.exports, "restart_interaction")

    requests.handle(
        game.debugger,
        "setLayeredImageAttribute",
        {"imageTag": "eileen", "attribute": "glasses", "enabled": True},
    )
    assert "glasses" in current_attrs
    restart_mock.assert_called_once()

    # Disabling a default group attribute cannot clear it; error explains how to switch.
    with pytest.raises(ValueError, match="on by default"):
        requests.handle(
            game.debugger,
            "setLayeredImageAttribute",
            {"imageTag": "eileen", "attribute": "happy", "enabled": False},
        )

    requests.handle(game.debugger, "previewLayeredImage", {"imageName": "eileen", "attributes": ["sad"]})
    assert show_mock.call_args_list[-1].args == (("eileen", "sad"),)

    # Mutations are rejected while paused at a breakpoint.
    game.debugger.state = DebuggerState.PAUSED
    with pytest.raises(ValueError, match="paused"):
        requests.handle(
            game.debugger,
            "setLayeredImageAttribute",
            {"imageTag": "eileen", "attribute": "glasses", "enabled": False},
        )
    with pytest.raises(ValueError, match="paused"):
        requests.handle(game.debugger, "previewLayeredImage", {"imageName": "eileen", "attributes": ["happy"]})


def test_scene_state_includes_layered_components_and_isolates_layer_errors(game, mocker):
    """getSceneState marks shown layered images with isLayered and visible components, skipping failing layers."""

    from renpy.debugger import scene

    class BrokenLayer:
        attribute = "bad"
        group = None

        def get_displayable(self, _active):
            raise RuntimeError("condition failed")

    class DummyDisplayable:
        def get_placement(self):
            return (0.5, 1.0)

        def visit_all(self, _cb):
            return None

    eileen = _FakeLayeredImage(
        attributes=[_FakeAttr("happy", group="mood", default=True)],
        groups={"mood": ["happy"]},
        layers=[
            _FakeLayer("happy", "mood", DummyDisplayable()),
            BrokenLayer(),
        ],
    )
    mocker.patch.object(renpy.store, "LayeredImage", _FakeLayeredImage, create=True)
    mocker.patch.object(renpy.store, "LayeredImageProxy", _FakeLayeredImageProxy, create=True)
    mocker.patch.dict(renpy.display.image.images, {("eileen",): eileen}, clear=True)

    disp = DummyDisplayable()
    fake_sl = SimpleNamespace(
        layers={"master": [SimpleNamespace(tag="eileen", name=("eileen", "happy"))]},
        get_displayable_by_tag=lambda _l, _t: disp,
    )
    mocker.patch.object(renpy.exports, "scene_lists", return_value=fake_sl)
    mocker.patch.object(renpy.exports, "get_showing_tags", return_value=["eileen"])
    mocker.patch.object(renpy.exports, "get_attributes", return_value=("happy",))
    mocker.patch.object(renpy.audio.audio, "channels", {})

    state = scene.get_state(game.debugger)

    img = state["images"][0]
    assert img["isLayered"] is True
    assert img["components"] == [
        {"name": "mood:happy", "type": "DummyDisplayable", "file": None, "attribute": "happy", "group": "mood"}
    ]


def test_render_image_preview_encodes_png_and_validates_inputs(game, mocker):
    """renderImagePreview renders an image token list to base64 PNG and rejects invalid renderer or size args."""

    class FakeGL2Draw(image_preview.GL2Draw):
        def __init__(self):
            pass

        def screenshot(self, _render):
            return SimpleNamespace(get_size=lambda: (200, 100))

    class FakeRef:
        def __init__(self, tokens):
            self.tokens = tokens
            self.target = SimpleNamespace(name=tokens) if tokens == ("eileen", "happy") else None

        def find_target(self):
            return self.target is not None

    mocker.patch.object(renpy.display, "draw", FakeGL2Draw())
    mocker.patch.object(renpy.display.image, "ImageReference", FakeRef)
    mocker.patch.object(
        renpy.display.render,
        "render",
        return_value=SimpleNamespace(width=800.0, height=400.0),
    )
    scale_mock = mocker.patch.object(
        renpy.display.scale,
        "smoothscale",
        side_effect=lambda _surf, size: SimpleNamespace(get_size=lambda: size),
    )

    def fake_save_png(_surface, buf, _compress):
        buf.write(b"\x89PNG\r\n\x1a\nfake")

    mocker.patch.object(renpy.display.module, "save_png", side_effect=fake_save_png)

    body = requests.handle(
        game.debugger,
        "renderImagePreview",
        {"imageName": ["eileen", "happy"], "maxWidth": 400, "maxHeight": 100},
    )
    assert body["width"] == 200
    assert body["height"] == 100
    assert body["naturalWidth"] == 800
    assert body["naturalHeight"] == 400
    assert base64.b64decode(body["pngBase64"]) == b"\x89PNG\r\n\x1a\nfake"
    scale_mock.assert_not_called()

    with pytest.raises(ValueError, match="Image not found"):
        requests.handle(game.debugger, "renderImagePreview", {"imageName": ["missing"]})

    with pytest.raises(TypeError, match="maxWidth must be an integer"):
        requests.handle(game.debugger, "renderImagePreview", {"imageName": ["eileen", "happy"], "maxWidth": True})

    mocker.patch.object(renpy.display, "draw", None)
    with pytest.raises(RuntimeError, match="Display is not initialized"):
        requests.handle(game.debugger, "renderImagePreview", {"imageName": ["eileen", "happy"]})


def test_render_image_preview_rejects_minimized_window(game, mocker):
    """renderImagePreview fails cleanly when the GL2 window is minimized or has zero drawable size."""

    class MinimizedGL2Draw(image_preview.GL2Draw):
        def __init__(self):
            self.draw_per_virt = 0.0
            self.drawable_size = (0, 0)

        def screenshot(self, _render):
            raise AssertionError("screenshot should not be called when minimized")

    mocker.patch.object(renpy.display, "draw", MinimizedGL2Draw())
    mocker.patch.object(renpy.easy, "displayable", return_value=SimpleNamespace())
    mocker.patch.object(
        renpy.display.render,
        "render",
        return_value=SimpleNamespace(width=100.0, height=100.0),
    )

    with pytest.raises(RuntimeError, match="minimized"):
        requests.handle(game.debugger, "renderImagePreview", {"imageName": "box.png"})


def test_render_image_preview_rejected_while_paused(game, mocker):
    """renderImagePreview refuses to capture a GL2 screenshot while stopped at a breakpoint."""

    game.debugger.state = DebuggerState.PAUSED
    render_mock = mocker.patch.object(image_preview, "render_preview")

    with pytest.raises(ValueError, match="paused"):
        requests.handle(game.debugger, "renderImagePreview", {"imageName": "box.png"})

    render_mock.assert_not_called()


def test_run_to_line_and_jump_to_label_requests(game, mocker):
    """Custom runToLine and jumpToLabel requests are dispatched through requests.REQUESTS."""

    mocker.patch.object(game.debugger, "run_to_line", return_value={"success": True})
    assert requests.handle(game.debugger, "runToLine", {"source": {"path": game.path}, "line": 3}) == {"success": True}

    with pytest.raises(TypeError, match="line must be an integer"):
        requests.handle(game.debugger, "runToLine", {"source": {"path": game.path}, "line": True})

    mocker.patch.object(game.debugger, "jump_to_label", return_value=True)
    assert requests.handle(game.debugger, "jumpToLabel", {"label": "start"}) == {"success": True}

    with pytest.raises(ValueError, match="No label specified"):
        requests.handle(game.debugger, "jumpToLabel", {})


def test_script_index_get_label_returns_none_inside_private_label(game, mocker):
    """Lines inside a `_`-prefixed label return None instead of the preceding public label."""

    private_label = renpy.ast.Label(("game/script.rpy", 50), "_private_helper", [], None)
    private_label.name = "_private_helper"
    body_stmt = renpy.ast.Pass(("game/script.rpy", 51))
    body_stmt.name = ("game/script.rpy", 51)
    renpy.game.script.namemap["_private_helper"] = private_label
    renpy.game.script.namemap[body_stmt.name] = body_stmt
    renpy.debugger.script_index.forget_index()
    try:
        idx = renpy.debugger.script_index.get_index()
        assert idx.get_label(game.path, 51) is None
    finally:
        renpy.game.script.namemap.pop("_private_helper", None)
        renpy.game.script.namemap.pop(body_stmt.name, None)
        renpy.debugger.script_index.forget_index()


def test_follow_line_preserves_target_across_reload(game, mocker):
    """followLine keeps its target in renpy.session when apply_edits triggers a script reload."""

    mocker.patch.dict(renpy.session)
    mocker.patch.object(renpy.game.script, "file_stmts", {"game/script.rpy": []})
    mocker.patch.object(renpy, "autoreload", False)
    mocker.patch.object(renpy.livereload, "available", return_value=True)
    mocker.patch.object(renpy.exports, "set_autoreload")
    mocker.patch.object(renpy.exports, "reload_script", side_effect=renpy.game.UtterRestartException())

    with pytest.raises(renpy.game.UtterRestartException):
        requests.handle(game.debugger, "followLine", {"file": game.path, "line": 7, "variables": {"route": "Mike"}})

    assert renpy.session[renpy.warp.FOLLOW_AFTER_RELOAD] == ("game/script.rpy", 7, {"route": "Mike"})

    # Disconnecting clears any pending post-reload follow so a later reload does not warp unexpectedly.
    game.debugger.detach()
    assert renpy.warp.FOLLOW_AFTER_RELOAD not in renpy.session


def test_apply_edits_clears_pending_follow_when_not_reloading(game, mocker):
    """apply_edits clears FOLLOW_AFTER_RELOAD if no UtterRestartException occurs (normal edit or rollback)."""

    mocker.patch.dict(renpy.session)
    mocker.patch.object(renpy.game.script, "file_stmts", {"game/script.rpy": []})
    mocker.patch.object(renpy, "autoreload", True)
    mocker.patch.object(renpy.loader, "has_changed", return_value=False)

    game.debugger.apply_edits(game.path, 5, {"score": 1})
    assert renpy.warp.FOLLOW_AFTER_RELOAD not in renpy.session

    mocker.patch.object(renpy.loader, "has_changed", return_value=True)
    mocker.patch.object(renpy.loader, "check_file", return_value=True)
    mocker.patch.object(renpy.loader, "check_autoreload", side_effect=renpy.rollback.RollbackException(0))

    with pytest.raises(renpy.rollback.RollbackException):
        game.debugger.apply_edits(game.path, 5, {"score": 1})

    assert renpy.warp.FOLLOW_AFTER_RELOAD not in renpy.session
