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

"""
Tests for the Debug Adapter Protocol server.
"""

import json
import socket
import threading
import time
from types import SimpleNamespace

import pytest

import renpy
from renpy.debugger import dap_server, remote
from renpy.debugger.core import DebuggerCore
from renpy.debugger.dap_server import MAIN_THREAD_COMMANDS, QUEUED_COMMANDS, DAPServer, split_message
from renpy.debugger.protocol import create_event, create_response
from renpy.debugger.variables import VariableInspector

STOP_REQUESTS = [("terminate", {}), ("disconnect", {"terminateDebuggee": True})]


class Client:
    """
    A debug client whose requests run on their own thread.
    """

    def __init__(self):
        self.debugger = DebuggerCore()
        self.server = DAPServer(self.debugger)
        self._server_socket, self.socket = socket.socketpair()
        self.server._client = self._server_socket
        self.socket.settimeout(10)
        self.debugger.attach(self.server)

    def close(self):
        self.debugger.shutdown()
        self._server_socket.close()
        self.socket.close()

    def start_request(self, command, arguments, after=b""):
        """
        Sends a request once the client has received `after`.
        """

        def run():
            received = b""
            while after not in received:
                received += self.socket.recv(4096)
            message = {"seq": 1, "type": "request", "command": command, "arguments": arguments}
            self.server._handle_message(self.server._client, message)

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        return thread

    def request(self, command, arguments):
        if command in MAIN_THREAD_COMMANDS or command in QUEUED_COMMANDS:
            with remote.calls_lock:
                remote.calls.clear()
            self.server._handle_message(
                self.server._client,
                {"seq": 1, "type": "request", "command": command, "arguments": arguments},
            )
            self.server._waiting_requests.put(None)
            worker = threading.Thread(target=self.server._request_loop, daemon=True)
            worker.start()
            deadline = time.monotonic() + 10
            while worker.is_alive():
                if time.monotonic() >= deadline:
                    pytest.fail(f"DAP request {command!r} timed out")
                remote.run_calls()
                time.sleep(0.001)
            worker.join(1)
            with remote.calls_lock:
                remote.calls.clear()
        else:
            self.start_request(command, arguments).join(10)

        data = b""
        while True:
            chunk = self.socket.recv(4096)
            assert chunk
            data += chunk
            payload, _ = split_message(data)
            if payload is not None:
                return data

    def response_body(self, command, arguments):
        payload, _ = split_message(self.request(command, arguments))
        assert payload is not None
        return json.loads(payload)["body"]


@pytest.fixture
def interface(mocker):
    """
    An interface that queues functions for the main thread and records wakeups.
    """

    return mocker.patch.object(
        renpy.display,
        "interface",
        SimpleNamespace(invoke_queue=[], invoke_lock=threading.Lock(), post_time_event=mocker.Mock()),
    )


@pytest.fixture
def client(mocker, interface):
    """
    A client attached to a game without a "quit" label.
    """

    mocker.patch.object(renpy.exports, "has_label", return_value=False)
    client = Client()
    yield client
    client.close()


@pytest.fixture
def inspector(mocker):
    """
    A standalone VariableInspector with an isolated store namespace.
    """

    mocker.patch.object(renpy.exports, "restart_interaction")
    mocker.patch.object(renpy, "store", SimpleNamespace())
    return VariableInspector()


def run_statement(filename="game/script.rpy", linenumber=1):
    statement = SimpleNamespace(filename=filename, linenumber=linenumber)
    if renpy.execution._debugger_pre_statement is not None:
        renpy.execution._debugger_pre_statement(statement)


@pytest.mark.parametrize("command, arguments", STOP_REQUESTS)
def test_stop_quits_at_next_statement(client, command, arguments):
    assert b'"success": true' in client.request(command, arguments)

    with pytest.raises(renpy.game.QuitException):
        run_statement()


@pytest.mark.parametrize("command, arguments", STOP_REQUESTS)
def test_stop_quits_while_waiting(client, interface, command, arguments):
    client.request(command, arguments)

    [(function, args, kwargs)] = interface.invoke_queue
    interface.post_time_event.assert_called()
    with pytest.raises(renpy.game.QuitException):
        function(*args, **kwargs)


@pytest.mark.parametrize("command, arguments", STOP_REQUESTS)
def test_stop_quits_at_breakpoint(client, mocker, tmp_path, command, arguments):
    script = tmp_path / "script.rpy"
    script.write_text("label start:\n    pass\n")
    statement = renpy.ast.Pass((str(script), 2))
    mocker.patch.object(renpy.game, "script", SimpleNamespace(namemap={"start": statement}))
    mocker.patch.object(renpy.game, "contexts", [])
    client.request("setBreakpoints", {"source": {"path": str(script)}, "breakpoints": [{"line": 2}]})
    thread = client.start_request(command, arguments, after=b'"stopped"')

    with pytest.raises(renpy.game.QuitException):
        run_statement(str(script), 2)

    thread.join(10)


@pytest.mark.parametrize("filters", [[], ["raised"], ["uncaught"], ["raised", "uncaught"]])
def test_exception_filters(client, filters):
    client.request("setExceptionBreakpoints", {"filters": filters})

    assert client.debugger._break_on_raised == ("raised" in filters)
    assert client.debugger._break_on_uncaught == ("uncaught" in filters)


def test_reverse_continue_does_not_step_back(client):
    """
    Reverse continue reports that only individual rollback steps are supported.
    """

    payload, _ = split_message(client.request("reverseContinue", {"threadId": 1}))
    body = json.loads(payload)
    assert body["command"] == "reverseContinue"
    assert not body["success"]
    assert "stepBack" in body["message"]


def test_quit_label_runs_once(client, mocker):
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
    client.request("disconnect", {})
    run_statement()

    assert interface.invoke_queue == []


@pytest.fixture
def connect():
    """
    Connects to a server without a game.
    """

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
    server.debugger.shutdown()
    for i in sockets:
        i.close()


def message(command, header=b"Content-Length: %d\r\n\r\n"):
    body = json.dumps({"seq": 1, "type": "request", "command": command, "arguments": {}}).encode()
    return header % len(body) + body


def test_http_request_is_refused(connect):
    client = connect(message("initialize"))
    assert b'"success": true' in client.recv(4096)

    website = connect(message("threads", b"POST / HTTP/1.1\r\nHost: localhost\r\nContent-Length: %d\r\n\r\n"))
    try:
        assert website.recv(4096) == b""
    except ConnectionResetError:
        pass

    client.sendall(message("threads"))
    data = b""
    while b'"command": "threads"' not in data:
        chunk = client.recv(4096)
        assert chunk
        data += chunk
    assert b'"success": true' in data


def test_message_can_arrive_in_pieces(connect):
    data = message("initialize") + message("threads")
    client = connect(data[:10])

    for i in range(10, len(data), 25):
        client.sendall(data[i : i + 25])

    received = b""
    while received.count(b'"success": true') < 2:
        chunk = client.recv(4096)
        assert chunk
        received += chunk


def test_wait_for_client_waits_for_breakpoints(connect):
    connect().close()
    client = connect(message("initialize"))
    assert not connect.server.wait_for_client(0.05)

    client.sendall(message("configurationDone"))
    assert connect.server.wait_for_client(10)


def test_unknown_request_is_refused(client):
    reply = client.request("missingCommand", {})

    assert b'"success": false' in reply
    assert b"Unknown command" in reply


def test_response_survives_the_wire():
    body = {"threads": [{"id": 1, "name": "Main Thread"}], "note": "日本語"}
    response = create_response({"seq": 7, "command": "threads"}, seq=3, body=body)
    payload, rest = split_message(response.to_wire())

    assert payload is not None
    assert rest == b""
    message = json.loads(payload)
    assert (message["type"], message["request_seq"], message["command"]) == ("response", 7, "threads")
    assert message["success"]
    assert message["body"] == body


def test_event_without_body():
    payload = create_event(1, "initialized").to_wire().split(b"\r\n\r\n", 1)[1]

    assert json.loads(payload) == {"seq": 1, "type": "event", "event": "initialized"}


def test_completions_run_on_main_thread_and_deduplicate(client, mocker):
    frame = SimpleNamespace(f_locals={"score": 10, "extra": 1})
    seen_thread = []

    def get_frame(_frame_id):
        seen_thread.append(threading.current_thread())
        return frame

    mocker.patch.object(client.debugger, "get_frame", side_effect=get_frame)
    mocker.patch.object(
        renpy,
        "store",
        SimpleNamespace(score=5, scene_name="intro", score_fn=lambda: 1),
    )

    body = client.response_body("completions", {"text": "sc", "column": 3})
    targets = {item["label"]: item["type"] for item in body["targets"]}
    assert targets == {"scene_name": "variable", "score": "variable", "score_fn": "function"}
    assert seen_thread == [threading.main_thread()]


def test_source_rejects_paths_outside_game(client, tmp_path):
    outside = tmp_path / "secret.txt"
    outside.write_text("top-secret")
    payload, _ = split_message(client.request("source", {"source": {"path": str(outside)}}))
    assert json.loads(payload)["success"] is False


def test_completions_refuse_side_effectful_calls(client, mocker):
    """Completions do not invoke calls or @property getters while resolving expressions."""

    prop_calls = []

    class WithProp:
        @property
        def boom(self):
            prop_calls.append(True)
            return [1, 2]

    frame = SimpleNamespace(f_locals={"items": [1, 2], "obj": WithProp()}, f_globals={})
    mocker.patch.object(client.debugger, "get_frame", return_value=frame)

    body = client.response_body("completions", {"text": "items.pop().", "column": 13})
    assert body["targets"] == []
    assert frame.f_locals["items"] == [1, 2]

    prop_body = client.response_body("completions", {"text": "obj.boom.", "column": 10})
    assert prop_body["targets"] == []
    assert prop_calls == []


def test_split_message_caps_content_length():
    from renpy.debugger.dap_server import MAX_CONTENT_LENGTH

    with pytest.raises(ValueError, match="Content-Length too large"):
        split_message(f"Content-Length: {MAX_CONTENT_LENGTH + 1}\r\n\r\n".encode())


def test_split_message_allows_trailing_whitespace():
    body, rest = split_message(b"Content-Length: 2  \r\n\r\n{}x")
    assert (body, rest) == (b"{}", b"x")


def test_variables_run_on_main_thread(client, mocker):
    seen_thread = []

    class Probe:
        def __repr__(self):
            seen_thread.append(threading.current_thread())
            return "probe"

    mocker.patch.object(renpy, "store", SimpleNamespace(item=Probe()))
    args = {"variablesReference": client.debugger.variable_inspector.SCOPE_STORE}
    body = client.response_body("variables", args)
    assert [v["name"] for v in body["variables"]] == ["item"]
    assert seen_thread == [threading.main_thread()]


def test_set_variable_returns_container_counts(client, mocker):
    mocker.patch.object(renpy.exports, "restart_interaction")
    mocker.patch.object(renpy, "store", SimpleNamespace(items=[]))

    ref = client.debugger.variable_inspector.SCOPE_STORE
    body = client.response_body("setVariable", {"variablesReference": ref, "name": "items", "value": "[1, 2, 3]"})
    assert body["indexedVariables"] == 3
    assert body["namedVariables"] == 0

    args = {"variablesReference": ref, "name": "items", "value": "{'a': 1, 'b': 2}"}
    body = client.response_body("setVariable", args)
    assert body["namedVariables"] == 2
    assert body["indexedVariables"] == 0


def test_stack_trace_page_keeps_frame_ids_and_total(client, mocker):
    frames = [{"id": i, "name": f"label_{i}", "line": i, "column": 1} for i in range(1, 6)]
    mocker.patch.object(client.debugger, "get_stack_trace", return_value=frames)
    reply = client.response_body("stackTrace", {"threadId": 1, "startFrame": 2, "levels": 2})
    assert reply == {"stackFrames": frames[2:4], "totalFrames": 5}


def test_non_dict_message_does_not_kick_client(connect):
    first = connect()
    second = connect()

    init_body = json.dumps({"seq": 1, "type": "request", "command": "initialize", "arguments": {}}).encode()
    first.sendall(f"Content-Length: {len(init_body)}\r\n\r\n".encode() + init_body)
    payload, _ = split_message(first.recv(4096))
    assert payload is not None and json.loads(payload)["success"] is True

    threads_body = json.dumps({"seq": 2, "type": "request", "command": "threads", "arguments": {}}).encode()
    second.sendall(b"Content-Length: 4\r\n\r\nnull")
    # Send a valid uninitialized command afterward; it must still be ignored without kicking first.
    second.sendall(f"Content-Length: {len(threads_body)}\r\n\r\n".encode() + threads_body)

    first.sendall(f"Content-Length: {len(threads_body)}\r\n\r\n".encode() + threads_body)
    data = b""
    while True:
        chunk = first.recv(4096)
        assert chunk
        data += chunk
        if b'"command": "threads"' in data:
            break
    assert connect.server._client is not None


def test_unhashable_command_returns_error(client):
    client.server._handle_message(
        client.server._client, {"seq": 1, "type": "request", "command": [], "arguments": {}}
    )
    payload, _ = split_message(client.socket.recv(4096))
    assert payload is not None
    data = json.loads(payload)
    assert data["success"] is False
    assert data["message"] == "Invalid command"


@pytest.mark.parametrize("indexed", [True, False])
def test_variables_after_first_hundred(client, inspector, indexed):
    """Variables after index 100 are returned when explicitly paged."""

    client.debugger.variable_inspector = inspector
    values = list(range(105)) if indexed else {i: i for i in range(105)}
    renpy.store.inventory = values
    [parent] = inspector.get_variables(inspector.SCOPE_STORE)
    args = {"variablesReference": parent["variablesReference"], "start": 101, "count": 2}
    for kind in ("indexed", "named"):
        args["filter"] = kind
        page = client.response_body("variables", args)["variables"]
        if kind == ("indexed" if indexed else "named"):
            assert [v["name"] for v in page] == (["[101]", "[102]"] if indexed else ["101", "102"])
        else:
            assert page == []


def test_expired_reference_cannot_edit_next_stop(inspector):
    renpy.store.inventory = [1]
    [before] = inspector.get_variables(inspector.SCOPE_STORE)
    inspector.clear_references()
    renpy.store.inventory = [2]
    [after] = inspector.get_variables(inspector.SCOPE_STORE)
    assert not inspector.set_variable(before["variablesReference"], "[0]", 99)["success"]
    assert renpy.store.inventory == [2]
    assert inspector.set_variable(after["variablesReference"], "[0]", 3)["success"]
    assert renpy.store.inventory == [3]


def test_dict_edit_uses_original_key(inspector):
    key = object()
    renpy.store.inventory = {key: 1}
    [parent] = inspector.get_variables(inspector.SCOPE_STORE)
    ref = parent["variablesReference"]
    [item] = inspector.get_variables(ref)
    assert inspector.set_variable(ref, item["name"], 2)["success"]
    assert renpy.store.inventory == {key: 2}

    renpy.store.inventory.clear()
    assert not inspector.set_variable(ref, item["name"], 3)["success"]
    assert renpy.store.inventory == {}


def test_dict_edit_rejects_duplicate_display_names(inspector):
    class Key:
        def __repr__(self):
            return "same"

    first, second = Key(), Key()
    renpy.store.inventory = {first: 1, second: 2}
    [parent] = inspector.get_variables(inspector.SCOPE_STORE)
    assert not inspector.set_variable(parent["variablesReference"], "same", 3)["success"]
    assert renpy.store.inventory == {first: 1, second: 2}


def test_variables_preview_and_last_page(client, inspector):
    """Unpaged variables include a truncation entry and paging reaches the last item."""

    client.debugger.variable_inspector = inspector
    renpy.store.inventory = list(range(105))
    [parent] = inspector.get_variables(inspector.SCOPE_STORE)
    args = {"variablesReference": parent["variablesReference"]}
    preview = client.response_body("variables", args)["variables"]
    assert preview[-1]["value"] == "(5 more items)"
    args.update(start=104, count=0)
    [last] = client.response_body("variables", args)["variables"]
    assert last["name"] == "[104]"
    args.update(start=105)
    assert client.response_body("variables", args)["variables"] == []


def test_paging_skips_unrequested_values(client, inspector):
    """Paging formats only the requested window of variables."""

    client.debugger.variable_inspector = inspector
    visited = []

    class Item:
        def __repr__(self):
            visited.append(self)
            return "item"

    key = Item()
    renpy.store.inventory = {key: 1, "shown": 2}
    renpy.store.skipped = Item()
    args = {"variablesReference": inspector.SCOPE_STORE, "start": 0, "count": 1}
    [parent] = client.response_body("variables", args)["variables"]
    args.update(variablesReference=parent["variablesReference"], start=1)
    [child] = client.response_body("variables", args)["variables"]
    assert child["name"] == "'shown'"
    assert visited == []


def test_split_message_rejects_duplicate_content_length():
    """Duplicate Content-Length headers are rejected to prevent request smuggling."""

    with pytest.raises(ValueError, match="duplicate Content-Length"):
        split_message(b"Content-Length: 2\r\nContent-Length: 2\r\n\r\n{}")


def test_non_dict_arguments_on_queued_command(client):
    """Non-dict arguments are sanitized to {} before queueing onto the request loop."""

    payload, _ = split_message(client.request("variables", [1, 2, 3]))
    response = json.loads(payload)
    assert response["success"] is True
    assert response["body"]["variables"] == []


def test_null_optional_arguments_do_not_crash(client, mocker):
    """Optional integer and list arguments passed as JSON null use defaults."""

    mocker.patch.object(renpy.game, "script", SimpleNamespace(namemap={}))
    renpy.debugger.script_index.forget_index()
    try:
        for command, arguments in (
            ("stackTrace", {"startFrame": None, "levels": None}),
            ("variables", {"variablesReference": None, "start": None, "count": None}),
            ("setBreakpoints", {"source": {"path": ""}, "breakpoints": None}),
            ("setFunctionBreakpoints", {"breakpoints": None}),
            ("setExceptionBreakpoints", {"filters": None}),
        ):
            payload, _ = split_message(client.request(command, arguments))
            response = json.loads(payload)
            assert response["success"] is True, command
    finally:
        renpy.debugger.script_index.forget_index()


def test_config_attribute_completions_work(client):
    """Completions on config. read renpy.config attributes despite _Config proxy."""

    body = client.response_body("completions", {"text": "config.develo"})
    labels = [t["label"] for t in body["targets"]]
    assert "developer" in labels


@pytest.mark.parametrize(
    "command,arguments",
    [
        ("evaluate", {"expression": "1 + 1"}),
        ("setLayeredImageAttribute", {"imageTag": "eileen", "attribute": "happy", "enabled": True}),
        ("terminate", {}),
    ],
)
def test_uninitialized_commands_are_ignored(connect, command, arguments):
    """A new socket cannot invoke or enqueue any command before sending initialize."""

    body = json.dumps({"seq": 1, "type": "request", "command": command, "arguments": arguments}).encode("utf-8")
    sock = connect(f"Content-Length: {len(body)}\r\n\r\n".encode("ascii") + body + message("initialize"))
    data = b""
    while b'"initialized"' not in data:
        chunk = sock.recv(4096)
        assert chunk
        data += chunk
    assert connect.server.is_connected is True
    assert command.encode("utf-8") not in data
    assert connect.server._waiting_requests.empty()
    with remote.calls_lock:
        assert not remote.calls


def test_scopes_default_to_current_frame_and_survive_reference_eviction(client, inspector, mocker):
    """Omitting frameId falls back to _current_frame, and scope refs are never evicted by container expansion."""

    import sys

    client.debugger.variable_inspector = inspector
    mocker.patch.object(renpy.debugger.variables, "MAX_REFERENCES", 4)

    def sample():
        local_x = 123
        frame = sys._getframe(0)
        client.debugger._current_frame = frame
        scopes = client.response_body("scopes", {})["scopes"]
        locals_scope = next(s for s in scopes if s["name"] == "Locals")
        # Allocate more container references than MAX_REFERENCES to force eviction.
        for i in range(10):
            inspector.format_variable(f"item_{i}", [i])
        vars_body = client.response_body("variables", {"variablesReference": locals_scope["variablesReference"]})
        assert any(v["name"] == "local_x" and v["value"] == "123" for v in vars_body["variables"])
        return local_x

    sample()


def test_set_variable_rejects_tuple_and_config(inspector):
    """set_variable rejects immutable tuples and post-init config mutations."""

    renpy.store.pair = (1, 2)
    renpy.store.cfg = renpy.defaultstore.config
    items = {v["name"]: v["variablesReference"] for v in inspector.get_variables(inspector.SCOPE_STORE)}
    assert inspector.set_variable(items["pair"], "[0]", 9)["success"] is False
    assert inspector.set_variable(items["cfg"], "developer", False)["success"] is False


def test_configuration_done_waits_for_queued_set_breakpoints(connect, mocker, tmp_path):
    """configurationDone waits behind queued setBreakpoints before unblocking wait_for_client."""

    script = tmp_path / "script.rpy"
    script.write_text("label start:\n    pass\n")
    statement = renpy.ast.Pass((str(script), 2))
    mocker.patch.object(renpy.game, "script", SimpleNamespace(namemap={"start": statement}))
    renpy.debugger.script_index.forget_index()

    try:
        bp_body = json.dumps(
            {
                "seq": 2,
                "type": "request",
                "command": "setBreakpoints",
                "arguments": {"source": {"path": str(script)}, "breakpoints": [{"line": 2}]},
            }
        ).encode()
        bp_msg = f"Content-Length: {len(bp_body)}\r\n\r\n".encode() + bp_body
        sock = connect(message("initialize") + bp_msg + message("configurationDone"))
        assert connect.server.wait_for_client(10)
        assert connect.server.debugger.breakpoint_manager.check_breakpoints(str(script), 2)
        sock.close()
    finally:
        renpy.debugger.script_index.forget_index()


def test_pipelined_continue_and_pause_run_in_order(client, mocker):
    """Pipelined continue and pause requests serialize in arrival order on the request queue."""

    order = []
    mocker.patch.object(client.debugger, "resume", side_effect=lambda **_kw: order.append("continue"))
    mocker.patch.object(client.debugger, "pause", side_effect=lambda: order.append("pause"))

    client.server._handle_message(
        client.server._client, {"seq": 1, "type": "request", "command": "continue", "arguments": {}}
    )
    client.server._handle_message(
        client.server._client, {"seq": 2, "type": "request", "command": "pause", "arguments": {}}
    )
    client.server._waiting_requests.put(None)
    client.server._request_loop()

    assert order == ["continue", "pause"]


def test_monitor_close_clears_sys_monitoring_callbacks():
    """PythonMonitor.close() and watch(False, False) unregister callbacks before freeing DEBUGGER_ID."""

    import sys

    from renpy.debugger.monitor import TOOL_ID, PythonMonitor

    monitor = PythonMonitor(lambda _fn: False, lambda _f, _l: False, lambda _f, _e: None)
    monitor.watch(True, True)
    try:
        assert sys.monitoring.get_tool(TOOL_ID) == "Ren'Py"
        assert sys.monitoring.register_callback(TOOL_ID, sys.monitoring.events.LINE, monitor._line) == monitor._line
        monitor.watch(False, False)
        assert sys.monitoring.get_tool(TOOL_ID) is None
        assert sys.monitoring.register_callback(TOOL_ID, sys.monitoring.events.LINE, None) is None
        assert sys.monitoring.register_callback(TOOL_ID, sys.monitoring.events.RAISE, None) is None

        monitor.watch(True, True)
        assert sys.monitoring.get_tool(TOOL_ID) == "Ren'Py"
    finally:
        monitor.close()

    assert sys.monitoring.get_tool(TOOL_ID) is None
    assert sys.monitoring.register_callback(TOOL_ID, sys.monitoring.events.LINE, None) is None
    assert sys.monitoring.register_callback(TOOL_ID, sys.monitoring.events.RAISE, None) is None


def test_follow_line_stops_when_apply_edits_triggers_control(mocker):
    """followLine returns remote.CONTROL immediately if apply_edits reloads the game."""

    from renpy.debugger import requests

    debugger = SimpleNamespace(
        call_unstopped=lambda fn, *args: fn(*args),
        apply_edits=mocker.Mock(),
        follow_line=mocker.Mock(return_value=True),
    )
    mocker.patch.object(remote, "run", side_effect=[remote.CONTROL])

    assert requests.follow_line(debugger, {"file": "game/script.rpy", "line": 3}) is remote.CONTROL
    debugger.follow_line.assert_not_called()


def test_unaccepted_idle_client_closes_after_timeout(game, mocker):
    """Idle sockets that never send initialize are closed so they cannot exhaust MAX_CLIENTS."""

    mocker.patch.object(dap_server, "UNACCEPTED_CLIENT_TIMEOUT", 0.05)
    server = dap_server.DAPServer(game.debugger, port=0)
    assert server.start()
    try:
        sock = socket.create_connection(("127.0.0.1", server.port), timeout=2.0)
        try:
            sock.settimeout(2.0)
            assert sock.recv(16) == b""
        finally:
            sock.close()
    finally:
        server.stop()


def test_disconnect_clears_client_before_queued_requests_run(client):
    """Disconnecting clears _client immediately so already-queued requests cannot run post-detach."""

    server_sock = client.server._client
    client.server._waiting_requests.put((
        server_sock,
        {"seq": 2, "type": "request", "command": "setBreakpoints", "arguments": {"source": {"path": "game/script.rpy"}, "breakpoints": [{"line": 1}]}},
        {"source": {"path": "game/script.rpy"}, "breakpoints": [{"line": 1}]},
    ))
    client.server._handle_message(
        server_sock,
        {"seq": 1, "type": "request", "command": "disconnect", "arguments": {}},
    )

    assert client.server._client is None
    client.server._waiting_requests.put(None)
    client.server._request_loop()
    assert not client.debugger.breakpoint_manager.has_breakpoints()


def test_unpaged_store_scope_returns_more_than_max_items(monkeypatch):
    """Unpaged Store Variables requests (used by VS Code inline values) are not truncated at MAX_ITEMS."""

    import renpy
    from renpy.debugger.variables import MAX_ITEMS, VariableInspector

    for i in range(MAX_ITEMS + 25):
        monkeypatch.setitem(renpy.store.__dict__, f"zz_test_var_{i:03d}", i)
    inspector = VariableInspector()

    store_vars = inspector.get_variables(inspector.SCOPE_STORE)
    names = {v["name"] for v in store_vars}
    assert f"zz_test_var_{MAX_ITEMS + 24:03d}" in names
    assert "..." not in names

    globals_vars = inspector.get_variables(inspector.SCOPE_GLOBALS)
    assert len(globals_vars) == MAX_ITEMS + 1
    assert globals_vars[-1]["name"] == "..."


def test_pause_runs_immediately_while_main_thread_request_is_blocked(client, mocker):
    """Pause bypasses _waiting_requests when no resume is pending so blocked main-thread requests do not delay it."""

    paused = []
    mocker.patch.object(client.debugger, "pause", side_effect=lambda: paused.append(True))

    # Queue an unrelated main-thread request that has not been processed yet.
    client.server._handle_message(
        client.server._client, {"seq": 1, "type": "request", "command": "getSceneState", "arguments": {}}
    )
    client.server._handle_message(
        client.server._client, {"seq": 2, "type": "request", "command": "pause", "arguments": {}}
    )

    # Pause executed synchronously without running _request_loop().
    assert paused == [True]
    payload, _ = split_message(client.socket.recv(4096))
    assert payload is not None
    message = json.loads(payload)
    assert message["type"] == "response"
    assert message["command"] == "pause"
    assert message["success"] is True


def test_stop_emits_terminated_event_to_connected_client(client):
    """Stopping the DAP server sends a terminated event before closing the active client socket."""

    client.server.stop()

    buf = bytearray()
    events = []
    while True:
        chunk = client.socket.recv(4096)
        if not chunk:
            break
        buf.extend(chunk)
        while True:
            body, rest = split_message(buf)
            if body is None:
                break
            buf = bytearray(rest)
            events.append(json.loads(body.decode("utf-8")))

    assert any(m.get("type") == "event" and m.get("event") == "terminated" for m in events)
