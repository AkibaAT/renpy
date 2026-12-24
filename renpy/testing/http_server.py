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


"""Lets other programs inspect and control the game over HTTP."""

from __future__ import annotations

import ipaddress
import json
import threading
import time
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, TYPE_CHECKING
from urllib.parse import parse_qsl, urlparse

import renpy
from renpy import remote

if TYPE_CHECKING:
    from .interface import TestingInterface


class RequestError(Exception):
    """Raised when a request is wrong."""

    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code = code


@dataclass
class Endpoint:
    """A request, with JSON types and necessity of its parameters."""

    function: Callable[[TestingInterface, dict[str, Any]], Any]
    summary: str
    parameters: dict[str, tuple[str, bool]]


ENDPOINTS: dict[tuple[str, str], Endpoint] = {}


def endpoint(method: str, path: str, summary: str, **parameters: tuple[str, bool]) -> Callable:
    def decorate(function):
        ENDPOINTS[method, path] = Endpoint(function, summary, parameters)
        return function

    return decorate


@endpoint("GET", "/api/status", "Get server status and basic game information.")
def get_status(interface, arguments):
    try:
        label = interface.get_current_label()
    except remote.GameBusy:
        label = None

    return {
        "running": True,
        "interface_enabled": interface.is_enabled(),
        "current_label": label,
        "timestamp": time.time(),
    }


@endpoint("GET", "/api/state", "Get comprehensive game state.")
def get_state(interface, arguments):
    return interface.inspect_state()


@endpoint("GET", "/api/variables", "Get current game variables.")
def get_variables(interface, arguments):
    return {"variables": interface.get_variables()}


@endpoint("GET", "/api/scene", "Get scene and screen information.")
def get_scene(interface, arguments):
    return {"scene_info": interface.get_scene_info()}


@endpoint("GET", "/api/dialogue", "Get current dialogue information.")
def get_dialogue(interface, arguments):
    return {"dialogue_info": interface.get_dialogue_info()}


@endpoint("GET", "/api/choices", "Get available menu choices.")
def get_choices(interface, arguments):
    return {"choices": interface.get_choices()}


@endpoint("GET", "/api/interactables", "Get current interactable displayables.")
def get_interactables(interface, arguments):
    return {"interactables": interface.get_interactables()}


@endpoint("GET", "/api/image-attributes", "Get known attributes for an image tag.", tag=("string", True))
def get_image_attributes(interface, arguments):
    tag = arguments["tag"]
    return {"tag": tag, "attributes": interface.get_image_attributes(tag)}


@endpoint("GET", "/api/behind-tags", "Get image tags available for behind clauses.", exclude=("string", False))
def get_behind_tags(interface, arguments):
    return {"tags": interface.get_behind_tags(arguments.get("exclude"))}


@endpoint("GET", "/api/saves", "List the save slots in use.")
def get_saves(interface, arguments):
    return {"saves": interface.list_saves()}


@endpoint("GET", "/api/export", "Get the variables that a save would hold.")
def export_state(interface, arguments):
    return interface.export_state()


@endpoint("GET", "/api/screenshot", "Get a PNG screenshot of the current game.")
def get_screenshot(interface, arguments):
    return interface.take_screenshot()


@endpoint("POST", "/api/advance", "Advance dialogue or story progression.")
def advance(interface, arguments):
    return {"success": interface.advance_dialogue()}


@endpoint("POST", "/api/rollback", "Roll back a number of steps.", steps=("integer", False))
def rollback(interface, arguments):
    return {"success": interface.rollback(arguments.get("steps", 1))}


@endpoint("POST", "/api/choice", "Select a menu choice by index or text.", choice=("integer or string", True))
def select_choice(interface, arguments):
    return {"success": interface.select_choice(arguments["choice"])}


@endpoint("POST", "/api/jump", "Jump to a label.", label=("string", True))
def jump(interface, arguments):
    return {"success": interface.jump_to_label(arguments["label"])}


@endpoint("POST", "/api/variable", "Set a store variable.", name=("string", True), value=("any", False))
def set_variable(interface, arguments):
    return {"success": interface.set_variable(arguments["name"], arguments.get("value"))}


@endpoint("POST", "/api/save", "Save game state.", slot=("string", False))
def save_state(interface, arguments):
    return {"success": True, "slot": interface.save_state(arguments.get("slot"))}


@endpoint("POST", "/api/load", "Load game state.", slot=("string", True))
def load_state(interface, arguments):
    return {"success": interface.load_state(arguments["slot"])}


@endpoint(
    "POST",
    "/api/click",
    "Send a mouse click, in the game's coordinates.",
    x=("number", False),
    y=("number", False),
    button=("integer", False),
)
def click(interface, arguments):
    x = arguments.get("x", renpy.config.screen_width / 2)
    y = arguments.get("y", renpy.config.screen_height / 2)
    return {"success": interface.send_click(x, y, arguments.get("button", 1))}


@endpoint("POST", "/api/key", "Send a key press, given as a pygame constant.", key=("integer", True))
def press_key(interface, arguments):
    return {"success": interface.send_key(arguments["key"])}


@endpoint("GET", "/openapi.json", "Get the OpenAPI specification.")
def get_openapi_spec(interface=None, arguments=None):
    paths: dict[str, dict] = {}

    for (method, path), e in ENDPOINTS.items():
        content_type = {"/api/screenshot": "image/png", "/docs": "text/html"}.get(path, "application/json")
        schema = {"type": "object"} if content_type == "application/json" else {"type": "string"}
        schemas = {name: TYPE_SCHEMAS[kind] for name, (kind, _) in e.parameters.items()}
        required = [name for name, (_, is_required) in e.parameters.items() if is_required]

        operation: dict[str, Any] = {
            "summary": e.summary,
            "responses": {"200": {"description": "Successful response", "content": {content_type: {"schema": schema}}}},
        }

        if method == "POST":
            body = {"type": "object", "properties": schemas, "required": required}
            operation["requestBody"] = {
                "required": bool(required),
                "content": {"application/json": {"schema": body if required else {**body, "required": []}}},
            }
        elif schemas:
            operation["parameters"] = [
                {"name": name, "in": "query", "required": name in required, "schema": i} for name, i in schemas.items()
            ]

        paths.setdefault(path, {})[method.lower()] = operation

    return {
        "openapi": "3.0.3",
        "info": {
            "title": "Ren'Py Testing API",
            "version": "1.0.0",
            "description": "HTTP API for controlling and inspecting a running Ren'Py game.",
        },
        "servers": [{"url": "http://localhost:8080", "description": "Local testing server"}],
        "paths": paths,
    }


@endpoint("GET", "/docs", "Show API documentation.")
def get_docs(interface, arguments):
    rows = "\n".join(
        f"<tr><td>{method}</td><td><code>{path}</code></td>"
        f"<td>{', '.join(f'<code>{i}</code>' for i in e.parameters)}</td><td>{e.summary}</td></tr>"
        for (method, path), e in ENDPOINTS.items()
    )
    return DOCS % rows


TYPES: dict[str, tuple[type, ...]] = {
    "string": (str,),
    "integer": (int,),
    "number": (int, float),
    "integer or string": (int, str),
    "any": (object,),
}

TYPE_SCHEMAS: dict[str, dict] = {
    "string": {"type": "string"},
    "integer": {"type": "integer"},
    "number": {"type": "number"},
    "integer or string": {"oneOf": [{"type": "integer"}, {"type": "string"}]},
    "any": {},
}

DOCS = """<!doctype html>
<html lang="en">
<head>
    <meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <title>Ren'Py Testing API</title>
    <style>
        body { font-family: system-ui, sans-serif; margin: 2rem; line-height: 1.5; color: #20242a; }
        table { border-collapse: collapse; width: 100%%; max-width: 1100px; }
        th, td { border-bottom: 1px solid #d9dde3; padding: 0.5rem 0.75rem; text-align: left; vertical-align: top; }
        th { background: #f4f6f8; }
        code { background: #eef1f4; border-radius: 4px; padding: 0.1rem 0.25rem; }
        a { color: #1b61b6; }
    </style>
</head>
<body>
    <h1>Ren'Py Testing API</h1>
    <p>The machine-readable description is at <a href="/openapi.json">/openapi.json</a>.</p>
    <table>
        <thead><tr><th>Method</th><th>Path</th><th>Parameters</th><th>Description</th></tr></thead>
        <tbody>
%s
        </tbody>
    </table>
</body>
</html>
"""


def is_local_host(host: str) -> bool:
    """Refuse domains, since any website can point one here."""
    hostname = urlparse("//" + host).hostname

    if hostname == "localhost":
        return True

    try:
        ipaddress.ip_address(hostname)
    except ValueError:
        return False

    return True


class TestingAPIHandler(BaseHTTPRequestHandler):
    """Answers the requests of one connection."""

    __test__ = False
    server: Server

    def parse_request(self) -> bool:
        """Refuse requests that come from other websites."""
        if not super().parse_request():
            return False

        host = self.headers.get("Host", "localhost")
        origin = self.headers.get("Origin", "http://" + host)

        if is_local_host(host) and origin == "http://" + host:
            return True

        self._send_json({"error": "Requests from other websites are not allowed", "code": 403}, 403)
        return False

    def do_GET(self) -> None:
        self._answer(lambda url: dict(parse_qsl(url.query)))

    def do_POST(self) -> None:
        self._answer(lambda url: self._read_body())

    def _answer(self, get_arguments: Callable[[Any], dict[str, Any]]) -> None:
        try:
            url = urlparse(self.path)
            e = ENDPOINTS.get((self.command, url.path))

            if e is None:
                raise RequestError(404, "Endpoint not found")

            arguments = get_arguments(url)
            check_arguments(e, arguments)
            self._respond(e, arguments)
        except RequestError as error:
            self._send_error(error.code, error)
        except remote.GameBusy as error:
            self._send_error(503, error)
        except Exception as error:
            self._send_error(500, error)

    def _read_body(self) -> dict[str, Any]:
        body = self.rfile.read(int(self.headers.get("Content-Length", 0)))

        try:
            arguments = json.loads(body) if body else {}
        except ValueError as e:
            raise RequestError(400, f"The body isn't JSON: {e}") from e

        if not isinstance(arguments, dict):
            raise RequestError(400, "The body isn't a JSON object")

        return arguments

    def _respond(self, e: Endpoint, arguments: dict[str, Any]) -> None:
        interface = self.server.interface

        if self.command == "GET" and self.path.startswith("/api/") and e.function is not get_status:
            # Encoded there, since the game can change the values.
            response = remote.run(lambda: encode(e.function(interface, arguments)))
        else:
            response = encode(e.function(interface, arguments))

        self._send(200, *response)

    def _send_error(self, code: int, error: Exception) -> None:
        self._send_json({"error": str(error), "code": code}, code)

    def _send_json(self, value: Any, code: int) -> None:
        self._send(code, *encode(value))

    def _send(self, code: int, content_type: str, body: bytes) -> None:
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: Any) -> None:
        pass


def check_arguments(e: Endpoint, arguments: dict[str, Any]) -> None:
    for name, (kind, required) in e.parameters.items():
        if name not in arguments or (arguments[name] is None and kind != "any"):
            arguments.pop(name, None)

            if required:
                raise RequestError(400, f"Missing '{name}' parameter")
        elif not isinstance(arguments[name], TYPES[kind]) or (kind != "any" and isinstance(arguments[name], bool)):
            raise RequestError(400, f"The '{name}' parameter isn't of type {kind}")


def encode(value: Any) -> tuple[str, bytes]:
    """Return the content type and body of a response."""
    from .interface import to_json

    if isinstance(value, bytes):
        return "image/png", value

    if isinstance(value, str):
        return "text/html; charset=utf-8", value.encode()

    return "application/json", json.dumps(to_json(value), indent=2).encode()


class Server(ThreadingHTTPServer):
    daemon_threads = True
    interface: TestingInterface

    # The default of 5 makes parallel requests wait for seconds.
    request_queue_size = 128


class TestingHTTPServer:
    """Answers HTTP requests while the game runs."""

    __test__ = False

    def __init__(self, interface: TestingInterface):
        self.interface = interface
        self.server: Server | None = None

    def start(self, host: str = "localhost", port: int = 8080) -> bool:
        """Start the server on a port, where 0 picks one."""
        if self.server is not None:
            return True

        try:
            server = Server((host, port), TestingAPIHandler)
        except OSError as e:
            print(f"Failed to start testing API server on port {port}: {e}")
            return False

        server.interface = self.interface
        self.server = server
        threading.Thread(target=server.serve_forever, daemon=True).start()

        print(f"Testing API server started on {self.get_url()}")
        return True

    def stop(self) -> None:
        if self.server is None:
            return

        self.server.shutdown()
        self.server.server_close()
        self.server = None
        print("Testing API server stopped")

    def is_running(self) -> bool:
        return self.server is not None

    def get_url(self) -> str:
        host, port = self.server.server_address[:2]
        return f"http://{'localhost' if host == '127.0.0.1' else host}:{port}"
