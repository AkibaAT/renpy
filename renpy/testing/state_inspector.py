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


"""Describes the state of a running game."""

from __future__ import annotations

from types import ModuleType
from typing import Any

import renpy
from renpy import remote

TRANSFORM_PROPERTIES = [
    "xpos",
    "ypos",
    "xalign",
    "yalign",
    "xanchor",
    "yanchor",
    "width",
    "height",
    "xsize",
    "ysize",
    "zoom",
    "alpha",
    "rotate",
    "xoffset",
    "yoffset",
]

CHILD_PROPERTIES = ["xpos", "ypos", "xalign", "yalign", "zoom", "alpha", "rotate"]


def get_full_state() -> dict[str, Any]:
    return {
        "label": get_current_label(),
        "variables": get_variables(),
        "scene_info": get_scene_info(),
        "dialogue_info": get_dialogue_info(),
        "choices": get_choices(),
        "context_info": get_context_info(),
        "rollback_info": get_rollback_info(),
    }


def get_current_node() -> Any:
    if not renpy.game.contexts:
        return None

    return renpy.game.script.namemap.get(renpy.game.context().current)


def get_current_label() -> str | None:
    """Return the label that the current statement belongs to."""
    from renpy.debugger.script_index import get_index

    node = get_current_node()
    return node and get_index().get_label(node.filename, node.linenumber)


def is_variable(name: str, value: Any) -> bool:
    """Tell the game's data from code and engine objects."""
    if name.startswith("_") or callable(value) or getattr(renpy.defaultstore, name, None) is value is not None:
        return False

    engine_types = (
        ModuleType,
        renpy.python.StoreModule,
        renpy.persistent.Persistent,
        renpy.style.StyleManager,
        type(renpy.store.config),
    )

    return not isinstance(value, engine_types)


def get_variables() -> dict[str, Any]:
    variables = {k: v for k, v in renpy.python.store_dicts["store"].items() if is_variable(k, v)}
    variables["preferences"] = {k: v for k, v in vars(renpy.game.preferences).items() if not k.startswith("_")}
    return variables


def get_scene_info() -> dict[str, Any]:
    layers = renpy.exports.scene_lists().layers
    screens = remote.get_screens()
    director = renpy.store.director

    return {
        "shown_images": get_shown_images(),
        "active_screens": list(dict.fromkeys(i.screen_name[0] for _, i in screens)),
        "scene_lists": {k: len(v) for k, v in layers.items()},
        "audio_info": get_audio_info(),
        "debug_info": [],
        "available_tags": [i for i in renpy.exports.get_available_image_tags() if not i.startswith("_")],
        "showing_tags": list(renpy.exports.get_showing_tags(sort=True)),
        "available_transforms": list(director.transforms),
        "audio_channels": list(director.audio_channels),
        "audio_files": dict(director.audio_files),
        "transitions": list(director.transitions),
        "detailed_screens": [get_screen_details(i, layer, d) for i, (layer, d) in enumerate(screens)],
    }


def get_shown_images() -> list[dict[str, Any]]:
    images = []

    for layer, entries in renpy.exports.scene_lists().layers.items():
        for entry in entries:
            displayable = entry.displayable

            if entry.tag is None or isinstance(displayable, renpy.display.screen.ScreenDisplayable):
                continue

            image = {"tag": entry.tag, "name": entry.name, "layer": layer, "zorder": entry.zorder}
            child = getattr(displayable, "child", None)
            transform = get_transform(displayable)

            if getattr(child, "name", None):
                image["image_name"] = str(child.name)

            for name in CHILD_PROPERTIES:
                value = getattr(child, name, None)

                if value is not None:
                    transform["child_" + name] = value

            if transform:
                image["transform"] = transform

            images.append(image)

    return images


def get_transform(displayable: Any) -> dict[str, Any]:
    values = {i: getattr(displayable, i, None) for i in TRANSFORM_PROPERTIES}
    return {k: v for k, v in values.items() if v is not None}


def get_screen_details(index: int, layer: str, screen: Any) -> dict[str, Any]:
    details = {
        "screen_name": screen.screen_name[0],
        "layer": layer,
        "index": index,
        "type": type(screen).__name__,
        "transform": get_transform(screen),
        "visual_elements": [],
    }

    if screen.child is not None:
        details["content_type"] = type(screen.child).__name__
        elements = [get_element(i, d) for i, d in enumerate(screen.child.visit())]
        details["visual_elements"] = [i for i in elements if i is not None]

    return details


def get_element(index: int, displayable: Any) -> dict[str, Any] | None:
    """Describe a part of a screen, unless it shows nothing."""
    if displayable is None:
        return None

    element = {"index": index, "type": type(displayable).__name__}

    if isinstance(displayable, renpy.text.text.Text):
        element["text"] = remote.get_text(displayable)[:100]

    for name in ("filename", "name", "image"):
        value = getattr(displayable, name, None)

        if value:
            element[name] = str(value)

    if displayable.style.background:
        element["style_background"] = str(displayable.style.background)

    if len(element) == 2:
        return None

    transform = get_transform(displayable)

    if transform:
        element["transform"] = transform

    return element


def get_audio_info() -> dict[str, Any]:
    def get_playing(channel):
        filename = renpy.audio.music.get_playing(channel=channel)
        return {"filename": filename, "channel": channel} if filename else None

    sound = get_playing("sound")
    return {"music": get_playing("music"), "sound": [sound] if sound else [], "voice": get_playing("voice")}


def get_image_attributes(tag: str) -> list[str]:
    return list(renpy.exports.get_ordered_image_attributes(tag, sort=str))


def get_behind_tags(exclude_tag: str | None = None) -> list[str]:
    return [i for i in renpy.exports.get_showing_tags(sort=True) if i not in ("bg", exclude_tag)]


def get_dialogue_info() -> dict[str, Any]:
    from renpy.debugger.formatting import get_statement_text

    info = dict.fromkeys(["current_statement", "statement_type", "who", "what", "filename", "linenumber"])
    node = get_current_node()

    if node is not None:
        info["current_statement"] = get_statement_text(node)
        info["statement_type"] = type(node).__name__
        info["filename"] = node.filename
        info["linenumber"] = node.linenumber

    last_say = renpy.exports.last_say()

    if last_say.what:
        info["who"] = str(last_say.who) if last_say.who else None
        info["what"] = last_say.what

    return info


def get_choices() -> list[dict[str, Any]]:
    """Describe the choices of the menu that is shown."""
    return [
        {
            "label": entry.caption,
            "action": str(entry.action),
            "screen": screen.screen_name[0],
            "layer": layer,
            "type": type(entry).__name__,
            "action_attr": "action",
            "enabled": bool(renpy.display.behavior.is_sensitive(entry.action)),
            "index": i,
        }
        for i, (layer, screen, entry) in enumerate(remote.get_choices())
    ]


def get_interactables() -> list[dict[str, Any]]:
    """Describe everything on the screen that can be focused."""
    interactables = []

    for i, focus in enumerate(renpy.display.focus.focus_list):
        widget = focus.widget
        info = {
            "index": i,
            "type": type(widget).__name__,
            "focusable": True,
            "bounds": {"x": focus.x, "y": focus.y, "w": focus.w, "h": focus.h},
            "screen": focus.screen.screen_name[0] if focus.screen else None,
        }

        text = remote.get_text(widget)

        if text:
            info["text"] = text

        for name in ("clicked", "action", "hovered"):
            action = getattr(widget, name, None)

            if action:
                info[name] = str(action)
                info["enabled"] = bool(renpy.display.behavior.is_sensitive(action))
                break

        interactables.append(info)

    return interactables


def get_context_info() -> dict[str, Any]:
    contexts = renpy.game.contexts
    context = contexts[-1] if contexts else None

    return {
        "context_depth": len(contexts),
        "call_stack": [str(i) for i in context.call_location_stack] if context else [],
        "return_stack": [str(i) for i in context.return_stack] if context else [],
        "abnormal": bool(context and context.abnormal),
        "interacting": bool(context and context.interacting),
    }


def get_rollback_info() -> dict[str, Any]:
    entries = renpy.game.log.log

    return {
        "can_rollback": bool(renpy.exports.can_rollback()),
        "rollback_length": len(entries),
        "current_checkpoint": sum(1 for i in entries if i.checkpoint),
    }
