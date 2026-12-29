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

from typing import TYPE_CHECKING

import renpy

if TYPE_CHECKING:
    from .core import DebuggerCore


def _unwrap_layered_image(image):
    """
    Returns `(layered_image, fixed_attributes)` if `image` is a `LayeredImage`
    or `LayeredImageProxy`, or None otherwise.
    """

    layered_cls = getattr(renpy.store, "LayeredImage", None)
    if layered_cls is None:
        return None

    proxy_cls = getattr(renpy.store, "LayeredImageProxy", None)
    fixed: list[str] = []
    seen: set[int] = set()

    while proxy_cls is not None and isinstance(image, proxy_cls):
        if id(image) in seen:
            return None
        seen.add(id(image))

        raw_name = getattr(image, "name", "")
        if isinstance(raw_name, str):
            try:
                resolved_name = renpy.exports.substitute(raw_name, translate=False) if "[" in raw_name else raw_name
            except renpy.game.CONTROL_EXCEPTIONS:
                raise
            except Exception:
                return None
            fixed.extend(resolved_name.split()[1:])

        try:
            image = image.image
        except renpy.game.CONTROL_EXCEPTIONS:
            raise
        except Exception:
            return None

    if isinstance(image, layered_cls):
        return image, tuple(fixed)

    return None


def get_images() -> dict[tuple[str, ...], tuple[object, tuple[str, ...]]]:
    """
    Returns registered layered images (including proxies), keyed by image name tuple.
    """

    images = {}

    for name, image in renpy.display.image.images.items():
        if not isinstance(name, tuple):
            continue

        resolved = _unwrap_layered_image(image)
        if resolved is not None:
            images[name] = resolved

    return images


def _shown_image_name(tag: str, layer: str) -> tuple[str, ...]:
    """
    Returns the shown image name tuple for `tag` on `layer`, preserving the base
    image name when shown with `as <tag>`.
    """

    scene_lists = renpy.exports.scene_lists()
    for sle in scene_lists.layers.get(layer, ()):
        if sle.tag == tag and sle.name:
            return tuple(sle.name)

    attributes = renpy.exports.get_attributes(tag, layer) or ()
    return (tag, *attributes)


def find_shown(tag: str, layer: str, images=None):
    """
    Returns `(base_name, layered_image, active_attributes)` for a shown tag, or None.
    """

    shown_name = _shown_image_name(tag, layer)
    if not shown_name:
        return None

    if images is None:
        images = get_images()

    shown_attrs = set(shown_name[1:])
    matches = {
        name: entry
        for name, entry in images.items()
        if name[0] == shown_name[0] and set(name[1:]) <= shown_attrs
    }

    if not matches:
        return None

    name = max(matches, key=len)
    image, fixed = matches[name]
    supplied = [*fixed, *(i for i in shown_name[1:] if i not in name[1:])]
    return name, image, get_active_attributes(image, supplied)


def get_active_attributes(image, attributes) -> set[str]:
    """
    Adds default attributes and applies `attribute_function`, matching display behavior.
    """

    active = set(attributes)
    banned = image.get_banned(active)
    active |= {i.attribute for i in image.attributes if i.default and i.attribute not in banned}

    if image.attribute_function:
        try:
            active = set(image.attribute_function(active))
        except renpy.game.CONTROL_EXCEPTIONS:
            raise
        except Exception:
            pass

    return active


def get_groups(image) -> dict[str, list[str]]:
    return {name: sorted(attributes) for name, attributes in image.group_to_attributes.items() if name}


def list_images():
    return [
        {
            "name": " ".join(name),
            "attributeCount": len({i.attribute for i in image.attributes}),
            "groupCount": len(get_groups(image)),
        }
        for name, (image, _fixed) in sorted(get_images().items())
    ]


def list_shown(images=None):
    if images is None:
        images = get_images()
    shown = []

    for layer in renpy.exports.scene_lists().layers:
        for tag in renpy.exports.get_showing_tags(layer, sort=True):
            found = find_shown(tag, layer, images=images)

            if found is None:
                continue

            name, _, active = found
            attrs = renpy.exports.get_attributes(tag, layer) or ()
            shown.append(
                {
                    "tag": tag,
                    "layer": layer,
                    "baseName": " ".join(name),
                    "fullName": " ".join((tag, *attrs)),
                    "activeAttributes": sorted(active),
                }
            )

    return shown


def get_details(name: str):
    """
    Describes a layered image's attributes, marking currently shown attributes active.
    """

    images = get_images()
    image_name = tuple(name.split())
    entry = images.get(image_name)

    if entry is None:
        raise ValueError(f"Layered image not found: {name}")

    image, _fixed = entry
    active: set[str] = set()

    for i in list_shown(images=images):
        if i["baseName"] == name:
            active.update(i["activeAttributes"])

    attributes = {i.attribute: i for i in image.attributes}

    return {
        "name": name,
        "attributes": [
            {
                "name": i.attribute,
                "group": i.group,
                "isActive": i.attribute in active,
                "isDefault": bool(i.default),
            }
            for i in attributes.values()
        ],
    }


def _require_unpaused(debugger: "DebuggerCore", action: str) -> None:
    from .core import DebuggerState

    if debugger.state == DebuggerState.PAUSED:
        raise ValueError(f"Cannot {action} while the game is paused")


def set_attribute(debugger: "DebuggerCore", tag: str, attribute: str, enabled: bool) -> None:
    """
    Adds or removes an attribute of a shown layered image.
    """

    _require_unpaused(debugger, "modify layered image attributes")

    images = get_images()
    targets = [
        (layer, found)
        for layer in renpy.exports.scene_lists().layers
        if renpy.exports.showing(tag, layer) and (found := find_shown(tag, layer, images=images)) is not None
    ]

    if not targets:
        raise ValueError(f"No layered image with the tag {tag} is shown")

    token = attribute if enabled else "-" + attribute

    for layer, (base_name, _image, _active) in targets:
        if base_name[0] != tag:
            renpy.exports.show((base_name[0], token), tag=tag, layer=layer)
        else:
            renpy.exports.show((tag, token), layer=layer)

        shown = find_shown(tag, layer, images=images)
        if shown is None:
            raise ValueError(f"Layered image {tag} is no longer shown on layer {layer}.")

        if (attribute in shown[2]) != enabled:
            if enabled:
                raise ValueError(f"{attribute} could not be enabled on {tag}.")
            raise ValueError(f"{attribute} is on by default. Pick another attribute of its group instead.")

    renpy.exports.restart_interaction()


def preview(debugger: "DebuggerCore", name: str, attributes: list[str]) -> None:
    """
    Shows a layered image with the selected attributes.
    """

    _require_unpaused(debugger, "preview layered images")

    image_name = tuple(name.split())

    if image_name not in get_images():
        raise ValueError(f"Layered image not found: {name}")

    renpy.exports.show((*image_name, *attributes))
    renpy.exports.restart_interaction()
