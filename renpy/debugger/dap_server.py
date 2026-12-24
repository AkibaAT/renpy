# Copyright 2004-2025 Tom Rothamel <pytom@bishoujo.us>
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

"""Lets editors connect over the Debug Adapter Protocol."""

from __future__ import annotations

import json
import queue
import re
import socket
import threading
from functools import partial
from typing import Any, Optional, TYPE_CHECKING

from .protocol import (
    Event,
    DEBUGGER_CAPABILITIES,
    DAPResponse,
    create_response,
    create_event,
)
from .core import DebuggerCore, StepMode
from renpy import remote
from . import requests

if TYPE_CHECKING:
    pass

HEADER_FIELD = re.compile(rb"content-(?:length: *(?P<length>\d+)|type:.*)", re.IGNORECASE)


def split_message(buffer: bytes) -> tuple[Optional[bytes], bytes]:
    """Return the first message body, or None, and the rest."""
    header, separator, rest = buffer.partition(b"\r\n\r\n")

    if not separator:
        return None, buffer

    length = None

    for line in header.split(b"\r\n"):
        field = HEADER_FIELD.fullmatch(line)

        # HTTP requests have other fields.
        if field is None:
            raise ValueError(f"unexpected header {line[:80]!r}")

        if field["length"]:
            length = int(field["length"])

    if length is None:
        raise ValueError("no Content-Length header")

    if len(rest) < length:
        return None, buffer

    return rest[:length], rest[length:]


# Commands that run the game's code.
MAIN_THREAD_COMMANDS = ("evaluate", "setVariable", "setExpression")


class DAPServer:
    """Turns the requests of a client into debugger calls."""

    def __init__(self, debugger: DebuggerCore, port: int = 5678):
        self.debugger = debugger
        self.port = port

        self._socket: Optional[socket.socket] = None
        self._client: Optional[socket.socket] = None
        self._client_addr: Optional[tuple] = None

        self._running = False
        self._server_thread: Optional[threading.Thread] = None

        self._lock = threading.Lock()
        self._seq = 1

        # Set once a client has sent its breakpoints
        self._client_ready = threading.Event()

        # Events and responses come from different threads
        self._send_lock = threading.Lock()

        # Requests that wait for the game, with their client
        self._waiting_requests: queue.SimpleQueue = queue.SimpleQueue()

        # Every blocking operation checks this.
        self._shutdown_event = threading.Event()

    def start(self) -> bool:
        """
        Start the DAP server.

        Returns True if server started successfully.
        """
        try:
            self._socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            self._socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            self._socket.bind(("127.0.0.1", self.port))
            self._socket.listen(5)  # Allow pending connections to queue
            self._socket.settimeout(1.0)

            self._running = True
            self._server_thread = threading.Thread(target=self._server_loop, daemon=True)
            self._server_thread.start()
            threading.Thread(target=self._request_loop, daemon=True).start()

            self._log(f"DAP server listening on port {self.port}")
            return True

        except Exception as e:
            self._log(f"Failed to start DAP server: {e}")
            return False

    def stop(self) -> None:
        """Stop at once, closing sockets to unblock the threads."""
        # Signal shutdown FIRST - this unblocks all waiting operations
        self._shutdown_event.set()
        self._running = False

        self._client_ready.set()
        self._waiting_requests.put(None)

        if self._client:
            try:
                # Shutdown to unblock any recv() calls
                self._client.shutdown(socket.SHUT_RDWR)
            except Exception:
                pass
            try:
                self._client.close()
            except Exception:
                pass
            self._client = None

        if self._socket:
            try:
                self._socket.close()
            except Exception:
                pass
            self._socket = None

        # Don't wait for threads - immediate shutdown means immediate
        self._server_thread = None

        self._log("DAP server stopped")

    def wait_for_client(self, timeout: Optional[float] = None) -> bool:
        """Wait for a client's breakpoints, and return false without one."""
        self._log("Waiting for debug client connection...")

        if timeout is None:
            while not self._shutdown_event.is_set():
                if self._client_ready.wait(timeout=0.5):
                    self._log("Debug client connected, resuming execution")
                    return True
            self._log("Shutdown requested while waiting for client")
            return False
        else:
            start = __import__("time").time()
            remaining = timeout
            while remaining > 0 and not self._shutdown_event.is_set():
                wait_time = min(0.5, remaining)
                if self._client_ready.wait(timeout=wait_time):
                    self._log("Debug client connected, resuming execution")
                    return True
                remaining = timeout - (__import__("time").time() - start)

            if self._shutdown_event.is_set():
                self._log("Shutdown requested while waiting for client")
            else:
                self._log("Timeout waiting for debug client")
            return False

    def _server_loop(self) -> None:
        """Main server loop - accepts connections."""
        while self._running and self._socket and not self._shutdown_event.is_set():
            try:
                client, addr = self._socket.accept()

                # The server can stop during the wait.
                if self._shutdown_event.is_set():
                    try:
                        client.close()
                    except Exception:
                        pass
                    break

                client.settimeout(0.5)
                threading.Thread(target=self._client_loop, args=(client, addr), daemon=True).start()

            except socket.timeout:
                continue
            except Exception as e:
                if self._running and not self._shutdown_event.is_set():
                    self._log(f"Server error: {e}")
                break

    def _client_loop(self, client: socket.socket, addr: tuple) -> None:
        """Read a connection. Its first message makes it the client."""
        buffer = b""
        accepted = False

        try:
            while self._running and not self._shutdown_event.is_set():
                if accepted and self._client is not client:
                    break

                try:
                    data = client.recv(4096)
                except socket.timeout:
                    continue
                except OSError:
                    break

                if not data:
                    break

                buffer += data

                while not self._shutdown_event.is_set():
                    body, buffer = split_message(buffer)
                    if body is None:
                        break

                    message = json.loads(body)

                    if not accepted:
                        self._accept_client(client, addr)
                        accepted = True

                    self._handle_message(message)

        except Exception as e:
            if not self._shutdown_event.is_set():
                self._log(f"Client error: {e}")
        finally:
            client.close()

            if self._client is client:
                self._client = None
                self._log("Client disconnected")
                self.debugger.detach()

    def _accept_client(self, client: socket.socket, addr: tuple) -> None:
        """Make a connection the client, replacing the previous one."""
        self._log(f"Client connected from {addr}")

        previous = self._client
        self._client = client
        self._client_addr = addr

        if previous:
            previous.close()

    def _handle_message(self, message: dict[str, Any]) -> None:
        """Handle a DAP message."""
        msg_type = message.get("type")

        if msg_type == "request":
            self._handle_request(message)
        else:
            self._log(f"Unknown message type: {msg_type}")

    def _handle_request(self, request: dict[str, Any]) -> None:
        """Handle a DAP request."""
        command = request.get("command", "")
        args = request.get("arguments", {})

        self._log(f"Handling request: {command}")

        if command in requests.REQUESTS or command in MAIN_THREAD_COMMANDS:
            self._waiting_requests.put((self._client, request))
            return

        handler = getattr(self, f"_handle_{command}", None)
        if handler:
            try:
                response = handler(request, args)
                if response is not None:
                    self._send_response(response)
            except Exception as e:
                self._log(f"Error handling {command}: {e}")
                self._send_response(self._error_response(request, str(e)))
        else:
            self._log(f"Unknown command: {command}")
            self._send_response(self._error_response(request, f"Unknown command: {command}"))

    def _request_loop(self) -> None:
        """Answer the requests that a busy game can delay."""
        for client, request in iter(self._waiting_requests.get, None):
            command = request["command"]

            arguments = request.get("arguments") or {}

            try:
                if command in MAIN_THREAD_COMMANDS:
                    handler = partial(getattr(self, f"_handle_{command}"), request, arguments)
                    response = remote.run(partial(self.debugger.call_unstopped, handler))
                else:
                    response = self._success_response(request, requests.handle(self.debugger, command, arguments))

                # The code made the game continue elsewhere.
                if response is True:
                    response = self._success_response(request, {"result": "OK", "variablesReference": 0})
            except Exception as e:
                self._log(f"{command} failed: {e!r}")
                response = self._error_response(request, str(e))

            if client is self._client:
                self._send_response(response)

    def _send_response(self, response: DAPResponse) -> None:
        """Send a response to the client."""
        self._send_message(response)

    def _send_message(self, message: Any) -> None:
        """Send a DAP message to the client."""
        if not self._client:
            return

        try:
            data = message.to_wire()
            with self._send_lock:
                self._client.sendall(data)
        except Exception as e:
            self._log(f"Send error: {e}")

    def send_event(self, event: str, body: Optional[dict[str, Any]] = None) -> None:
        """Send an event to the client."""
        with self._lock:
            seq = self._seq
            self._seq += 1

        evt = create_event(seq, event, body)
        self._send_message(evt)

    def _next_seq(self) -> int:
        """Get the next sequence number."""
        with self._lock:
            seq = self._seq
            self._seq += 1
            return seq

    def _success_response(self, request: dict[str, Any], body: Optional[dict[str, Any]] = None) -> DAPResponse:
        """Create a success response."""
        return create_response(request, self._next_seq(), success=True, body=body)

    def _error_response(self, request: dict[str, Any], message: str) -> DAPResponse:
        """Create an error response."""
        return create_response(request, self._next_seq(), success=False, message=message)

    def _log(self, message: str, force: bool = False) -> None:
        """Print errors, and other messages if `force` is set."""
        try:
            import renpy

            if hasattr(renpy, "display") and hasattr(renpy.display, "log"):
                renpy.display.log.write(f"[DAP] {message}")
        except Exception:
            pass

        # Only print to console for errors or forced messages
        if force or message.startswith("Error") or "error" in message.lower():
            print(f"[DAP] {message}")

    # DAP Request Handlers

    def _handle_initialize(self, request: dict, args: dict) -> DAPResponse:
        """Handle initialize request."""
        self.debugger.attach(self)

        response = self._success_response(request, DEBUGGER_CAPABILITIES)
        self._send_response(response)
        self.send_event(Event.INITIALIZED)

        return None

    def _handle_launch(self, request: dict, args: dict) -> DAPResponse:
        """Accept a launch request, since the game already runs."""
        return self._success_response(request)

    def _handle_attach(self, request: dict, args: dict) -> DAPResponse:
        """Attach to the running game."""
        return self._success_response(request)

    def _handle_configurationDone(self, request: dict, args: dict) -> DAPResponse:
        """Handle configurationDone request."""
        self._client_ready.set()
        return self._success_response(request)

    def _handle_setBreakpoints(self, request: dict, args: dict) -> DAPResponse:
        """Handle setBreakpoints request."""
        source = args.get("source", {})
        path = source.get("path", "")
        breakpoints = args.get("breakpoints", [])

        bps = self.debugger.set_breakpoints(path, breakpoints)
        return self._success_response(request, {"breakpoints": [bp.to_dap() for bp in bps]})

    def _handle_setFunctionBreakpoints(self, request: dict, args: dict) -> DAPResponse:
        """Set breakpoints on labels."""
        breakpoints_data = args.get("breakpoints", [])
        verified = self.debugger.set_function_breakpoints(breakpoints_data)
        return self._success_response(request, {"breakpoints": verified})

    def _handle_setExceptionBreakpoints(self, request: dict, args: dict) -> DAPResponse:
        """Handle setExceptionBreakpoints request."""
        filters = args.get("filters", [])
        break_on_raised = "raised" in filters
        break_on_uncaught = "uncaught" in filters
        self.debugger.set_exception_breakpoints(break_on_raised, break_on_uncaught)
        return self._success_response(request)

    def _handle_exceptionInfo(self, request: dict, args: dict) -> DAPResponse:
        """Handle exceptionInfo request - return details about current exception."""
        exc_info = self.debugger.get_exception_info()
        if exc_info:
            return self._success_response(request, exc_info)
        else:
            return self._success_response(
                request,
                {
                    "exceptionId": "unknown",
                    "description": "No exception information available",
                    "breakMode": "never",
                },
            )

    def _handle_threads(self, request: dict, args: dict) -> DAPResponse:
        """Handle threads request."""
        # Ren'Py runs on a single thread from the script perspective
        return self._success_response(
            request,
            {
                "threads": [
                    {"id": 1, "name": "Main Thread"},
                ]
            },
        )

    def _handle_stackTrace(self, request: dict, args: dict) -> DAPResponse:
        """Handle stackTrace request."""
        frames = self.debugger.get_stack_trace()
        return self._success_response(
            request,
            {
                "stackFrames": frames,
                "totalFrames": len(frames),
            },
        )

    def _handle_scopes(self, request: dict, args: dict) -> DAPResponse:
        """Handle scopes request."""
        frame_id = args.get("frameId", 0)
        scopes = self.debugger.get_scopes(frame_id)
        return self._success_response(request, {"scopes": scopes})

    def _handle_variables(self, request: dict, args: dict) -> DAPResponse:
        """Handle variables request."""
        ref = args.get("variablesReference", 0)
        variables = self.debugger.get_variables(ref)
        return self._success_response(request, {"variables": variables})

    def _handle_setVariable(self, request: dict, args: dict) -> DAPResponse:
        """Handle setVariable request - modify a variable's value."""
        reference = args.get("variablesReference", 0)
        name = args.get("name", "")
        value = args.get("value", "")

        result = self.debugger.set_variable(reference, name, value)

        if result.get("success"):
            return self._success_response(
                request,
                {
                    "value": result.get("value", ""),
                    "type": result.get("type", ""),
                    "variablesReference": result.get("variablesReference", 0),
                },
            )
        else:
            return self._error_response(request, result.get("message", "Failed to set variable"))

    def _handle_dataBreakpointInfo(self, request: dict, args: dict) -> DAPResponse:
        """Tell whether a variable can be watched."""
        name = args.get("name", "")
        variables_reference = args.get("variablesReference", 0)

        info = self.debugger.get_data_breakpoint_info(name, variables_reference)

        return self._success_response(request, info)

    def _handle_setDataBreakpoints(self, request: dict, args: dict) -> DAPResponse:
        """Stop when the value of a variable changes."""
        breakpoints = args.get("breakpoints", [])

        verified = self.debugger.set_data_breakpoints(breakpoints)

        return self._success_response(request, {"breakpoints": verified})

    def _handle_continue(self, request: dict, args: dict) -> DAPResponse:
        """Handle continue request."""
        self.debugger.resume()
        return self._success_response(request, {"allThreadsContinued": True})

    def _handle_pause(self, request: dict, args: dict) -> DAPResponse:
        """Handle pause request."""
        self.debugger.pause()
        return self._success_response(request)

    def _handle_next(self, request: dict, args: dict) -> DAPResponse:
        """Handle next (step over) request."""
        self.debugger.step(StepMode.OVER)
        return self._success_response(request)

    def _handle_stepIn(self, request: dict, args: dict) -> DAPResponse:
        """Handle stepIn request."""
        self.debugger.step(StepMode.INTO)
        return self._success_response(request)

    def _handle_stepOut(self, request: dict, args: dict) -> DAPResponse:
        """Handle stepOut request."""
        self.debugger.step(StepMode.OUT)
        return self._success_response(request)

    def _handle_stepBack(self, request: dict, args: dict) -> DAPResponse:
        """Roll back by one interaction."""
        self.debugger.step_back()
        return self._success_response(request)

    def _handle_reverseContinue(self, request: dict, args: dict) -> DAPResponse:
        """Roll back by one interaction, as stepping back does."""
        self.debugger.step_back()
        return self._success_response(request)

    def _handle_gotoTargets(self, request: dict, args: dict) -> DAPResponse:
        """Handle gotoTargets request - return available jump targets (labels)."""
        source = args.get("source", {})
        path = source.get("path", "")
        line = args.get("line", 0)

        targets = self.debugger.get_goto_targets(path, line)
        return self._success_response(request, {"targets": targets})

    def _handle_goto(self, request: dict, args: dict) -> DAPResponse:
        """Handle goto request - jump to a label."""
        target_id = args.get("targetId", 0)

        try:
            import renpy

            if hasattr(renpy.game, "script") and renpy.game.script:
                for node in renpy.game.script.namemap.values():
                    label_name = getattr(node, "name", None)
                    if not isinstance(label_name, str):
                        continue
                    if (hash(label_name) & 0x7FFFFFFF) == target_id:
                        if self.debugger.jump_to_label(label_name):
                            return self._success_response(request)
                        else:
                            return self._error_response(request, f"Failed to jump to '{label_name}'")

            return self._error_response(request, f"Target {target_id} not found")

        except Exception as e:
            return self._error_response(request, str(e))

    def _handle_runToLine(self, request: dict, args: dict) -> DAPResponse:
        """Skip to a line, from its label if necessary."""
        source = args.get("source", {})
        path = source.get("path", "")
        line = args.get("line", 0)

        result = self.debugger.run_to_line(path, line)

        if result.get("success"):
            return self._success_response(request)
        else:
            return self._error_response(request, result.get("message", "Failed to run to line"))

    def _handle_jumpToLabel(self, request: dict, args: dict) -> DAPResponse:
        """Jump to the label with a name."""
        label = args.get("label", "")

        if not label:
            return self._error_response(request, "No label specified")

        if self.debugger.jump_to_label(label):
            return self._success_response(request)
        else:
            return self._error_response(request, f"Failed to jump to '{label}'")

    def _handle_disconnect(self, request: dict, args: dict) -> DAPResponse:
        """Handle disconnect request."""
        if args.get("terminateDebuggee"):
            return self._handle_terminate(request, args)

        self.debugger.detach()
        return self._success_response(request)

    def _handle_terminate(self, request: dict, args: dict) -> DAPResponse:
        """Handle terminate request."""
        self._send_response(self._success_response(request))
        self.debugger.terminate()
        return None

    def _handle_evaluate(self, request: dict, args: dict) -> DAPResponse:
        """Evaluate watches and hovers, or run code from the console."""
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

            var_info = debugger.variable_inspector._format_variable(expression, result)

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

        except Exception as e:
            if remote.is_control_exception(e):
                raise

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

    def _handle_setExpression(self, request: dict, args: dict) -> DAPResponse:
        """Assign to a watched expression."""
        expression = args.get("expression", "")
        value = args.get("value", "")

        if not expression:
            return self._error_response(request, "No expression provided")

        try:
            debugger = self.debugger
            frame = debugger.get_frame(args.get("frameId"))

            debugger.execute(f"{expression} = {value}", frame)
            new_value = debugger.evaluate(expression, frame)
            var_info = debugger.variable_inspector._format_variable(expression, new_value)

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

        except Exception as e:
            return self._error_response(request, f"Failed to set expression: {e}")

    def _handle_completions(self, request: dict, args: dict) -> DAPResponse:
        """Handle completions request for Debug Console autocomplete."""
        text = args.get("text", "")
        column = args.get("column", len(text))
        text_to_cursor = text[:column]

        targets = []

        try:
            import renpy

            # Get frame locals for completions
            frame = self.debugger.get_frame(args.get("frameId"))
            frame_locals = frame.f_locals if frame is not None else {}

            if "." in text_to_cursor:
                targets = self._get_attribute_completions(text_to_cursor, frame)
            else:
                prefix = ""
                for i in range(len(text_to_cursor) - 1, -1, -1):
                    c = text_to_cursor[i]
                    if c.isalnum() or c == "_":
                        prefix = c + prefix
                    else:
                        break

                prefix_lower = prefix.lower()

                # Add frame locals to completions
                for name, value in frame_locals.items():
                    if name.startswith("_"):
                        continue
                    if not prefix or name.lower().startswith(prefix_lower):
                        if not callable(value) and not isinstance(value, type):
                            targets.append({
                                "label": name,
                                "type": "variable",
                            })

                if hasattr(renpy, "store"):
                    for name in dir(renpy.store):
                        if name.startswith("_"):
                            continue
                        if not prefix or name.lower().startswith(prefix_lower):
                            try:
                                value = getattr(renpy.store, name)
                                if not callable(value) and not isinstance(value, type):
                                    targets.append({
                                        "label": name,
                                        "type": "variable",
                                    })
                            except Exception:
                                pass

                renpy_completions = [
                    "renpy",
                    "persistent",
                    "config",
                    "store",
                ]
                for name in renpy_completions:
                    if not prefix or name.lower().startswith(prefix_lower):
                        targets.append({
                            "label": name,
                            "type": "module",
                        })

                builtins = [
                    "len",
                    "str",
                    "int",
                    "float",
                    "bool",
                    "list",
                    "dict",
                    "set",
                    "tuple",
                    "range",
                    "enumerate",
                    "zip",
                    "map",
                    "filter",
                    "sum",
                    "min",
                    "max",
                    "abs",
                    "round",
                    "sorted",
                    "reversed",
                    "any",
                    "all",
                    "print",
                    "type",
                    "isinstance",
                    "hasattr",
                    "getattr",
                    "setattr",
                    "True",
                    "False",
                    "None",
                ]
                for name in builtins:
                    if not prefix or name.lower().startswith(prefix_lower):
                        targets.append({
                            "label": name,
                            "type": "function" if name[0].islower() else "value",
                        })

        except Exception as e:
            print(f"[DAP] Completions error: {e}")

        targets = sorted(targets, key=lambda x: x["label"])[:50]

        return self._success_response(request, {"targets": targets})

    def _get_attribute_completions(self, text: str, frame: Any) -> list:
        """Get completions for attribute access (e.g., 'obj.attr')."""
        targets = []

        try:
            last_dot = text.rfind(".")
            if last_dot == -1:
                return targets

            obj_expr = text[:last_dot]
            attr_prefix = text[last_dot + 1 :].lower()

            try:
                obj = self.debugger.evaluate(obj_expr, frame)
            except Exception:
                return targets

            for name in dir(obj):
                if name.startswith("_"):
                    continue
                if not attr_prefix or name.lower().startswith(attr_prefix):
                    try:
                        value = getattr(obj, name)
                        if callable(value):
                            comp_type = "method"
                        elif isinstance(value, type):
                            comp_type = "class"
                        else:
                            comp_type = "property"

                        targets.append({
                            "label": name,
                            "type": comp_type,
                        })
                    except Exception:
                        pass

        except Exception as e:
            print(f"[DAP] Attribute completions error: {e}")

        return targets

    def _handle_source(self, request: dict, args: dict) -> DAPResponse:
        """Handle source request - return source file contents."""
        source = args.get("source", {})
        path = source.get("path", "")

        if not path:
            return self._error_response(request, "No source path provided")

        try:
            with open(path, "r", encoding="utf-8") as f:
                content = f.read()
            return self._success_response(request, {"content": content})
        except FileNotFoundError:
            return self._error_response(request, f"Source file not found: {path}")
        except Exception as e:
            return self._error_response(request, f"Error reading source: {e}")
