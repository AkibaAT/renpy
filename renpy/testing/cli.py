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


"""The commands that test tools start a game with."""

from __future__ import annotations

import json
import sys
import urllib.error
import urllib.request
from typing import Any

import renpy


def register_commands() -> None:
    register = renpy.arguments.register_command

    register("autotest", autotest_command, uses_display=True)
    register("http_server", http_server_command, uses_display=True)
    register("inspect", inspect_command)
    register("save_state", save_state_command)
    register("load_state", load_state_command, uses_display=True)


def fail(message: str) -> None:
    """Quit with an error message."""
    print(message, file=sys.stderr)
    raise renpy.game.QuitException(status=1)


def write_output(text: str, filename: str | None) -> None:
    if filename is None:
        print(text)
        return

    with open(filename, "w", encoding="utf-8") as f:
        f.write(text + "\n")


def add_server_arguments(ap: renpy.arguments.ArgumentParser) -> None:
    ap.add_argument("--host", default="localhost", help="The host of the API (default: localhost).")
    ap.add_argument("--port", type=int, default=8080, help="The port of the API (default: 8080).")


def start_http_server(args: Any) -> None:
    interface = renpy.testing.get_testing_interface()

    if interface.is_http_server_running():
        return

    if not interface.start_http_server(args.host, args.port):
        fail("The game can't start without its API server.")

    print(f"See {interface.get_http_server_url()}/docs for the API.")


def http_server_command() -> bool:
    """Run the game with the HTTP API."""
    ap = renpy.arguments.ArgumentParser(description="Runs the game with an HTTP API.")
    add_server_arguments(ap)
    ap.add_argument("--headless", action="store_true", help="Run without a window or sound.")
    args = ap.parse_args()

    if args.headless:
        renpy.testing.headless.enable_headless()

    start_http_server(args)
    return True


def autotest_command() -> bool:
    """Play the game or run a test script, then quit."""
    from .autotest import AutoTest

    ap = renpy.arguments.ArgumentParser(description="Plays the game or runs a test script, then quits.")
    add_server_arguments(ap)
    ap.add_argument("--headless", action="store_true", help="Run without a window or sound.")
    ap.add_argument("--http-server", action="store_true", help="Start the HTTP API.")
    ap.add_argument("--auto-advance", action="store_true", help="Advance dialogue and pick the first choices.")
    ap.add_argument("--steps", type=int, default=100, help="The most steps to advance (default: 100).")
    ap.add_argument("--delay", type=float, default=0.1, help="The seconds between steps (default: 0.1).")
    ap.add_argument("--script", help="A Python script that tests the game.")
    ap.add_argument("--output", help="The file to write the results to.")
    ap.add_argument("--format", choices=["json", "text"], default="json", help="The format of the results.")
    args = ap.parse_args()

    if args.headless:
        renpy.testing.headless.enable_headless()

    if args.http_server:
        start_http_server(args)

    if "_autotest" not in renpy.session:
        renpy.session["_autotest"] = AutoTest(args)

    renpy.session["_autotest"].start()
    return True


def send_request(args: Any, path: str, body: dict[str, Any] | None = None) -> Any:
    """Ask the game that runs with an HTTP API."""
    url = f"http://{args.host}:{args.port}{path}"
    data = None if body is None else json.dumps(body).encode()

    try:
        with urllib.request.urlopen(url, data, timeout=30) as f:
            return json.load(f)
    except urllib.error.HTTPError as e:
        fail(json.load(e)["error"])
    except OSError as e:
        fail(f"No game with an API answers at {url}: {e}")


def inspect_command() -> bool:
    """Show the state of a game running with the API."""
    ap = renpy.arguments.ArgumentParser(description="Shows the state of a game that runs with an HTTP API.")
    add_server_arguments(ap)
    ap.add_argument("--variables", action="store_true", help="Show the variables.")
    ap.add_argument("--scene", action="store_true", help="Show the scene and screens.")
    ap.add_argument("--dialogue", action="store_true", help="Show the dialogue.")
    ap.add_argument("--all", action="store_true", help="Show everything.")
    ap.add_argument("--output", help="The file to write to.")
    ap.add_argument("--format", choices=["json", "text"], default="json", help="The output format.")
    args = ap.parse_args()

    state = send_request(args, "/api/state")

    if not args.all:
        parts = {"variables": args.variables, "scene_info": args.scene, "dialogue_info": args.dialogue}
        names = [name for name, wanted in parts.items() if wanted] or ["label", "choices"]
        state = {name: state[name] for name in names}

    write_output(json.dumps(state, indent=2) if args.format == "json" else format_state(state), args.output)
    return False


def save_state_command() -> bool:
    """Save a game that runs with the API."""
    ap = renpy.arguments.ArgumentParser(description="Saves a game that runs with an HTTP API.")
    add_server_arguments(ap)
    ap.add_argument("slot", help="The slot to save to.")
    ap.add_argument("--export", action="store_true", help="Also write the variables to a JSON file.")
    ap.add_argument("--output", help="The JSON file (default: named after the slot).")
    args = ap.parse_args()

    slot = send_request(args, "/api/save", {"slot": args.slot})["slot"]
    print(f"Saved to slot: {slot}")

    if args.export:
        filename = args.output or args.slot + ".json"
        write_output(json.dumps(send_request(args, "/api/export"), indent=2), filename)
        print(f"Exported to: {filename}")

    return False


def load_state_command() -> bool:
    """Run the game from a save."""
    ap = renpy.arguments.ArgumentParser(description="Runs the game from a save.")
    ap.add_argument("slot", help="The slot to load.")
    ap.add_argument("--import", dest="import_file", help="A JSON file from save_state with variables to set.")
    args = ap.parse_args()

    # Commands also run when the game restarts.
    if "_loaded_state" in renpy.session:
        return True

    renpy.session["_loaded_state"] = args.slot

    if not renpy.loadsave.can_load(args.slot):
        fail(f"Slot {args.slot} doesn't exist.")

    renpy.config.auto_load = args.slot

    if args.import_file:
        with open(args.import_file, encoding="utf-8") as f:
            state = json.load(f)

        def import_state():
            renpy.config.after_load_callbacks.remove(import_state)
            renpy.testing.get_testing_interface().import_state(state)

        renpy.config.after_load_callbacks.append(import_state)

    return True


def format_state(state: dict[str, Any]) -> str:
    lines = []

    if "label" in state:
        lines += [f"Label: {state['label']}"]

    if "dialogue_info" in state:
        dialogue = state["dialogue_info"]
        lines += [f"Statement: {dialogue['current_statement']}"]
        lines += [f"Dialogue: {dialogue['who'] or 'narrator'}: {dialogue['what']}"] if dialogue["what"] else []

    if "scene_info" in state:
        scene = state["scene_info"]
        lines += ["Screens: " + ", ".join(scene["active_screens"])]
        lines += ["Images: " + ", ".join(" ".join(i["name"]) for i in scene["shown_images"])]

    if "choices" in state:
        lines += ["Choices:"] + [f"  {i['index']}: {i['label']}" for i in state["choices"]]

    if "variables" in state:
        lines += ["Variables:"] + [f"  {name} = {value!r}" for name, value in state["variables"].items()]

    return "\n".join(lines)
