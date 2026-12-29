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

import os
import re
from typing import TYPE_CHECKING

import renpy

from . import layered_images
from .script_index import get_index, normalize_path

if TYPE_CHECKING:
    from .core import DebuggerCore


def get_state(debugger: "DebuggerCore"):
    node = debugger.current_node or debugger._get_context_node()
    scene_lists = renpy.exports.scene_lists()
    layered = layered_images.get_images()
    images = []
    screens = []

    for layer in scene_lists.layers:
        for tag in renpy.exports.get_showing_tags(layer, sort=True):
            displayable = scene_lists.get_displayable_by_tag(layer, tag)
            if displayable is None:
                continue

            base = displayable
            while isinstance(base, renpy.display.transform.Transform):
                base = base.child

            if isinstance(base, renpy.display.screen.ScreenDisplayable):
                name = " ".join(base.screen_name)
                loc = base._location or getattr(base.screen, "location", None)
                definition = (
                    {"file": normalize_path(loc[0]), "line": loc[1], "type": "screen"}
                    if isinstance(loc, tuple) and len(loc) >= 2 and loc[0]
                    else None
                )
                screens.append({"name": name, "type": "screen", "layer": layer, "definition": definition})
            else:
                images.append(describe_image(tag, layer, displayable, layered=layered))

    is_game_file = bool(node and debugger._is_game_file(node.filename))
    return {
        "images": images,
        "screens": screens,
        "audio": get_audio(),
        "currentLabel": get_index().get_label(node.filename, node.linenumber) if node and is_game_file else None,
        "currentFile": normalize_path(node.filename) if node and is_game_file else None,
        "currentLine": node.linenumber if node and is_game_file else 0,
    }


def get_audio() -> dict[str, str]:
    """
    Returns the names of the files that play, by channel.
    """

    playing = {i: renpy.audio.music.get_playing(i) for i in renpy.audio.audio.channels if isinstance(i, str)}
    return {
        channel: os.path.basename(re.sub(r"^<[^>]*>\s*", "", file))
        for channel, file in playing.items()
        if file
    }


def get_definition(node, kind: str):
    if node is None:
        return None

    return {"file": normalize_path(node.filename), "line": node.linenumber, "type": kind}


def find_image_definition(tag: str, attributes=()):
    return get_definition(get_index().find_image(tag, attributes), "definition")


def describe_image(tag: str, layer: str, displayable, layered=None):
    attributes = renpy.exports.get_attributes(tag, layer) or ()

    info = {
        "tag": tag,
        "layer": layer,
        "attributes": list(attributes),
        "position": get_position(displayable),
        "definition": find_image_definition(tag, attributes),
    }

    found = layered_images.find_shown(tag, layer, images=layered)
    if found is None:
        info["file"] = find_file(displayable)
    else:
        _name, image, active = found
        info["isLayered"] = True
        info["components"] = describe_components(image, active)

    return info


def describe_components(image, active: set[str]) -> list[dict]:
    """
    Describes visible layers of a shown layered image without scraping script source.
    """

    components = []
    for component in image.layers:
        try:
            displayable = component.get_displayable(active)
        except renpy.game.CONTROL_EXCEPTIONS:
            raise
        except Exception:
            continue

        if displayable is None:
            continue

        attribute = getattr(component, "attribute", None)
        group = getattr(component, "group", None)
        type_name = type(component).__name__
        kind = "condition_group" if type_name == "ConditionGroup" else type_name.lower()

        entry = {
            "name": ":".join(i for i in (group, attribute) if i) or kind,
            "type": type(displayable).__name__,
            "file": find_file(displayable),
        }
        if attribute is not None:
            entry["attribute"] = attribute
            if group is not None:
                entry["group"] = group
        components.append(entry)

    return components


def get_position(displayable):
    try:
        placement = displayable.get_placement()
    except renpy.game.CONTROL_EXCEPTIONS:
        raise
    except Exception:
        return {}

    result = {}
    for name, value in (("xpos", placement[0]), ("ypos", placement[1])):
        if value is None:
            continue
        if isinstance(value, renpy.display.position.position):
            result[name] = {"absolute": float(value.absolute), "relative": float(value.relative)}
        elif isinstance(value, renpy.display.position.absolute):
            result[name] = {"absolute": float(value), "relative": 0.0}
        elif isinstance(value, (int, float)):
            result[name] = float(value)
    return result


def find_file(displayable) -> str | None:
    """
    Returns the path of a displayable's first image file.
    """

    files = []

    def visit(i):
        if isinstance(i, renpy.display.im.ImageBase):
            files.extend(i.predict_files())

    try:
        displayable.visit_all(visit)
    except renpy.game.CONTROL_EXCEPTIONS:
        raise
    except Exception:
        return None

    paths = (
        renpy.loader.transpath(prefix + i) for i in files for prefix in renpy.loader.get_prefixes(directory="images")
    )
    return next(filter(None, paths), None)
