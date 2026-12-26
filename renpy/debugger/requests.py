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


"""The requests that the views of an editor use."""

from __future__ import annotations

from typing import Any, Callable, NamedTuple, TYPE_CHECKING

from renpy import remote
from . import layered_images, persistent_data, rollback_history, saves, scene

if TYPE_CHECKING:
    from .core import DebuggerCore

Arguments = dict[str, Any]


class Request(NamedTuple):
    function: Callable[[DebuggerCore, Arguments], Any]
    on_main_thread: bool


REQUESTS: dict[str, Request] = {}


def request(name: str, on_main_thread: bool = True) -> Callable:
    def decorate(function):
        REQUESTS[name] = Request(function, on_main_thread)
        return function

    return decorate


def handle(debugger: DebuggerCore, name: str, arguments: Arguments) -> dict[str, Any]:
    """Answer a request. An exception is the error message."""
    function, on_main_thread = REQUESTS[name]

    if on_main_thread:
        response = remote.run(lambda: function(debugger, arguments))
    else:
        response = function(debugger, arguments)

    return {"success": True} if response is None else response


def need(arguments: Arguments, name: str) -> Any:
    """Return an argument that can't be missing."""
    value = arguments.get(name)

    if value is None or value == "":
        raise ValueError(f"Missing argument: {name}")

    return value


def count(name: str, items: list[Any]) -> dict[str, Any]:
    return {name: items, "count": len(items)}


@request("getSceneState")
def get_scene_state(debugger, arguments):
    return scene.get_state(debugger)


@request("getRollbackHistory")
def get_rollback_history(debugger, arguments):
    return count("checkpoints", rollback_history.get_history(arguments.get("includeNonCheckpoints", False)))


@request("gotoCheckpoint")
def go_to_checkpoint(debugger, arguments):
    rollback_history.go_to(debugger, need(arguments, "index"))


@request("findVariableChanges")
def find_variable_changes(debugger, arguments):
    name = need(arguments, "variableName")
    return count("changes", rollback_history.find_changes(name, arguments.get("storeName", "store")))


@request("getLayeredImages")
def get_layered_images(debugger, arguments):
    return count("images", layered_images.list_images())


@request("getShownLayeredImages")
def get_shown_layered_images(debugger, arguments):
    return count("images", layered_images.list_shown())


@request("getLayeredImageDetails")
def get_layered_image_details(debugger, arguments):
    return layered_images.get_details(need(arguments, "imageName"))


@request("setLayeredImageAttribute")
def set_layered_image_attribute(debugger, arguments):
    tag, attribute = need(arguments, "imageTag"), need(arguments, "attribute")
    layered_images.set_attribute(tag, attribute, arguments.get("enabled", True))


@request("previewLayeredImage")
def preview_layered_image(debugger, arguments):
    layered_images.preview(need(arguments, "imageName"), arguments.get("attributes", []))


@request("listSaves", on_main_thread=False)
def list_saves(debugger, arguments):
    return count("saves", saves.list_saves())


@request("getSaveDetails")
def get_save_details(debugger, arguments):
    return saves.get_details(need(arguments, "slotName"))


@request("compareSaves")
def compare_saves(debugger, arguments):
    return saves.compare(need(arguments, "slotA"), need(arguments, "slotB"))


@request("getPersistentData")
def get_persistent_data(debugger, arguments):
    return persistent_data.get_data()


@request("setPersistent")
def set_persistent(debugger, arguments):
    value = arguments.get("value", "")
    persistent_data.set_value(need(arguments, "name"), value, arguments.get("valueType", "string"))


@request("deletePersistent")
def delete_persistent(debugger, arguments):
    persistent_data.reset_value(need(arguments, "name"))
