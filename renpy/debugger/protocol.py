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

import dataclasses
import json
from typing import Any


@dataclasses.dataclass(slots=True)
class DAPMessage:
    seq: int
    type: str

    def to_dict(self):
        return {"seq": self.seq, "type": self.type}

    def to_json(self) -> str:
        return json.dumps(self.to_dict())

    def to_wire(self) -> bytes:
        body = self.to_json().encode("utf-8")
        header = f"Content-Length: {len(body)}\r\n\r\n".encode("ascii")
        return header + body


@dataclasses.dataclass(slots=True)
class DAPResponse(DAPMessage):
    request_seq: int
    success: bool
    command: str
    message: str | None = None
    body: dict[str, Any] | None = None
    type: str = dataclasses.field(default="response", init=False)

    def to_dict(self):
        d = DAPMessage.to_dict(self)
        d["request_seq"] = self.request_seq
        d["success"] = self.success
        d["command"] = self.command
        if self.message:
            d["message"] = self.message
        if self.body is not None:
            d["body"] = self.body
        return d


@dataclasses.dataclass(slots=True)
class DAPEvent(DAPMessage):
    event: str
    body: dict[str, Any] | None = None
    type: str = dataclasses.field(default="event", init=False)

    def to_dict(self):
        d = DAPMessage.to_dict(self)
        d["event"] = self.event
        if self.body is not None:
            d["body"] = self.body
        return d


DEBUGGER_CAPABILITIES = {
    "supportsConfigurationDoneRequest": True,
    "supportsFunctionBreakpoints": True,
    "supportsConditionalBreakpoints": True,
    "supportsHitConditionalBreakpoints": True,
    "supportsEvaluateForHovers": True,
    "supportsStepBack": True,
    "supportsSetVariable": True,
    "supportsGotoTargetsRequest": True,
    "supportsCompletionsRequest": True,
    "supportsExceptionInfoRequest": True,
    "supportTerminateDebuggee": True,
    "supportsLogPoints": True,
    "supportsSetExpression": True,
    "supportsTerminateRequest": True,
    "supportsDataBreakpoints": True,
    "exceptionBreakpointFilters": [
        {
            "filter": "raised",
            "label": "Raised Exceptions",
            "description": "Break when any exception is raised",
            "default": False,
        },
        {
            "filter": "uncaught",
            "label": "Uncaught Exceptions",
            "description": "Break on exceptions not caught by the game",
            "default": True,
        },
    ],
}


def create_response(
    request,
    seq: int,
    success: bool = True,
    body=None,
    message: str | None = None,
) -> DAPResponse:
    return DAPResponse(
        seq=seq,
        request_seq=request.get("seq", 0),
        success=success,
        command=request.get("command", ""),
        message=message,
        body=body,
    )


def create_event(seq: int, event: str, body=None) -> DAPEvent:
    return DAPEvent(seq=seq, event=event, body=body)
