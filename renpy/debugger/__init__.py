"""Debugs games from editors that speak the Debug Adapter Protocol."""

from __future__ import annotations

import atexit
from typing import Optional

from .core import DebuggerCore
from .dap_server import DAPServer
from .breakpoints import BreakpointManager, Breakpoint
from .variables import VariableInspector
from .live_edit import LiveEditManager

__all__ = [
    "DebuggerCore",
    "DAPServer",
    "BreakpointManager",
    "Breakpoint",
    "VariableInspector",
    "LiveEditManager",
    "get_debugger",
    "start",
    "stop",
    "is_running",
    "enable_live_edit",
    "disable_live_edit",
    "is_live_edit_enabled",
]

# Session keys for storing debugger instances across reloads
_SESSION_KEY_DEBUGGER = "_renpy_debugger"
_SESSION_KEY_DAP_SERVER = "_renpy_dap_server"


def _get_session():
    """Get the renpy.session dict, which persists across reloads."""
    import renpy

    return renpy.session


def get_debugger() -> Optional[DebuggerCore]:
    """Return the running debugger, or None."""
    return _get_session().get(_SESSION_KEY_DEBUGGER)


def start(port: int = 5678, wait_for_client: bool = False) -> bool:
    """Start the debugger, or set it up again after reloads."""
    session = _get_session()
    debugger = session.get(_SESSION_KEY_DEBUGGER)
    dap_server = session.get(_SESSION_KEY_DAP_SERVER)

    # Check if we're recovering from a reload
    if debugger is not None and dap_server is not None:
        # Re-register hooks that were cleared during reload
        debugger._on_reload()
        return True

    # Fresh start - create new instances
    debugger = DebuggerCore()
    dap_server = DAPServer(debugger, port=port)

    if not dap_server.start():
        return False

    # Store in session so they survive reloads
    session[_SESSION_KEY_DEBUGGER] = debugger
    session[_SESSION_KEY_DAP_SERVER] = dap_server

    atexit.register(stop)

    if wait_for_client:
        dap_server.wait_for_client()

    return True


def stop() -> None:
    """Stop the debugger. Games do this when they quit."""
    session = _get_session()
    dap_server = session.get(_SESSION_KEY_DAP_SERVER)
    debugger = session.get(_SESSION_KEY_DEBUGGER)

    if dap_server:
        dap_server.stop()
        session.pop(_SESSION_KEY_DAP_SERVER, None)

    if debugger:
        debugger.shutdown()
        session.pop(_SESSION_KEY_DEBUGGER, None)


def is_running() -> bool:
    """Check if the debugger is running."""
    session = _get_session()
    return session.get(_SESSION_KEY_DEBUGGER) is not None and session.get(_SESSION_KEY_DAP_SERVER) is not None


def enable_live_edit() -> bool:
    """Apply edited scripts, and return false without a debugger."""
    debugger = get_debugger()

    if debugger is None:
        return False

    debugger.live_edit_manager.enable()
    return True


def disable_live_edit() -> bool:
    """Stop applying edited scripts, and return false without a debugger."""
    debugger = get_debugger()

    if debugger is None:
        return False

    debugger.live_edit_manager.disable()
    return True


def is_live_edit_enabled() -> bool:
    debugger = get_debugger()
    return debugger is not None and debugger.live_edit_manager.is_enabled
