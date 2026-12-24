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


import http.client
import json
import threading
import types

import pytest

import renpy
from renpy import remote
from renpy.testing import cli, http_server
from renpy.testing.interface import to_json


class Interface:
    """Stands in for the running game."""

    def __init__(self):
        self.variables = {}

    def is_enabled(self):
        return True

    def get_current_label(self):
        raise remote.GameBusy("The game is busy")

    def get_variables(self):
        return self.variables

    def set_variable(self, name, value):
        self.variables[name] = value
        return True

    def get_image_attributes(self, tag):
        return [tag]

    def take_screenshot(self):
        return b"PNG"

    def select_choice(self, choice):
        raise ValueError("ä")


@pytest.fixture
def api(monkeypatch):
    """Sends a request, and returns the status, body and headers."""
    monkeypatch.setattr(remote, "run", lambda function, **kwargs: function())
    server = http_server.TestingHTTPServer(Interface())
    assert server.start(port=0)
    port = server.server.server_address[1]

    def api(method, path, body=None, **headers):
        connection = http.client.HTTPConnection("localhost", port, timeout=10)
        connection.request(method, path, body, {k: v.format(port=port) for k, v in headers.items()})
        response = connection.getresponse()
        data = response.read()
        connection.close()

        if response.getheader("Content-Type") == "application/json":
            data = json.loads(data)

        return response.status, data, response.headers

    api.interface = server.interface
    yield api
    server.stop()


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"Host": "127.0.0.1:{port}"},
        {"Host": "[::1]:{port}"},
        {"Origin": "http://localhost:{port}"},
    ],
)
def test_local_request_is_allowed(api, headers):
    status, _, response = api("POST", "/api/variable", '{"name": "x", "value": 1}', **headers)
    assert (status, api.interface.variables) == (200, {"x": 1})
    assert response["Access-Control-Allow-Origin"] is None


@pytest.mark.parametrize(
    "headers",
    [
        {"Origin": "https://example.com"},
        {"Origin": "null"},
        {"Host": "example.com:{port}"},
        {"Host": "example.com:{port}", "Origin": "http://example.com:{port}"},
    ],
)
def test_website_request_is_refused(api, headers):
    status, _, _ = api("POST", "/api/variable", '{"name": "x", "value": 1}', **headers)
    assert (status, api.interface.variables) == (403, {})


@pytest.mark.parametrize(
    "method, path, body, status, error",
    [
        ("GET", "/api/nothing", None, 404, "Endpoint not found"),
        ("GET", "/api/advance", None, 404, "Endpoint not found"),
        ("GET", "/api/image-attributes", None, 400, "Missing 'tag' parameter"),
        ("POST", "/api/variable", "{", 400, "isn't JSON"),
        ("POST", "/api/variable", "[]", 400, "isn't a JSON object"),
        ("POST", "/api/variable", '{"value": 1}', 400, "Missing 'name' parameter"),
        ("POST", "/api/jump", '{"label": 1}', 400, "isn't of type string"),
        ("POST", "/api/rollback", '{"steps": true}', 400, "isn't of type integer"),
        ("POST", "/api/choice", '{"choice": 1}', 500, "ä"),
    ],
)
def test_wrong_request(api, method, path, body, status, error):
    code, data, _ = api(method, path, body)
    assert (code, data["code"]) == (status, status)
    assert error in data["error"]


def test_busy_game(api, monkeypatch):
    status, data, _ = api("GET", "/api/status")
    assert (status, data["running"], data["current_label"]) == (200, True, None)

    monkeypatch.setattr(api.interface, "get_variables", api.interface.get_current_label)
    assert api("GET", "/api/variables")[0] == 503


def test_responses(api):
    assert api("GET", "/api/image-attributes?tag=a%20b")[1] == {"tag": "a b", "attributes": ["a b"]}

    _, data, headers = api("GET", "/api/screenshot")
    assert (data, headers["Content-Type"]) == (b"PNG", "image/png")

    paths = api("GET", "/openapi.json")[1]["paths"]
    docs = api("GET", "/docs")[1].decode()
    assert len(paths) == len(http_server.ENDPOINTS)
    assert all(f"<code>{path}</code>" in docs for path in paths)


def test_to_json():
    loop = [1]
    loop.append(loop)
    value = {1: (2, {"a"}), "loop": loop, "nan": float("nan"), "same": [[], []], "object": types}
    assert to_json(value) == {
        "1": [2, ["a"]],
        "loop": [1, "..."],
        "nan": "nan",
        "same": [[], []],
        "object": str(types),
    }


@pytest.fixture
def main_thread(monkeypatch):
    """Has an interface that never runs anything by itself."""
    interface = types.SimpleNamespace(invoke_queue=[], post_time_event=lambda: None)
    monkeypatch.setattr(renpy.display, "interface", interface)
    remote.calls.clear()
    return interface


def run_in_thread(function):
    """Run a function on another thread, and collect its result."""
    results = []

    def run():
        try:
            results.append(function())
        except Exception as e:
            results.append(e)

    thread = threading.Thread(target=run)
    thread.start()
    return thread, results


def test_run_on_main_thread(main_thread):
    thread, results = run_in_thread(lambda: remote.run(threading.current_thread))

    while thread.is_alive():
        remote.run_calls()

    assert results == [threading.main_thread()]
    assert main_thread.invoke_queue.count(remote.RUN_CALLS) <= 1


def test_run_raises_errors(main_thread):
    thread, results = run_in_thread(lambda: remote.run(lambda: 1 / 0))

    while thread.is_alive():
        remote.run_calls()

    assert isinstance(results[0], ZeroDivisionError)


def test_run_gives_up(main_thread):
    thread, results = run_in_thread(lambda: remote.run(lambda: 1, timeout=0.1, interacting=True))

    while thread.is_alive():
        remote.run_calls(interacting=False)

    assert isinstance(results[0], remote.GameBusy)
    assert not remote.calls


def test_run_reports_control_exceptions(main_thread):
    def jump():
        raise renpy.game.JumpException("start")

    thread, results = run_in_thread(lambda: remote.run(jump))

    with pytest.raises(renpy.game.JumpException):
        while thread.is_alive():
            remote.run_calls()

    thread.join()
    assert results == [True]


def test_format_state():
    state = {
        "label": "start",
        "scene_info": {"active_screens": ["say"], "shown_images": [{"name": ["bg", "room"]}]},
        "dialogue_info": {"current_statement": 'e: "Hi"', "who": None, "what": "Hi"},
        "choices": [{"index": 0, "label": "Go"}],
        "variables": {"x": "1"},
    }
    assert cli.format_state(state).splitlines() == [
        "Label: start",
        'Statement: e: "Hi"',
        "Dialogue: narrator: Hi",
        "Screens: say",
        "Images: bg room",
        "Choices:",
        "  0: Go",
        "Variables:",
        "  x = '1'",
    ]
