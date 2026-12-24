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

import json
from typing import Any, Callable, NamedTuple, TYPE_CHECKING

from renpy import remote
from . import layered_images, persistent_data, recordings, rollback_history, saves, scene
from .player import Player
from .recorder import Recorder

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


@request("getImageDefinition")
def get_image_definition(debugger, arguments):
    return scene.find_image_definition(need(arguments, "tag")) or {"found": False}


@request("getRollbackHistory")
def get_rollback_history(debugger, arguments):
    return count("checkpoints", rollback_history.get_history(arguments.get("includeNonCheckpoints", False)))


@request("getCheckpointDetails")
def get_checkpoint_details(debugger, arguments):
    return rollback_history.get_details(need(arguments, "index"))


@request("gotoCheckpoint")
def go_to_checkpoint(debugger, arguments):
    rollback_history.go_to(debugger, need(arguments, "index"))


@request("findVariableChanges")
def find_variable_changes(debugger, arguments):
    name = need(arguments, "variableName")
    return count("changes", rollback_history.find_changes(name, arguments.get("storeName", "store")))


@request("compareCheckpoints")
def compare_checkpoints(debugger, arguments):
    return rollback_history.compare(need(arguments, "indexA"), need(arguments, "indexB"))


@request("getExecutionPath")
def get_execution_path(debugger, arguments):
    return count("path", rollback_history.get_path())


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


@request("savePersistent")
def save_persistent(debugger, arguments):
    persistent_data.save()


# Recordings


def get_recorder(debugger):
    if debugger.recorder is None:
        raise ValueError("Nothing is being recorded")

    return debugger.recorder


def check_idle(debugger):
    if debugger.recorder is not None:
        raise ValueError("Stop the recording first")

    if debugger.player is not None and debugger.player.is_playing:
        raise ValueError("Stop the playback first")


@request("startRecording", on_main_thread=False)
def start_recording(debugger, arguments):
    check_idle(debugger)
    name = need(arguments, "name")
    tracked = arguments.get("trackVariables") or []
    recorder = Recorder(debugger, name, arguments.get("description", ""), tracked)
    remote.run(recorder.start, interacting=True)
    debugger.recorder = recorder
    return {"success": True, "name": name}


@request("stopRecording")
def stop_recording(debugger, arguments):
    recorder = get_recorder(debugger)
    is_saved = arguments.get("save", True)
    debugger.stop_recording(is_saved)
    recording = recorder.recording

    return {
        "success": True,
        "name": recorder.name,
        "eventCount": len(recorder.events),
        "assertionCount": recordings.count_assertions(recorder.events),
        "durationMs": recording["duration_ms"],
        "labelsVisited": recording["labels"],
        "statementsExecuted": recording["statements"],
        "saved": is_saved,
    }


@request("getRecordingStatus")
def get_recording_status(debugger, arguments):
    recorder = debugger.recorder

    if recorder is None:
        return {"isRecording": False}

    return {
        "isRecording": True,
        "name": recorder.name,
        "eventCount": len(recorder.events),
        "assertionCount": recordings.count_assertions(recorder.events),
    }


@request("captureScreenshot")
def capture_screenshot(debugger, arguments):
    threshold = arguments.get("threshold", 1.0)
    name = get_recorder(debugger).add_screenshot(arguments.get("name"), threshold)
    return {"success": True, "name": name, "threshold": threshold}


@request("addAssertion")
def add_assertion(debugger, arguments):
    expected = [arguments["expected"]] if arguments.get("expected") is not None else []
    names = arguments.get("store", "store"), need(arguments, "variable"), arguments.get("comparison", "eq")
    get_recorder(debugger).add_assertion(*names, *expected)


@request("listRecordings", on_main_thread=False)
def list_recordings(debugger, arguments):
    return count("recordings", recordings.list_all())


@request("deleteRecording", on_main_thread=False)
def delete_recording(debugger, arguments):
    recordings.delete(need(arguments, "name"))


@request("exportRecording", on_main_thread=False)
def export_recording(debugger, arguments):
    recording = recordings.read(need(arguments, "name"))
    kind = arguments.get("format", "renpy_test")

    if kind == "json":
        content = json.dumps(recording, indent=2, ensure_ascii=False)
    elif kind == "renpy_test":
        content = recordings.to_testcase(recording)
    else:
        raise ValueError(f"Unknown format: {kind}")

    return {"format": kind, "content": content}


@request("playRecording", on_main_thread=False)
def play_recording(debugger, arguments):
    check_idle(debugger)
    mode = arguments.get("mode", "verify")

    if mode not in ("verify", "fast", "realtime"):
        raise ValueError(f"Unknown mode: {mode}")

    recording = recordings.read(need(arguments, "name"))
    debugger.player = Player(debugger, recording, mode)
    debugger.player.start()
    return {"success": True, "name": recording["name"], "eventCount": len(recording["events"]), "mode": mode}


@request("stopPlayback", on_main_thread=False)
def stop_playback(debugger, arguments):
    if debugger.player is None:
        raise ValueError("Nothing was played")

    debugger.player.has_stopped = True

    return {
        "success": debugger.player.success,
        "assertions_passed": debugger.player.passed["assertion"],
        "assertions_failed": debugger.player.failed["assertion"],
        "screenshots_passed": debugger.player.passed["screenshot"],
        "screenshots_failed": debugger.player.failed["screenshot"],
        "failures": debugger.player.failures,
    }


@request("getPlaybackStatus", on_main_thread=False)
def get_playback_status(debugger, arguments):
    player = debugger.player

    if player is None:
        return {"isPlaying": False}

    return {
        "isPlaying": player.is_playing,
        "name": player.name,
        "eventsPlayed": min(player.index, len(player.events) - 1),
        "eventsTotal": len(player.events) - 1,
        "assertionsPassed": player.passed["assertion"],
        "assertionsFailed": player.failed["assertion"],
        "screenshotsPassed": player.passed["screenshot"],
        "screenshotsFailed": player.failed["screenshot"],
        "failures": player.failures,
    }
