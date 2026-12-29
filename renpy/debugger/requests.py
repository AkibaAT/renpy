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

from collections.abc import Callable
from typing import TYPE_CHECKING, Any, NamedTuple

from . import image_preview, layered_images, remote, rollback_history, scene

if TYPE_CHECKING:
    from .core import DebuggerCore

type Arguments = dict[str, Any]
type RequestHandler = Callable[["DebuggerCore", Arguments], Any]


class Request(NamedTuple):
    function: RequestHandler
    on_main_thread: bool


REQUESTS: dict[str, Request] = {}


def request(name: str, on_main_thread: bool = True) -> Callable[[RequestHandler], RequestHandler]:
    def decorate(function):
        REQUESTS[name] = Request(function, on_main_thread)
        return function

    return decorate


def handle(debugger: "DebuggerCore", name: str, arguments: Arguments):
    """
    Answers a request. An exception is the error message.
    """

    function, on_main_thread = REQUESTS[name]

    if on_main_thread:
        response = remote.run(lambda: debugger.call_unstopped(lambda: function(debugger, arguments)))
    else:
        response = function(debugger, arguments)

    return {"success": True} if response is None or response is remote.CONTROL else response


def need(arguments: Arguments, name: str):
    """
    Returns an argument that can't be missing.
    """

    value = arguments.get(name)

    if value is None or value == "":
        raise ValueError(f"Missing argument: {name}")

    return value


def need_int(arguments: Arguments, name: str) -> int:
    value = need(arguments, name)
    if not isinstance(value, int) or isinstance(value, bool):
        raise TypeError(f"{name} must be an integer")
    return value


def optional_int(arguments: Arguments, name: str, default: int) -> int:
    value = arguments.get(name)
    if value is None:
        return default
    if not isinstance(value, int) or isinstance(value, bool):
        raise TypeError(f"{name} must be an integer")
    return value


def count(name: str, items):
    return {name: items, "count": len(items)}


@request("getSceneState")
def get_scene_state(debugger, _args):
    return scene.get_state(debugger)


@request("getRollbackHistory")
def get_rollback_history(_debugger, args):
    return count("checkpoints", rollback_history.get_history(bool(args.get("includeNonCheckpoints"))))


@request("gotoCheckpoint")
def go_to_checkpoint(debugger, args):
    rollback_history.go_to(debugger, need_int(args, "index"))


@request("findVariableChanges")
def find_variable_changes(_debugger, args):
    name = need(args, "variableName")
    return count("changes", rollback_history.find_changes(name, args.get("storeName") or "store"))


@request("followLine", on_main_thread=False)
def follow_line(debugger, args):
    file = need(args, "file")
    line = need_int(args, "line")
    variables = args.get("variables")

    if variables is not None and not isinstance(variables, dict):
        raise ValueError("variables must be an object")

    # Apply any pending edits first, then follow to the requested line.
    edit_result = remote.run(lambda: debugger.call_unstopped(debugger.apply_edits, file, line, variables))
    if edit_result is remote.CONTROL:
        return remote.CONTROL
    result = remote.run(lambda: debugger.call_unstopped(debugger.follow_line, file, line, variables))
    if result is remote.CONTROL:
        return remote.CONTROL
    return {"success": bool(result)}


@request("getLayeredImages")
def get_layered_images(_debugger, _args):
    return count("images", layered_images.list_images())


@request("getShownLayeredImages")
def get_shown_layered_images(_debugger, _args):
    return count("images", layered_images.list_shown())


@request("getLayeredImageDetails")
def get_layered_image_details(_debugger, args):
    return layered_images.get_details(need(args, "imageName"))


@request("setLayeredImageAttribute")
def set_layered_image_attribute(debugger, args):
    tag, attribute = need(args, "imageTag"), need(args, "attribute")
    enabled = args.get("enabled", True)
    if not isinstance(enabled, bool):
        raise TypeError("enabled must be a boolean")
    layered_images.set_attribute(debugger, tag, attribute, enabled)


@request("previewLayeredImage")
def preview_layered_image(debugger, args):
    attributes = args.get("attributes", [])
    if not isinstance(attributes, list) or not all(isinstance(i, str) for i in attributes):
        raise TypeError("attributes must be a list of strings")
    layered_images.preview(debugger, need(args, "imageName"), attributes)


@request("runToLine")
def run_to_line(debugger, args):
    source = args.get("source")
    if source is not None and not isinstance(source, dict):
        raise TypeError("source must be an object")
    path = (source or {}).get("path") or ""
    if not isinstance(path, str):
        raise TypeError("source.path must be a string")
    line = optional_int(args, "line", 0)

    result = debugger.run_to_line(path, line)
    if not result.get("success"):
        raise ValueError(result.get("message", "Failed to run to line"))


@request("jumpToLabel")
def jump_to_label(debugger, args):
    label = args.get("label", "")
    if not isinstance(label, str) or not label:
        raise ValueError("No label specified")
    if not debugger.jump_to_label(label):
        raise ValueError(f"Failed to jump to '{label}'")


@request("renderImagePreview")
def render_image_preview(debugger, args):
    from .core import DebuggerState

    if debugger.state == DebuggerState.PAUSED:
        raise ValueError("Cannot render image previews while the game is paused")
    return image_preview.render_preview(
        need(args, "imageName"),
        optional_int(args, "maxWidth", 480),
        optional_int(args, "maxHeight", 260),
    )
