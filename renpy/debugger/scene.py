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


"""Describes what a game shows and plays."""

from __future__ import annotations

import os
from typing import Any, TYPE_CHECKING

import renpy
from . import layered_images
from .script_index import get_index, normalize_path

if TYPE_CHECKING:
    from .core import DebuggerCore


def get_state(debugger: DebuggerCore) -> dict[str, Any]:
    node = debugger.current_node
    scene_lists = renpy.exports.scene_lists()
    images = []
    screens = {}

    for layer in scene_lists.layers:
        for tag in renpy.exports.get_showing_tags(layer, sort=True):
            displayable = scene_lists.get_displayable_by_tag(layer, tag)

            if isinstance(displayable, renpy.display.screen.ScreenDisplayable):
                name = displayable.screen_name[0]
                definition = get_definition(get_index().screens.get(name), "screen")
                screens.setdefault(name, {"name": name, "type": "screen", "layer": layer, "definition": definition})
            else:
                images.append(describe_image(tag, layer, displayable, debugger.show_statements.get((layer, tag))))

    return {
        "images": images,
        "screens": list(screens.values()),
        "audio": get_audio(),
        "current_label": get_index().get_label(node.filename, node.linenumber) if node else None,
        "current_line": node.linenumber if node else 0,
    }


def get_audio() -> dict[str, str]:
    """Return the names of the files that play, by channel."""
    playing = {i: renpy.audio.music.get_playing(i) for i in renpy.audio.audio.channels if isinstance(i, str)}
    return {channel: os.path.basename(file) for channel, file in playing.items() if file}


def get_definition(node: Any, kind: str) -> dict[str, Any] | None:
    if node is None:
        return None

    return {"file": normalize_path(node.filename), "line": node.linenumber, "type": kind}


def find_image_definition(tag: str, attributes: Any = ()) -> dict[str, Any] | None:
    return get_definition(get_index().find_image(tag, attributes), "definition")


def describe_image(tag: str, layer: str, displayable: Any, statement: dict[str, Any] | None) -> dict[str, Any]:
    attributes = renpy.exports.get_attributes(tag, layer) or ()

    info = {
        "tag": tag,
        "layer": layer,
        "attributes": list(attributes),
        "position": get_position(displayable),
        "definition": find_image_definition(tag, attributes),
    }

    if statement is not None:
        info["show_statement"] = {"file": statement["file"], "line": statement["line"]}
        info["statement_type"] = statement["statement_type"]

    found = layered_images.find_shown(tag, layer)

    if found is None:
        info["file"] = find_file(displayable)
    else:
        name, image, active = found
        parts = [describe_component(name, i, active) for i in image.layers if i.get_displayable(active) is not None]
        info.update(is_layered=True, components=parts)

    return info


def get_position(displayable: Any) -> dict[str, Any]:
    placement = displayable.get_placement()
    names = ("xpos", "ypos")
    return {name: float(i) for name, i in zip(names, placement) if isinstance(i, (int, float))}


def describe_component(image_name: tuple[str, ...], component: Any, active: set[str]) -> dict[str, Any]:
    """Describe a visible part of a layered image."""
    displayable = component.get_displayable(active)
    attribute = getattr(component, "attribute", None)
    group = getattr(component, "group", None)
    kind = {"ConditionGroup": "condition_group"}.get(type(component).__name__, type(component).__name__.lower())

    info = {
        "name": ":".join(i for i in (group, attribute) if i) or kind,
        "type": type(displayable).__name__,
        "file": find_file(displayable),
    }

    if attribute is not None:
        node = get_index().images.get(image_name)
        line = get_index().find_attribute_line(image_name, group, attribute)
        info.update(attribute=attribute, group=group)
        info["definition"] = line and {"file": normalize_path(node.filename), "line": line, "type": "attribute"}

    return info


def find_file(displayable: Any) -> str | None:
    """Return the path of a displayable's first image file."""
    files = []

    def visit(i):
        if isinstance(i, renpy.display.im.ImageBase):
            files.extend(i.predict_files())

    displayable.visit_all(visit)

    paths = (
        renpy.loader.transpath(prefix + i) for i in files for prefix in renpy.loader.get_prefixes(directory="images")
    )
    return next(filter(None, paths), None)
