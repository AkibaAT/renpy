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

import ast
import builtins
import inspect
import json
import os
import queue
import re
import socket
import threading
import time
import types
from functools import partial
from typing import ClassVar

import renpy

from . import remote, requests
from .core import DebuggerCore, StepMode
from .protocol import (
    DEBUGGER_CAPABILITIES,
    DAPResponse,
    create_event,
    create_response,
)
from .script_index import MAX_SCRIPT_READ_BYTES, is_allowed_script_path, normalize_path, read_regular_file

HEADER_FIELD = re.compile(rb"content-(?:length: *(?P<length>\d+) *|type:.*)", re.IGNORECASE)
MAX_HEADER_BYTES = 8 * 1024
MAX_CONTENT_LENGTH = 16 * 1024 * 1024
MAX_CLIENTS = 8
UNACCEPTED_CLIENT_TIMEOUT = 30.0

RENPY_COMPLETIONS = ("renpy", "persistent", "config", "store")

BUILTIN_COMPLETIONS = tuple(
    name
    for name in dir(builtins)
    if not name.startswith("_")
    and not (isinstance(val := getattr(builtins, name), type) and issubclass(val, BaseException))
)

_TRAILING_ATTR_RE = re.compile(r"(?:^|[\s(\[{,:;+\-*/%&|^~!=<>])([A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*)\.([A-Za-z_]\w*)?$")


def _in_unclosed_quote(text: str) -> bool:
    quote = None
    escaped = False
    for ch in text:
        if escaped:
            escaped = False
        elif quote is not None:
            if ch == "\\":
                escaped = True
            elif ch == quote:
                quote = None
        elif ch in ("'", '"'):
            quote = ch
    return quote is not None


def split_message(buffer):
    """
    Returns the first message body, or None, and the rest.
    """

    sep_index = buffer.find(b"\r\n\r\n", 0, MAX_HEADER_BYTES + 4)

    if sep_index == -1:
        if len(buffer) > MAX_HEADER_BYTES:
            raise ValueError("header too large")
        return None, buffer

    header = bytes(buffer[:sep_index])
    body_start = sep_index + 4
    length = None

    for line in header.split(b"\r\n"):
        field = HEADER_FIELD.fullmatch(line)

        # HTTP requests have other fields.
        if field is None:
            raise ValueError(f"unexpected header {line[:80]!r}")

        if field["length"]:
            if length is not None:
                raise ValueError("duplicate Content-Length header")
            length = int(field["length"])

    if length is None:
        raise ValueError("no Content-Length header")

    if length > MAX_CONTENT_LENGTH:
        raise ValueError(f"Content-Length too large: {length}")

    if len(buffer) - body_start < length:
        return None, buffer

    body_end = body_start + length
    return bytes(buffer[body_start:body_end]), buffer[body_end:]


# Commands that inspect or run game code on the main thread.
# Startup handshake commands that do not touch game state (initialize, launch,
# attach, configurationDone) stay off this list so wait_for_client() does not
# deadlock while pumping remote.run_calls() for breakpoint commands.
MAIN_THREAD_COMMANDS = (
    "setBreakpoints",
    "setFunctionBreakpoints",
    "evaluate",
    "setVariable",
    "setExpression",
    "completions",
    "scopes",
    "variables",
    "stackTrace",
    "exceptionInfo",
    "dataBreakpointInfo",
    "setDataBreakpoints",
    "stepBack",
    "next",
    "stepIn",
    "stepOut",
    "gotoTargets",
    "goto",
)

# Commands serialized on the request thread without wrapping in remote.run(),
# so pipelined commands (e.g. setBreakpoints + configurationDone, or
# setVariable + continue + pause) execute in order without deadlocking while
# the main thread is paused or waiting in wait_for_client().
QUEUED_COMMANDS = (
    "configurationDone",
    "setExceptionBreakpoints",
    "continue",
    "pause",
)

# Commands that resume execution; a pipelined pause waits behind them.
RESUME_COMMANDS = (
    "continue",
    "next",
    "stepIn",
    "stepOut",
    "stepBack",
)


class DAPServer:
    """
    Turns the requests of a client into debugger calls.
    """

    def __init__(self, debugger: DebuggerCore, port: int = 5678):
        self.debugger = debugger
        self.port = port

        self._socket: socket.socket | None = None
        self._client: socket.socket | None = None

        self._running = False
        self._server_thread: threading.Thread | None = None
        self._request_thread: threading.Thread | None = None
        self._client_slots = threading.Semaphore(MAX_CLIENTS)

        self._lock = threading.Lock()
        self._seq = 1

        # Set once a client has sent its breakpoints.
        self._client_ready = threading.Event()
        self._client_wait_wake = threading.Event()

        # Events and responses come from different threads.
        self._send_lock = threading.Lock()

        # Requests that wait for the game, with their client.
        self._waiting_requests: queue.SimpleQueue = queue.SimpleQueue()
        self._pending_resumes = 0

        # Every blocking operation checks this.
        self._shutdown_event = threading.Event()

        # DAP defaults to 1-based columns unless the client opts into 0-based.
        self._columns_start_at_1 = True

    def start(self) -> bool:
        """
        Starts the DAP server and returns whether it bound.
        """

        try:
            self._socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            if os.name == "nt":
                exclusive = getattr(socket, "SO_EXCLUSIVEADDRUSE", None)
                if exclusive is not None:
                    self._socket.setsockopt(socket.SOL_SOCKET, exclusive, 1)
            else:
                self._socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            self._socket.bind(("127.0.0.1", self.port))
            self.port = self._socket.getsockname()[1]
            self._socket.listen(5)
            self._socket.settimeout(1.0)

            self._running = True
            self._server_thread = threading.Thread(target=self._server_loop, daemon=True)
            self._server_thread.start()
            self._request_thread = threading.Thread(target=self._request_loop, daemon=True)
            self._request_thread.start()

            self._log(f"DAP server listening on port {self.port}")
            return True

        except Exception as e:
            if self._socket is not None:
                try:
                    self._socket.close()
                except OSError:
                    pass
                self._socket = None
            self._log(f"Failed to start DAP server: {e}", force=True)
            return False

    def request_shutdown(self) -> None:
        """
        Signals waiting loops that the game is shutting down.
        """

        self._shutdown_event.set()
        self._client_ready.set()
        self._client_wait_wake.set()

    def stop(self) -> None:
        """
        Stops at once, closing sockets to unblock the threads.
        """

        self.request_shutdown()
        self._running = False

        self._waiting_requests.put(None)

        terminated = create_event(self._next_seq(), "terminated").to_wire()
        with self._send_lock:
            client = self._client
            if client is not None:
                try:
                    client.sendall(terminated)
                except OSError:
                    pass
            self._client = None

        if client:
            try:
                client.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                client.close()
            except OSError:
                pass

        if self._socket:
            try:
                self._socket.close()
            except OSError:
                pass
            self._socket = None

        server_thread = self._server_thread
        request_thread = self._request_thread
        self._server_thread = None
        self._request_thread = None

        current = threading.current_thread()
        for thread in (server_thread, request_thread):
            if thread is not None and thread is not current:
                if thread is request_thread and current is threading.main_thread():
                    with remote.calls_lock:
                        has_pending_calls = bool(remote.calls) or remote._running_depth > 0
                    if has_pending_calls:
                        continue
                thread.join(timeout=1.0)

        self._log("DAP server stopped")

    def wait_for_client(self, timeout: float | None = None) -> bool:
        """
        Waits for a client's breakpoints and returns false without one.
        """

        self._log("Waiting for debug client connection...")

        deadline = None if timeout is None else time.monotonic() + timeout

        on_main = threading.current_thread() is threading.main_thread()
        remote.add_wake_event(self._client_wait_wake)
        try:
            while not self._shutdown_event.is_set():
                self._client_wait_wake.clear()
                if on_main:
                    if renpy.display.interface is not None:
                        try:
                            renpy.pygame.event.pump()
                        except (AttributeError, renpy.pygame.error):
                            pass
                    remote.run_calls()

                if self._client_ready.is_set():
                    if self._shutdown_event.is_set():
                        self._log("Shutdown requested while waiting for client")
                        return False
                    self._log("Debug client connected, resuming execution")
                    return True

                remaining = 0.02 if deadline is None else min(0.02, deadline - time.monotonic())
                if remaining <= 0:
                    self._log("Timeout waiting for debug client")
                    return False

                self._client_wait_wake.wait(timeout=remaining)
        finally:
            remote.remove_wake_event(self._client_wait_wake)

        self._log("Shutdown requested while waiting for client")
        return False

    def _server_loop(self) -> None:
        while self._running and self._socket and not self._shutdown_event.is_set():
            try:
                client, addr = self._socket.accept()

                # The server can stop during the wait.
                if self._shutdown_event.is_set():
                    try:
                        client.close()
                    except OSError:
                        pass
                    break

                if not self._client_slots.acquire(blocking=False):
                    try:
                        client.close()
                    except OSError:
                        pass
                    continue

                try:
                    client.settimeout(0.5)
                    threading.Thread(target=self._client_loop, args=(client, addr), daemon=True).start()
                except (OSError, RuntimeError):
                    try:
                        client.close()
                    except OSError:
                        pass
                    self._client_slots.release()
                    continue

            except TimeoutError:
                continue
            except Exception as e:
                if self._running and not self._shutdown_event.is_set():
                    self._log(f"Server error: {e}", force=True)
                break

    def _recv_chunk(self, client: socket.socket) -> bytes | None:
        try:
            data = client.recv(4096)
        except TimeoutError:
            return b""
        except OSError:
            return None

        return data or None

    def _process_buffer(
        self, client: socket.socket, addr: tuple, buffer: bytearray, accepted: bool
    ) -> tuple[bytearray, bool]:
        while not self._shutdown_event.is_set():
            body, rest = split_message(buffer)
            if body is None:
                break
            buffer = rest

            message = json.loads(body)

            if not isinstance(message, dict):
                self._log(f"Ignoring non-object DAP message: {type(message).__name__}")
                continue

            if not accepted:
                is_request = message.get("type") == "request" and isinstance(message.get("command"), str)
                if not is_request:
                    self._log(f"Ignoring non-request before accept from {addr}")
                    continue
                cmd = message.get("command")
                if cmd != "initialize":
                    self._log(f"Ignoring uninitialized message from {addr}: {cmd!r}")
                    continue
                self._accept_client(client, addr)
                accepted = True

            self._handle_message(client, message)

        return buffer, accepted

    def _client_loop(self, client: socket.socket, addr: tuple) -> None:
        buffer = bytearray()
        accepted = False
        connected_at = time.monotonic()

        try:
            while self._running and not self._shutdown_event.is_set():
                if accepted and self._client is not client:
                    break
                if not accepted and (time.monotonic() - connected_at) >= UNACCEPTED_CLIENT_TIMEOUT:
                    self._log(f"Closing idle unaccepted client from {addr}")
                    break

                data = self._recv_chunk(client)
                if data is None:
                    break

                if data:
                    buffer.extend(data)
                    buffer, accepted = self._process_buffer(client, addr, buffer, accepted)

        except Exception as e:
            if not self._shutdown_event.is_set():
                self._log(f"Client error: {e}", force=True)
        finally:
            try:
                client.close()
            except OSError:
                pass

            with self._lock:
                detached = False
                with self._send_lock:
                    if self._client is client:
                        self._client = None
                        detached = True

                if detached:
                    self._client_ready.clear()
                    self._log("Client disconnected")
                    self.debugger.detach()
            self._client_slots.release()

    def _accept_client(self, client: socket.socket, addr: tuple) -> None:
        """
        Makes a connection the client, replacing the previous one.
        """

        self._log(f"Client connected from {addr}")

        with self._lock:
            self._client_ready.clear()
            with self._send_lock:
                previous = self._client
                self._client = client

            if previous:
                self.debugger.detach()
                try:
                    previous.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                try:
                    previous.close()
                except OSError:
                    pass

    def _handle_message(self, client: socket.socket | None, message) -> None:
        msg_type = message.get("type")

        if msg_type == "request":
            self._handle_request(message, client)
        else:
            self._log(f"Unknown message type: {msg_type}")

    HANDLERS: ClassVar[dict[str, str]] = {
        "initialize": "_handle_initialize",
        "launch": "_handle_launch",
        "attach": "_handle_attach",
        "configurationDone": "_handle_configuration_done",
        "setBreakpoints": "_handle_set_breakpoints",
        "setFunctionBreakpoints": "_handle_set_function_breakpoints",
        "setExceptionBreakpoints": "_handle_set_exception_breakpoints",
        "exceptionInfo": "_handle_exception_info",
        "threads": "_handle_threads",
        "stackTrace": "_handle_stack_trace",
        "scopes": "_handle_scopes",
        "variables": "_handle_variables",
        "setVariable": "_handle_set_variable",
        "dataBreakpointInfo": "_handle_data_breakpoint_info",
        "setDataBreakpoints": "_handle_set_data_breakpoints",
        "continue": "_handle_continue",
        "pause": "_handle_pause",
        "next": "_handle_next",
        "stepIn": "_handle_step_in",
        "stepOut": "_handle_step_out",
        "stepBack": "_handle_step_back",
        "reverseContinue": "_handle_reverse_continue",
        "gotoTargets": "_handle_goto_targets",
        "goto": "_handle_goto",
        "disconnect": "_handle_disconnect",
        "terminate": "_handle_terminate",
        "evaluate": "_handle_evaluate",
        "setExpression": "_handle_set_expression",
        "completions": "_handle_completions",
        "source": "_handle_source",
    }

    @property
    def is_connected(self) -> bool:
        return self._client is not None

    def _get_handler(self, command: str):
        method_name = self.HANDLERS.get(command)
        return getattr(self, method_name) if method_name else None

    def _handle_request(self, request, client: socket.socket | None = None) -> None:
        command = request.get("command", "")
        if not isinstance(command, str):
            self._log(f"Invalid command type: {type(command).__name__}")
            self._send_message(self._error_response(request, "Invalid command"), expected_client=client)
            return

        if client is not None and command != "initialize" and self._client is not client:
            return

        args = request.get("arguments")
        if not isinstance(args, dict):
            args = {}

        self._log(f"Handling request: {command}")

        if command == "pause":
            with self._lock:
                should_queue = self._pending_resumes > 0
            if should_queue:
                target = self._client if client is None else client
                self._waiting_requests.put((target, request, args))
                return
            try:
                response = self._handle_pause(request, args)
                self._send_message(response, expected_client=client)
            except Exception as e:
                self._log(f"Error handling pause: {e}", force=True)
                self._send_message(self._error_response(request, str(e)), expected_client=client)
            return

        if command in requests.REQUESTS or command in MAIN_THREAD_COMMANDS or command in QUEUED_COMMANDS:
            if command in RESUME_COMMANDS:
                with self._lock:
                    self._pending_resumes += 1
            target = self._client if client is None else client
            self._waiting_requests.put((target, request, args))
            return

        handler = self._get_handler(command)
        if handler:
            try:
                if command in ("initialize", "terminate", "disconnect"):
                    response = handler(request, args, client)
                else:
                    response = handler(request, args)
                if response is not None:
                    self._send_message(response, expected_client=client)
            except Exception as e:
                self._log(f"Error handling {command}: {e}", force=True)
                self._send_message(self._error_response(request, str(e)), expected_client=client)
        else:
            self._log(f"Unknown command: {command}")
            self._send_message(self._error_response(request, f"Unknown command: {command}"), expected_client=client)

    def _control_exception_body(self, command: str):
        if command == "evaluate":
            return {"result": "OK", "variablesReference": 0}
        if command in ("setVariable", "setExpression"):
            return {"value": "OK", "variablesReference": 0}
        if command == "completions":
            return {"targets": []}
        if command == "variables":
            return {"variables": []}
        if command == "scopes":
            return {"scopes": []}
        if command == "gotoTargets":
            return {"targets": []}
        if command == "exceptionInfo":
            return {"exceptionId": "control", "description": "Control flow changed", "breakMode": "never"}
        if command == "dataBreakpointInfo":
            return {"dataId": None, "description": "Unavailable during control transfer"}
        if command == "stackTrace":
            return {"stackFrames": [], "totalFrames": 0}
        if command == "setDataBreakpoints":
            return {"breakpoints": []}
        return {"success": True}

    def _request_loop(self) -> None:
        for item in iter(self._waiting_requests.get, None):
            client, request, arguments = item
            command = request["command"]

            try:
                if client is not None and self._client is not client:
                    continue

                try:
                    if command in MAIN_THREAD_COMMANDS:
                        handler = partial(self._get_handler(command), request, arguments)
                        response = remote.run(partial(self.debugger.call_unstopped, handler))
                    elif command in QUEUED_COMMANDS:
                        response = self._get_handler(command)(request, arguments)
                    else:
                        response = self._success_response(request, requests.handle(self.debugger, command, arguments))

                    # A Ren'Py control exception fired and execution moved on.
                    if response is remote.CONTROL:
                        response = self._success_response(request, self._control_exception_body(command))
                except Exception as e:
                    self._log(f"{command} failed: {e!r}")
                    response = self._error_response(request, str(e))

                self._send_message(response, expected_client=client)
            finally:
                if command in RESUME_COMMANDS:
                    with self._lock:
                        self._pending_resumes = max(0, self._pending_resumes - 1)

    def _send_message(self, message, expected_client: socket.socket | None = None) -> None:
        failed_client = None
        try:
            data = message.to_wire()
            with self._send_lock:
                if self._client is None:
                    return
                if expected_client is not None and self._client is not expected_client:
                    return
                try:
                    self._client.sendall(data)
                except OSError as e:
                    self._log(f"Send error: {e}")
                    failed_client = self._client
                    self._client = None
        except OSError as e:
            self._log(f"Send error: {e}")
            return

        if failed_client is not None:
            try:
                failed_client.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                failed_client.close()
            except OSError:
                pass
            with self._lock:
                if self._client is None:
                    self._client_ready.clear()
                    self.debugger.detach()

    def send_event(self, event: str, body=None, expected_client: socket.socket | None = None) -> None:
        evt = create_event(self._next_seq(), event, body)
        self._send_message(evt, expected_client=expected_client)

    def _next_seq(self) -> int:
        with self._lock:
            seq = self._seq
            self._seq += 1
            return seq

    def _success_response(self, request, body=None) -> DAPResponse:
        return create_response(request, self._next_seq(), success=True, body=body)

    def _error_response(self, request, message: str) -> DAPResponse:
        return create_response(request, self._next_seq(), success=False, message=message)

    def _log(self, message: str, force: bool = False) -> None:
        try:
            if renpy.display.log is not None:
                renpy.display.log.write("[DAP] %s", message)
        except (AttributeError, OSError):
            pass

        if force:
            print(f"[DAP] {message}")

    def _handle_initialize(
        self, request: dict, args: dict, client: socket.socket | None = None
    ) -> DAPResponse | None:
        with self._lock:
            if client is not None and self._client is not client:
                return None
            self._columns_start_at_1 = bool(args.get("columnsStartAt1", True))
            self.debugger.attach(self)

        response = self._success_response(request, DEBUGGER_CAPABILITIES)
        self._send_message(response, expected_client=client)
        self.send_event("initialized", expected_client=client)

        return None

    def _handle_launch(self, request: dict, _args: dict) -> DAPResponse:
        return self._success_response(request)

    def _handle_attach(self, request: dict, _args: dict) -> DAPResponse:
        # The debugger already attached during initialize.
        return self._success_response(request)

    def _handle_configuration_done(self, request: dict, _args: dict) -> DAPResponse:
        self._client_ready.set()
        self._client_wait_wake.set()
        return self._success_response(request)

    def _handle_set_breakpoints(self, request: dict, args: dict) -> DAPResponse:
        source = args.get("source")
        if source is not None and not isinstance(source, dict):
            return self._error_response(request, "source must be an object")
        path = (source or {}).get("path") or ""
        if not isinstance(path, str):
            return self._error_response(request, "source.path must be a string")
        breakpoints = args.get("breakpoints") or []
        if not isinstance(breakpoints, list):
            return self._error_response(request, "breakpoints must be a list")

        bps = self.debugger.set_breakpoints(path, breakpoints)
        return self._success_response(request, {"breakpoints": [bp.to_dap() for bp in bps]})

    def _handle_set_function_breakpoints(self, request: dict, args: dict) -> DAPResponse:
        breakpoints_data = args.get("breakpoints") or []
        if not isinstance(breakpoints_data, list):
            return self._error_response(request, "breakpoints must be a list")
        verified = self.debugger.set_function_breakpoints(breakpoints_data)
        return self._success_response(request, {"breakpoints": verified})

    def _handle_set_exception_breakpoints(self, request: dict, args: dict) -> DAPResponse:
        filters = args.get("filters") or []
        if not isinstance(filters, list):
            return self._error_response(request, "filters must be a list")
        break_on_raised = "raised" in filters
        break_on_uncaught = "uncaught" in filters
        self.debugger.set_exception_breakpoints(break_on_raised, break_on_uncaught)
        return self._success_response(request)

    def _handle_exception_info(self, request: dict, _args: dict) -> DAPResponse:
        exc_info = self.debugger.get_exception_info()
        if exc_info:
            return self._success_response(request, exc_info)
        return self._success_response(
            request,
            {
                "exceptionId": "unknown",
                "description": "No exception information available",
                "breakMode": "never",
            },
        )

    def _handle_threads(self, request: dict, _args: dict) -> DAPResponse:
        # Ren'Py scripts run on one thread.
        return self._success_response(
            request,
            {
                "threads": [
                    {"id": 1, "name": "Main Thread"},
                ]
            },
        )

    def _handle_stack_trace(self, request: dict, args: dict) -> DAPResponse:
        frames = self.debugger.get_stack_trace()
        start = 0 if args.get("startFrame") is None else args["startFrame"]
        levels = 0 if args.get("levels") is None else args["levels"]
        if (
            not isinstance(start, int)
            or isinstance(start, bool)
            or not isinstance(levels, int)
            or isinstance(levels, bool)
            or start < 0
            or levels < 0
        ):
            return self._error_response(request, "Frame offset and count must be nonnegative integers")
        return self._success_response(
            request,
            {
                "stackFrames": frames[start : start + levels if levels else None],
                "totalFrames": len(frames),
            },
        )

    def _handle_scopes(self, request: dict, args: dict) -> DAPResponse:
        frame_id = args.get("frameId")
        if frame_id is not None and (not isinstance(frame_id, int) or isinstance(frame_id, bool)):
            return self._error_response(request, "frameId must be an integer")
        scopes = self.debugger.get_scopes(frame_id)
        return self._success_response(request, {"scopes": scopes})

    def _handle_variables(self, request: dict, args: dict) -> DAPResponse:
        ref = 0 if args.get("variablesReference") is None else args["variablesReference"]
        if not isinstance(ref, int) or isinstance(ref, bool):
            return self._error_response(request, "variablesReference must be an integer")
        start = 0 if args.get("start") is None else args["start"]
        count = 0 if args.get("count") is None else args["count"]
        if (
            not isinstance(start, int)
            or isinstance(start, bool)
            or not isinstance(count, int)
            or isinstance(count, bool)
            or start < 0
            or count < 0
        ):
            return self._error_response(request, "Variable offset and count must be nonnegative integers")

        page = None
        if args.get("start") is not None or args.get("count") is not None:
            page = slice(start, start + count if count else None)
        variables = self.debugger.get_variables(ref, args.get("filter"), page)
        return self._success_response(request, {"variables": variables})

    def _handle_set_variable(self, request: dict, args: dict) -> DAPResponse:
        reference = args.get("variablesReference", 0)
        name = args.get("name", "")
        value = args.get("value", "")
        if not isinstance(reference, int) or isinstance(reference, bool):
            return self._error_response(request, "variablesReference must be an integer")
        if not isinstance(name, str) or not isinstance(value, str):
            return self._error_response(request, "name and value must be strings")

        result = self.debugger.set_variable(reference, name, value)

        if result.get("success"):
            return self._success_response(
                request,
                {
                    "value": result.get("value", ""),
                    "type": result.get("type", ""),
                    "variablesReference": result.get("variablesReference", 0),
                    "namedVariables": result.get("namedVariables", 0),
                    "indexedVariables": result.get("indexedVariables", 0),
                },
            )
        return self._error_response(request, result.get("message", "Failed to set variable"))

    def _handle_data_breakpoint_info(self, request: dict, args: dict) -> DAPResponse:
        name = args.get("name", "")
        variables_reference = args.get("variablesReference", 0)

        info = self.debugger.get_data_breakpoint_info(name, variables_reference)

        return self._success_response(request, info)

    def _handle_set_data_breakpoints(self, request: dict, args: dict) -> DAPResponse:
        breakpoints = args.get("breakpoints", [])

        verified = self.debugger.set_data_breakpoints(breakpoints)

        return self._success_response(request, {"breakpoints": verified})

    def _handle_continue(self, request: dict, _args: dict) -> DAPResponse:
        self.debugger.resume(emit_event=False)
        return self._success_response(request, {"allThreadsContinued": True})

    def _handle_pause(self, request: dict, _args: dict) -> DAPResponse:
        self.debugger.pause()
        return self._success_response(request)

    def _handle_next(self, request: dict, _args: dict) -> DAPResponse:
        self.debugger.step(StepMode.OVER)
        return self._success_response(request)

    def _handle_step_in(self, request: dict, _args: dict) -> DAPResponse:
        self.debugger.step(StepMode.INTO)
        return self._success_response(request)

    def _handle_step_out(self, request: dict, _args: dict) -> DAPResponse:
        self.debugger.step(StepMode.OUT)
        return self._success_response(request)

    def _handle_step_back(self, request: dict, _args: dict) -> DAPResponse:
        self.debugger.step_back()
        return self._success_response(request)

    def _handle_reverse_continue(self, request: dict, _args: dict) -> DAPResponse:
        return self._error_response(
            request, "Reverse continue is unavailable; use stepBack to roll back one checkpoint"
        )

    def _handle_goto_targets(self, request: dict, args: dict) -> DAPResponse:
        source = args.get("source")
        if source is not None and not isinstance(source, dict):
            return self._error_response(request, "source must be an object")
        path = (source or {}).get("path", "")
        if not isinstance(path, str):
            return self._error_response(request, "source.path must be a string")

        targets = self.debugger.get_goto_targets(path)
        return self._success_response(request, {"targets": targets})

    def _handle_goto(self, request: dict, args: dict) -> DAPResponse:
        target_id = args.get("targetId", 0)
        if not isinstance(target_id, int) or isinstance(target_id, bool):
            return self._error_response(request, "targetId must be an integer")
        label_name = self.debugger.get_goto_label(target_id)
        if label_name is None:
            return self._error_response(request, f"Target {target_id} not found")

        if self.debugger.jump_to_label(label_name):
            return self._success_response(request)

        return self._error_response(request, f"Failed to jump to '{label_name}'")

    def _handle_disconnect(
        self, request: dict, args: dict, client: socket.socket | None = None
    ) -> DAPResponse | None:
        if args.get("terminateDebuggee"):
            return self._handle_terminate(request, args, client)
        with self._lock:
            if client is not None and self._client is not client:
                return None
            self._client_ready.clear()
        self._send_message(self._success_response(request), expected_client=client)
        with self._lock:
            with self._send_lock:
                if client is None or self._client is client:
                    self._client = None
            self.debugger.detach()
        return None

    def _handle_terminate(
        self, request: dict, _args: dict, client: socket.socket | None = None
    ) -> DAPResponse | None:
        if client is not None and self._client is not client:
            return None
        self._send_message(self._success_response(request), expected_client=client)
        self.debugger.terminate()
        return None

    def _handle_evaluate(self, request: dict, args: dict) -> DAPResponse:
        expression = args.get("expression", "")
        context = args.get("context", "watch")

        debugger = self.debugger
        frame = debugger.get_frame(args.get("frameId"))

        try:
            try:
                result = debugger.evaluate(expression, frame)
            except SyntaxError:
                if context != "repl":
                    raise

                debugger.execute(expression, frame)
                return self._success_response(
                    request,
                    {
                        "result": "OK",
                        "type": "statement",
                        "variablesReference": 0,
                    },
                )

            var_info = debugger.variable_inspector.format_variable(expression, result)

            return self._success_response(
                request,
                {
                    "result": var_info["value"],
                    "type": var_info["type"],
                    "variablesReference": var_info["variablesReference"],
                    "namedVariables": var_info.get("namedVariables", 0),
                    "indexedVariables": var_info.get("indexedVariables", 0),
                },
            )

        except (*renpy.game.CONTROL_EXCEPTIONS, renpy.display.core.EndInteraction):
            raise
        except Exception as e:

            if context == "hover":
                return self._success_response(
                    request,
                    {
                        "result": "",
                        "variablesReference": 0,
                    },
                )
            return self._success_response(
                request,
                {
                    "result": f"Error: {e}",
                    "type": "error",
                    "variablesReference": 0,
                },
            )

    def _handle_set_expression(self, request: dict, args: dict) -> DAPResponse:
        expression = args.get("expression", "")
        value = args.get("value", "")

        if not expression:
            return self._error_response(request, "No expression provided")

        try:
            debugger = self.debugger
            frame = debugger.get_frame(args.get("frameId"))

            new_value = debugger.set_expression(expression, value, frame)
            var_info = debugger.variable_inspector.format_variable(expression, new_value)

            return self._success_response(
                request,
                {
                    "value": var_info["value"],
                    "type": var_info["type"],
                    "variablesReference": var_info["variablesReference"],
                    "namedVariables": var_info.get("namedVariables", 0),
                    "indexedVariables": var_info.get("indexedVariables", 0),
                },
            )

        except (*renpy.game.CONTROL_EXCEPTIONS, renpy.display.core.EndInteraction):
            raise
        except Exception as e:
            return self._error_response(request, f"Failed to set expression: {e}")

    def _handle_completions(self, request, args):
        text = args.get("text", "")
        column = args.get("column")
        if not isinstance(text, str):
            return self._error_response(request, "text must be a string")
        if column is not None and (not isinstance(column, int) or isinstance(column, bool)):
            return self._error_response(request, "column must be an integer")
        frame_id = args.get("frameId")
        if frame_id is not None and (not isinstance(frame_id, int) or isinstance(frame_id, bool)):
            return self._error_response(request, "frameId must be an integer")
        if column is None:
            text_to_cursor = text
        else:
            index = max(0, column - 1) if self._columns_start_at_1 else max(0, column)
            text_to_cursor = text[:index]

        targets = []

        try:
            frame = self.debugger.get_frame(frame_id)
            if _in_unclosed_quote(text_to_cursor):
                targets = []
            elif _TRAILING_ATTR_RE.search(text_to_cursor):
                targets = self._get_attribute_completions(text_to_cursor, frame)
            elif text_to_cursor.endswith(".") or re.search(r"[)\]]\.[A-Za-z_]\w*$", text_to_cursor):
                targets = []
            else:
                end = len(text_to_cursor)
                start = end
                while start and (text_to_cursor[start - 1].isalnum() or text_to_cursor[start - 1] == "_"):
                    start -= 1
                prefix_lower = text_to_cursor[start:end].lower()

                frame_locals = frame.f_locals if frame is not None else {}
                targets = [
                    {"label": name, "type": self._completion_type(value)}
                    for name, value in frame_locals.items()
                    if not name.startswith("_") and name.lower().startswith(prefix_lower)
                ]
                for name in dir(renpy.store):
                    if name.startswith("_") or not name.lower().startswith(prefix_lower):
                        continue
                    try:
                        value = getattr(renpy.store, name)
                    except (*renpy.game.CONTROL_EXCEPTIONS, renpy.display.core.EndInteraction):
                        raise
                    except Exception:
                        continue
                    targets.append({"label": name, "type": self._completion_type(value)})
                targets.extend(
                    {"label": name, "type": "module"}
                    for name in RENPY_COMPLETIONS
                    if name.lower().startswith(prefix_lower)
                )
                targets.extend(
                    {"label": name, "type": self._completion_type(getattr(builtins, name))}
                    for name in BUILTIN_COMPLETIONS
                    if name.lower().startswith(prefix_lower)
                )
        except (*renpy.game.CONTROL_EXCEPTIONS, renpy.display.core.EndInteraction):
            raise
        except Exception as e:
            self._log(f"Error getting completions: {e}")

        seen = set()
        unique = []
        for target in targets:
            label = target["label"]
            if label not in seen:
                seen.add(label)
                unique.append(target)

        targets = sorted(unique, key=lambda x: x["label"])[:50]

        return self._success_response(request, {"targets": targets})

    @staticmethod
    def _completion_type(value, attribute=False):
        if isinstance(value, type):
            return "class"
        if callable(value) or isinstance(value, (classmethod, staticmethod)):
            return "method" if attribute else "function"
        return "property" if attribute else "variable"

    @staticmethod
    def _resolve_safe_expr(expr: str, frame):
        tree = ast.parse(expr, mode="eval").body

        def resolve(node):
            if isinstance(node, ast.Name):
                if frame is not None:
                    if node.id in frame.f_locals:
                        return frame.f_locals[node.id]
                    if node.id in frame.f_globals:
                        return frame.f_globals[node.id]
                if node.id in renpy.store.__dict__:
                    return renpy.store.__dict__[node.id]
                if node.id in builtins.__dict__:
                    return builtins.__dict__[node.id]
                if node.id == "store":
                    return renpy.store
                raise NameError(node.id)
            if isinstance(node, ast.Attribute):
                obj = resolve(node.value)
                if isinstance(obj, renpy.defaultstore._Config):
                    return getattr(renpy.config, node.attr)
                if isinstance(obj, renpy.python.StoreModule):
                    if node.attr in obj.__dict__:
                        return obj.__dict__[node.attr]
                    raise AttributeError(node.attr)
                value = inspect.getattr_static(obj, node.attr)
                if isinstance(value, types.MemberDescriptorType):
                    return value.__get__(obj, type(obj))
                if isinstance(value, (property, types.GetSetDescriptorType)) or (
                    hasattr(type(value), "__get__") and not callable(value)
                ):
                    raise AttributeError(node.attr)
                return value
            raise ValueError(f"Unsupported completion expression: {expr}")

        return resolve(tree)

    def _get_attribute_completions(self, text, frame):
        match = _TRAILING_ATTR_RE.search(text)
        if match is None:
            return []

        obj_expr = match.group(1)
        attr_prefix = (match.group(2) or "").lower()

        try:
            obj = self._resolve_safe_expr(obj_expr, frame)
            is_config = isinstance(obj, renpy.defaultstore._Config)
            names = renpy.config.__dict__.keys() if is_config else dir(obj)
        except (*renpy.game.CONTROL_EXCEPTIONS, renpy.display.core.EndInteraction):
            raise
        except Exception as e:
            self._log(f"Error getting attribute completions: {e}")
            return []

        targets = []
        for name in names:
            if name.startswith("_") or not name.lower().startswith(attr_prefix):
                continue

            try:
                value = renpy.config.__dict__[name] if is_config else inspect.getattr_static(obj, name)
            except (*renpy.game.CONTROL_EXCEPTIONS, renpy.display.core.EndInteraction):
                raise
            except Exception:
                continue

            targets.append({"label": name, "type": self._completion_type(value, attribute=True)})

        return targets

    def _handle_source(self, request: dict, args: dict) -> DAPResponse:
        source = args.get("source")
        if source is not None and not isinstance(source, dict):
            return self._error_response(request, "source must be an object")
        path = (source or {}).get("path", "")

        if not isinstance(path, str) or not path:
            return self._error_response(request, "No source path provided")

        if not is_allowed_script_path(path):
            return self._error_response(request, "Access to source path is not allowed")

        resolved = normalize_path(path)
        if not os.path.exists(resolved):
            return self._error_response(request, f"Source file not found: {path}")

        data = read_regular_file(resolved)
        if data is None:
            return self._error_response(
                request, f"Source file is unreadable or exceeds maximum size of {MAX_SCRIPT_READ_BYTES} bytes"
            )

        try:
            return self._success_response(request, {"content": data.decode("utf-8-sig")})
        except UnicodeDecodeError as e:
            return self._error_response(request, f"Error reading source: {e}")
