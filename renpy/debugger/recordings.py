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


"""Stores recordings, and turns them into test cases."""

from __future__ import annotations

import io
import json
import operator
import os
import re
import shutil
import zipfile
from typing import Any

import renpy
from .formatting import get_statement_text
from .script_index import get_index

COMPARISONS = {
    "eq": operator.eq,
    "ne": operator.ne,
    "gt": operator.gt,
    "lt": operator.lt,
    "ge": operator.ge,
    "le": operator.le,
    "contains": operator.contains,
}

OPERATORS = {"eq": "==", "ne": "!=", "gt": ">", "lt": "<", "ge": ">=", "le": "<="}

Event = dict[str, Any]


def get_path(name: str, *parts: str) -> str:
    """Return a path in the folder of a recording."""
    for i in (name, *(part.partition(".")[0] for part in parts)):
        if not re.fullmatch(r"[\w-]+", i):
            raise ValueError(f"{i!r} can only have letters, digits, _ and -")

    return os.path.join(renpy.config.basedir, "recordings", name, *parts)


def exists(name: str) -> bool:
    return os.path.isfile(get_path(name, "recording.json"))


def write(recording: dict[str, Any]) -> None:
    with open(get_path(recording["name"], "recording.json"), "w", encoding="utf-8") as f:
        json.dump(recording, f, indent=2, ensure_ascii=False)


def read(name: str) -> dict[str, Any]:
    if not exists(name):
        raise ValueError(f"Recording not found: {name}")

    with open(get_path(name, "recording.json"), encoding="utf-8") as f:
        return json.load(f)


def delete(name: str) -> None:
    if not exists(name):
        raise ValueError(f"Recording not found: {name}")

    shutil.rmtree(get_path(name))


def list_all() -> list[dict[str, Any]]:
    """Describe the recordings, newest first."""
    folder = os.path.join(renpy.config.basedir, "recordings")
    names = os.listdir(folder) if os.path.isdir(folder) else []
    recordings = [read(i) for i in names if re.fullmatch(r"[\w-]+", i) and exists(i)]

    return [
        {
            "name": i["name"],
            "created": i["created"],
            "description": i["description"],
            "duration_ms": i["duration_ms"],
            "event_count": len(i["events"]),
            "assertion_count": count_assertions(i["events"]),
        }
        for i in sorted(recordings, key=lambda i: i["created"], reverse=True)
    ]


def count_assertions(events: list[Event]) -> int:
    return sum(i["type"] == "assertion" for i in events)


# The state that a recording starts from


def write_save(name: str) -> None:
    roots = renpy.game.log.freeze(None)

    with io.BytesIO() as f:
        renpy.loadsave.dump((roots, renpy.game.log), f)
        renpy.loadsave.SaveRecord(None, "", "{}", f.getvalue()).write_file(get_path(name, "start.save"))


def load_save(name: str) -> None:
    """Load the start of a recording. This doesn't return."""
    with zipfile.ZipFile(get_path(name, "start.save")) as f:
        data, signatures = f.read("log"), f.read("signatures").decode("utf-8")

    if not renpy.savetoken.check_load(data, signatures):
        raise ValueError("The recording comes from another computer, and wasn't trusted")

    roots, log = renpy.loadsave.loads(data)
    log.unfreeze(roots, label="_after_load")


# Events


def get_location() -> dict[str, Any]:
    """Return the game's position in a form that survives edits."""
    node = renpy.game.script.namemap.get(renpy.game.context().current)
    is_saying = renpy.exports.get_widget("say", "what") is not None

    return {
        "label": get_index().get_label(node.filename, node.linenumber) if node else None,
        "file": node.filename if node else None,
        "line": node.linenumber if node else 0,
        "statement": get_statement_text(node) if node else None,
        "dialogue": renpy.exports.last_say().what if is_saying else None,
    }


def is_at(event: Event, location: dict[str, Any]) -> bool:
    """Find out if an event was recorded at a location."""
    place = event["location"]

    if place["label"] != location["label"]:
        return False

    return place["statement"] == location["statement"] or (
        (place["file"], place["line"]) == (location["file"], location["line"])
    )


def describe(event: Event) -> str:
    name = event.get("text") or event.get("key") or event.get("variable") or event.get("name")
    return f"{event['type']} {name!r}" if name else event["type"]


def to_plain(value: Any) -> Any:
    """Convert a value to the types that JSON has."""

    def convert(i):
        if isinstance(i, (set, frozenset)):
            return sorted(i, key=repr)

        raise ValueError(f"{type(i).__name__} objects can't be compared")

    return json.loads(json.dumps(value, default=convert))


def get_variable(store: str, variable: str) -> Any:
    variables = renpy.python.store_dicts.get(store if store.split(".")[0] == "store" else "store." + store)

    if variables is None or variable not in variables:
        raise ValueError(f"Variable not found: {variable}")

    return variables[variable]


def check_assertion(event: Event) -> str | None:
    """Return what is wrong, if a variable has another value."""
    actual = get_variable(event["store"], event["variable"])
    comparison = event["comparison"]

    if comparison in ("eq", "ne"):
        actual = to_plain(actual)

    if COMPARISONS[comparison](actual, event["expected"]):
        return None

    return f"{event['variable']} is {actual!r}, expected {comparison} {event['expected']!r}"


# Test cases


def to_testcase(recording: dict[str, Any]) -> str:
    """Write a recording as a test case for `renpy.sh test`."""
    lines = [f"testcase {re.sub(r'[^a-zA-Z0-9_]', '_', recording['name'])}:"]

    if recording["description"]:
        lines.append(f"    description {json.dumps(recording['description'], ensure_ascii=False)}")

    if recording["start"] == "save" and recording["start_location"]["label"]:
        lines.append(f'    run Jump("{recording["start_location"]["label"]}")')

    reached = None
    is_on_button = False
    empty_place = (0, 0)

    for event in (*recording["events"], {"type": "end", "location": recording["end"]}):
        if event["type"] == "advance":
            empty_place = event.get("x", 0), event.get("y", 0)
            continue

        condition = get_condition(event)

        if condition is not None and condition != reached:
            # A button under the mouse keeps dialogue from advancing.
            if is_on_button:
                lines.append(f"    move pos {empty_place}")
                is_on_button = False

            lines.append(f"    advance until {condition}")
            reached = condition

        is_on_button |= event["type"] == "click"

        lines += [f"    {i}" for i in to_test_statements(event, recording["name"])]

    return "\n".join(lines) + "\n"


def quote(text: str) -> str:
    return json.dumps(text, ensure_ascii=False)


def get_condition(event: Event) -> str | None:
    """Return the condition that waits for an event's location."""
    if event["type"] == "choice":
        return quote(event["text"])

    if event["location"]["dialogue"]:
        return f"eval (renpy.last_say().what == {quote(event['location']['dialogue'])})"

    if event.get("screen"):
        return f"screen {quote(event['screen'])}"

    return None


def to_test_statements(event: Event, name: str) -> list[str]:
    kind = event["type"]

    if kind in ("choice", "click") and event["text"]:
        return [f"click {quote(event['text'])}"]

    if kind in ("click", "mouse"):
        if event.get("to"):
            return [f"drag pos ({event['x']}, {event['y']}) to pos ({event['to'][0]}, {event['to'][1]})"]

        return [f"click pos ({event['x']}, {event['y']})"]

    if kind == "input":
        return [f"type {quote(event['text'])}"]

    if kind == "key":
        return [f"keysym {quote(event['key'])}"]

    if kind == "assertion":
        store = event["store"].removeprefix("store").removeprefix(".")
        variable = f"{store}.{event['variable']}" if store else event["variable"]

        if event["comparison"] == "contains":
            return [f"assert eval ({event['expected']!r} in {variable})"]

        return [f"assert eval ({variable} {OPERATORS[event['comparison']]} {event['expected']!r})"]

    if kind == "screenshot":
        difference = min(event["threshold"] / 100, 0.999)
        return [f'screenshot "{name}/{event["name"]}.png" max_pixel_difference {difference}']

    return []
