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


"""Inspects and changes layered images."""

from __future__ import annotations

from typing import Any

import renpy
from .script_index import get_index, normalize_path


def get_images() -> dict[tuple[str, ...], Any]:
    """Return the layered images of the game by name."""
    images = {}

    for name, image in renpy.display.image.images.items():
        if isinstance(image, renpy.store.LayeredImageProxy):
            image = image.image

        if isinstance(image, renpy.store.LayeredImage):
            images[name] = image

    return images


def find_shown(tag: str, layer: str) -> tuple[tuple[str, ...], Any, set[str]] | None:
    """Return a tag's name, layered image and active attributes."""
    attributes = renpy.exports.get_attributes(tag, layer) or ()
    images = {name: i for name, i in get_images().items() if name[0] == tag and set(name[1:]) <= set(attributes)}

    if not images:
        return None

    name = max(images, key=len)
    image = images[name]
    return name, image, get_active_attributes(image, [i for i in attributes if i not in name])


def get_active_attributes(image: Any, attributes: Any) -> set[str]:
    """Add the default attributes, as drawing the image does."""
    active = set(attributes)
    banned = image.get_banned(active)
    active |= {i.attribute for i in image.attributes if i.default and i.attribute not in banned}

    if image.attribute_function:
        active = set(image.attribute_function(active))

    return active


def list_images() -> list[dict[str, Any]]:
    return [
        {
            "name": " ".join(name),
            "imageName": list(name),
            "attributeCount": len({i.attribute for i in image.attributes}),
            "groupCount": len(get_groups(image)),
        }
        for name, image in sorted(get_images().items())
    ]


def get_groups(image: Any) -> dict[str, list[str]]:
    return {name: sorted(attributes) for name, attributes in image.group_to_attributes.items() if name}


def list_shown() -> list[dict[str, Any]]:
    shown = []

    for layer in renpy.exports.scene_lists().layers:
        for tag in renpy.exports.get_showing_tags(layer, sort=True):
            found = find_shown(tag, layer)

            if found is None:
                continue

            name, _, active = found
            shown.append({
                "tag": tag,
                "layer": layer,
                "baseName": " ".join(name),
                "fullName": " ".join((tag, *renpy.exports.get_attributes(tag, layer))),
                "activeAttributes": sorted(active),
            })

    return shown


def get_details(name: str) -> dict[str, Any]:
    """Describe a layered image, with the shown attributes as active."""
    image_name = tuple(name.split())
    image = get_images().get(image_name)

    if image is None:
        raise ValueError(f"Layered image not found: {name}")

    active: set[str] = set()

    for i in list_shown():
        if i["baseName"] == name:
            active.update(i["activeAttributes"])

    node = get_index().images.get(image_name)
    attributes = {i.attribute: i for i in image.attributes}

    return {
        "name": name,
        "imageName": list(image_name),
        "attributes": [
            {
                "name": i.attribute,
                "group": i.group,
                "isActive": i.attribute in active,
                "isDefault": bool(i.default),
                "conflictsWith": sorted(image.get_banned({i.attribute})),
            }
            for i in attributes.values()
        ],
        "groups": get_groups(image),
        "layers": [
            {
                "name": getattr(i, "attribute", None),
                "layerType": type(i).__name__,
                "isVisible": i.get_displayable(active) is not None,
            }
            for i in image.layers
        ],
        "currentAttributes": sorted(active),
        "definitionFile": normalize_path(node.filename) if node else None,
        "definitionLine": node.linenumber if node else None,
    }


def set_attribute(tag: str, attribute: str, enabled: bool) -> None:
    """Add or remove an attribute of a shown image."""
    layers = [i for i in renpy.exports.scene_lists().layers if renpy.exports.showing(tag, i) and find_shown(tag, i)]

    if not layers:
        raise ValueError(f"No layered image with the tag {tag} is shown")

    for layer in layers:
        renpy.exports.show((tag, attribute if enabled else "-" + attribute), layer=layer)

        if (attribute in find_shown(tag, layer)[2]) != enabled:
            raise ValueError(f"{attribute} is on by default. Pick another attribute of its group instead.")

    renpy.exports.restart_interaction()


def preview(name: str, attributes: list[str]) -> None:
    """Show a layered image with some attributes."""
    image_name = tuple(name.split())

    if image_name not in get_images():
        raise ValueError(f"Layered image not found: {name}")

    renpy.exports.show((*image_name, *attributes))
    renpy.exports.restart_interaction()
