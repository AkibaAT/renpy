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


import json
import socket
import threading
import types

import pytest

import renpy
from renpy.debugger.core import DebuggerCore
from renpy.debugger.dap_server import DAPServer
from renpy.debugger.protocol import DEBUGGER_CAPABILITIES, create_event, create_response, parse_message
from renpy.debugger.requests import REQUESTS

STOP_REQUESTS = [("terminate", {}), ("disconnect", {"terminateDebuggee": True})]


class Client:
    """A debug client whose requests run on their own thread."""

    def __init__(self):
        self.debugger = DebuggerCore()
        self.server = DAPServer(self.debugger)
        self.server._client, self.socket = socket.socketpair()
        self.socket.settimeout(10)
        self.debugger.attach(self.server)

    def close(self):
        self.debugger.shutdown()
        self.server._client.close()
        self.socket.close()

    def start_request(self, command, arguments, after=b""):
        """Send a request once the client has received `after`."""

        def run():
            received = b""
            while after not in received:
                received += self.socket.recv(4096)
            message = {"seq": 1, "type": "request", "command": command, "arguments": arguments}
            self.server._handle_message(message)

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        return thread

    def request(self, command, arguments):
        self.start_request(command, arguments).join(10)
        return self.socket.recv(4096)


@pytest.fixture
def interface(mocker):
    """An interface that only queues functions for the main thread."""

    return mocker.patch.object(renpy.display, "interface", types.SimpleNamespace(invoke_queue=[]))


@pytest.fixture
def client(mocker, interface):
    """A client attached to a game without a "quit" label."""

    mocker.patch.object(renpy.exports, "has_label", return_value=False)
    client = Client()
    yield client
    client.close()


def run_statement(filename="game/script.rpy", linenumber=1):
    statement = types.SimpleNamespace(filename=filename, linenumber=linenumber)
    for callback in list(renpy.config.pre_statement_callbacks):
        callback(statement)


@pytest.mark.parametrize("command, arguments", STOP_REQUESTS)
def test_stop_quits_at_next_statement(client, command, arguments):
    """A running game answers, then quits at its next statement."""

    assert b'"success": true' in client.request(command, arguments)

    with pytest.raises(renpy.game.QuitException):
        run_statement()


@pytest.mark.parametrize("command, arguments", STOP_REQUESTS)
def test_stop_quits_while_waiting(client, interface, command, arguments):
    """A game that waits for the player quits as well."""

    client.request(command, arguments)

    [(function, args, kwargs)] = interface.invoke_queue
    with pytest.raises(renpy.game.QuitException):
        function(*args, **kwargs)


@pytest.mark.parametrize("command, arguments", STOP_REQUESTS)
def test_stop_quits_at_breakpoint(client, mocker, tmp_path, command, arguments):
    """The paused statement never runs once the game is stopped."""

    script = tmp_path / "script.rpy"
    script.write_text("label start:\n    pass\n")
    statement = renpy.ast.Pass((str(script), 2))
    mocker.patch.object(renpy.game, "script", types.SimpleNamespace(namemap={"start": statement}))
    mocker.patch.object(renpy.game, "contexts", [])
    client.request("setBreakpoints", {"source": {"path": str(script)}, "breakpoints": [{"line": 2}]})
    thread = client.start_request(command, arguments, after=b'"stopped"')

    with pytest.raises(renpy.game.QuitException):
        run_statement(str(script), 2)

    thread.join(10)


@pytest.mark.parametrize("filters", [[], ["raised"], ["uncaught"], ["raised", "uncaught"]])
def test_exception_filters(client, mocker, filters):
    """Editors choose the argument by the announced capability."""

    set_exception_breakpoints = mocker.patch.object(client.debugger, "set_exception_breakpoints")
    arguments = {"filters": filters}
    if DEBUGGER_CAPABILITIES["supportsExceptionFilterOptions"]:
        arguments = {"filters": [], "filterOptions": [{"filterId": i} for i in filters]}

    client.request("setExceptionBreakpoints", arguments)

    set_exception_breakpoints.assert_called_once_with("raised" in filters, "uncaught" in filters)


def test_quit_label_runs_once(client, mocker):
    """Statements in the "quit" label do not quit again."""

    labels = []

    def call_in_new_context(label):
        labels.append(label)
        run_statement()

    mocker.patch.object(renpy.exports, "has_label", return_value=True)
    mocker.patch.object(renpy.exports, "call_in_new_context", side_effect=call_in_new_context)
    client.request("terminate", {})

    with pytest.raises(renpy.game.QuitException):
        run_statement()

    assert labels == ["quit"]


def test_disconnect_keeps_game_running(client, interface):
    """Disconnecting without a request to terminate only detaches."""

    client.request("disconnect", {})
    run_statement()

    assert interface.invoke_queue == []


@pytest.fixture
def connect():
    """Connects to a server without a game."""

    server = DAPServer(DebuggerCore(), port=0)
    assert server.start()
    address = server._socket.getsockname()
    sockets = []

    def connect(data=b""):
        sockets.append(socket.create_connection(address, timeout=10))
        sockets[-1].sendall(data)
        return sockets[-1]

    connect.server = server
    yield connect

    server.stop()
    for i in sockets:
        i.close()


def message(command, header=b"Content-Length: %d\r\n\r\n"):
    body = json.dumps({"seq": 1, "type": "request", "command": command, "arguments": {}}).encode()
    return header % len(body) + body


def test_http_request_is_refused(connect):
    """A website can't send requests, or replace the client."""

    client = connect(message("threads"))
    assert b'"success": true' in client.recv(4096)

    website = connect(message("threads", b"POST / HTTP/1.1\r\nHost: localhost\r\nContent-Length: %d\r\n\r\n"))
    try:
        assert website.recv(4096) == b""
    except ConnectionResetError:
        pass

    client.sendall(message("threads"))
    assert b'"success": true' in client.recv(4096)


def test_message_can_arrive_in_pieces(connect):
    data = message("threads") + message("threads")
    client = connect(data[:10])

    for i in range(10, len(data), 25):
        client.sendall(data[i : i + 25])

    received = b""
    while received.count(b'"success": true') < 2:
        received += client.recv(4096)


def test_wait_for_client_waits_for_breakpoints(connect):
    """Clients send "configurationDone" after their breakpoints."""

    connect().close()
    client = connect(message("threads"))
    assert not connect.server.wait_for_client(1)

    client.sendall(message("configurationDone"))
    assert connect.server.wait_for_client(10)


EDITOR_REQUESTS = [
    "getRollbackHistory",
    "gotoCheckpoint",
    "findVariableChanges",
    "listSaves",
    "getPersistentData",
    "getSaveDetails",
    "compareSaves",
    "setPersistent",
    "deletePersistent",
    "getLayeredImages",
    "getShownLayeredImages",
    "getLayeredImageDetails",
    "setLayeredImageAttribute",
    "previewLayeredImage",
    "getSceneState",
    "runToLine",
    "jumpToLabel",
    "gotoTargets",
    "goto",
]


@pytest.mark.parametrize("command", EDITOR_REQUESTS)
def test_requests_of_the_editor_exist(client, command):
    assert command in REQUESTS or hasattr(client.server, f"_handle_{command}")


def test_unknown_request_is_refused(client):
    reply = client.request("missingCommand", {})

    assert b'"success": false' in reply
    assert b"Unknown command" in reply


def test_response_survives_the_wire():
    body = {"threads": [{"id": 1, "name": "Main Thread"}]}
    response = create_response({"seq": 7, "command": "threads"}, seq=3, body=body)
    message = parse_message(response.to_wire())

    assert (message["type"], message["request_seq"], message["command"]) == ("response", 7, "threads")
    assert message["success"]
    assert message["body"] == body


def test_event_without_body():
    payload = create_event(1, "initialized").to_wire().split(b"\r\n\r\n", 1)[1]

    assert json.loads(payload) == {"seq": 1, "type": "event", "event": "initialized"}
