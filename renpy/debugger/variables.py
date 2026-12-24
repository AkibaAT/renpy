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

"""Formats and changes variables for the debugger."""

from __future__ import annotations

import inspect
from typing import Any, Optional
from types import FrameType

from .frames import set_function_local

# Maximum depth for recursive object inspection
MAX_DEPTH = 3

# Maximum number of items to show in collections
MAX_ITEMS = 100

# Maximum string length before truncation
MAX_STRING_LENGTH = 1000


def set_local(frame: FrameType, name: str, value: Any) -> None:
    """Assign to a variable as code in `frame` would."""
    code = frame.f_code

    if not code.co_flags & inspect.CO_OPTIMIZED:
        frame.f_locals[name] = value
    elif name in code.co_varnames + code.co_cellvars + code.co_freevars:
        set_function_local(frame, name, value)
    else:
        frame.f_globals[name] = value


class VariableInspector:
    """Describes variables, expanding complex objects when asked."""

    # Special scope reference IDs
    SCOPE_STORE = 2
    SCOPE_GLOBALS = 3

    def __init__(self):
        # Map from reference ID to object for lazy expansion
        self._references: dict[int, Any] = {}
        self._next_ref = 1000  # Start after reserved scope IDs

    def clear_references(self) -> None:
        """Forget expanded objects when the game continues."""
        self._references.clear()
        self._next_ref = 1000

    def get_scopes(self, frame: Optional[FrameType]) -> list[dict]:
        """Return the variable scopes of a frame or statement."""
        scopes = []

        # Always show Ren'Py store variables
        scopes.append({
            "name": "Store Variables",
            "variablesReference": self.SCOPE_STORE,
            "expensive": False,
        })

        # Outside of functions, the locals are the store.
        if frame is not None and frame.f_locals is not frame.f_globals:
            scopes.insert(
                0,
                {
                    "name": "Locals",
                    "variablesReference": self._get_reference(frame),
                    "expensive": False,
                },
            )

        # Show Python globals
        scopes.append({
            "name": "Globals",
            "variablesReference": self.SCOPE_GLOBALS,
            "expensive": True,  # Can be large
        })

        return scopes

    def get_variables(self, reference: int) -> list[dict]:
        """Return the variables of a scope or object."""
        if reference == self.SCOPE_STORE:
            return self._get_store_variables()
        elif reference == self.SCOPE_GLOBALS:
            return self._get_globals()
        elif reference in self._references:
            return self._expand_reference(reference)
        else:
            return []

    def _get_reference(self, value: Any) -> int:
        """Return a reference that can be used to expand `value`."""
        reference = self._next_ref
        self._next_ref += 1
        self._references[reference] = value
        return reference

    def _get_locals(self, frame: FrameType) -> list[dict]:
        """Get the local variables of a Python frame."""
        variables = []
        for name, value in frame.f_locals.items():
            if not name.startswith("_"):  # Skip private vars
                variables.append(self._format_variable(name, value))

        return sorted(variables, key=lambda v: v["name"])

    def _get_store_variables(self) -> list[dict]:
        """Get variables from Ren'Py's store."""
        variables = []

        try:
            import renpy

            if hasattr(renpy, "store"):
                store = renpy.store
                for name in dir(store):
                    # Skip private and special attributes
                    if name.startswith("_"):
                        continue
                    # Skip modules and functions (usually imports)
                    try:
                        value = getattr(store, name)
                        if not callable(value) and not isinstance(value, type):
                            variables.append(self._format_variable(name, value))
                    except Exception:
                        pass
        except ImportError:
            pass

        return sorted(variables, key=lambda v: v["name"])

    def _get_globals(self) -> list[dict]:
        """Get Python global variables."""
        variables = []

        try:
            import renpy

            if hasattr(renpy, "python") and hasattr(renpy.python, "store_dicts"):
                # Get variables from store namespace
                store_dicts = renpy.python.store_dicts
                if "store" in store_dicts:
                    store_dict = store_dicts["store"]
                    for name, value in store_dict.items():
                        if not name.startswith("_"):
                            variables.append(self._format_variable(name, value))
        except (ImportError, AttributeError):
            pass

        return sorted(variables, key=lambda v: v["name"])[:MAX_ITEMS]

    def _expand_reference(self, reference: int) -> list[dict]:
        """Expand a complex object into its components."""
        obj = self._references.get(reference)
        if obj is None:
            return []

        if isinstance(obj, FrameType):
            return self._get_locals(obj)

        variables = []

        if isinstance(obj, dict):
            for i, (key, value) in enumerate(obj.items()):
                if i >= MAX_ITEMS:
                    variables.append({
                        "name": "...",
                        "value": f"({len(obj) - MAX_ITEMS} more items)",
                        "variablesReference": 0,
                    })
                    break
                variables.append(self._format_variable(repr(key), value))

        elif isinstance(obj, (list, tuple)):
            for i, value in enumerate(obj):
                if i >= MAX_ITEMS:
                    variables.append({
                        "name": "...",
                        "value": f"({len(obj) - MAX_ITEMS} more items)",
                        "variablesReference": 0,
                    })
                    break
                variables.append(self._format_variable(f"[{i}]", value))

        elif isinstance(obj, set):
            for i, value in enumerate(obj):
                if i >= MAX_ITEMS:
                    variables.append({
                        "name": "...",
                        "value": f"({len(obj) - MAX_ITEMS} more items)",
                        "variablesReference": 0,
                    })
                    break
                variables.append(self._format_variable(f"{{{i}}}", value))

        else:
            # Generic object - show attributes
            try:
                attrs = []
                for name in dir(obj):
                    if not name.startswith("_"):
                        try:
                            value = getattr(obj, name)
                            if not callable(value):
                                attrs.append((name, value))
                        except Exception:
                            pass

                for i, (name, value) in enumerate(attrs):
                    if i >= MAX_ITEMS:
                        variables.append({
                            "name": "...",
                            "value": f"({len(attrs) - MAX_ITEMS} more attributes)",
                            "variablesReference": 0,
                        })
                        break
                    variables.append(self._format_variable(name, value))
            except Exception:
                pass

        return variables

    def _format_variable(self, name: str, value: Any, depth: int = 0) -> dict:
        """Describe a variable for the client."""
        var = {
            "name": str(name),
            "value": self._format_value(value),
            "type": type(value).__name__,
            "variablesReference": 0,
        }

        # Create reference for expandable objects
        if depth < MAX_DEPTH and self._is_expandable(value):
            var["variablesReference"] = self._get_reference(value)

            # Add indexed/named children count hint
            if isinstance(value, dict):
                var["namedVariables"] = len(value)
            elif isinstance(value, (list, tuple, set)):
                var["indexedVariables"] = len(value)

        return var

    def _format_value(self, value: Any) -> str:
        """Format a value as a string for display."""
        try:
            if value is None:
                return "None"
            elif isinstance(value, bool):
                return str(value)
            elif isinstance(value, (int, float)):
                return str(value)
            elif isinstance(value, str):
                if len(value) > MAX_STRING_LENGTH:
                    return repr(value[:MAX_STRING_LENGTH] + "...")
                return repr(value)
            elif isinstance(value, bytes):
                if len(value) > MAX_STRING_LENGTH:
                    return repr(value[:MAX_STRING_LENGTH] + b"...")
                return repr(value)
            elif isinstance(value, dict):
                return f"dict ({len(value)} items)"
            elif isinstance(value, list):
                return f"list ({len(value)} items)"
            elif isinstance(value, tuple):
                return f"tuple ({len(value)} items)"
            elif isinstance(value, set):
                return f"set ({len(value)} items)"
            elif isinstance(value, frozenset):
                return f"frozenset ({len(value)} items)"
            else:
                # For other objects, try repr but limit length
                r = repr(value)
                if len(r) > MAX_STRING_LENGTH:
                    return r[:MAX_STRING_LENGTH] + "..."
                return r
        except Exception as e:
            return f"<error: {e}>"

    def _is_expandable(self, value: Any) -> bool:
        """Check if a value can be expanded to show children."""
        if value is None:
            return False
        if isinstance(value, (bool, int, float, str, bytes)):
            return False
        if isinstance(value, (dict, list, tuple, set, frozenset)):
            return len(value) > 0
        # Check if object has non-private attributes
        try:
            for name in dir(value):
                if not name.startswith("_"):
                    attr = getattr(value, name)
                    if not callable(attr):
                        return True
        except Exception:
            pass
        return False

    def set_variable(self, reference: int, name: str, new_value: Any) -> dict:
        """Assign to a member of a scope or object."""
        try:
            if reference == self.SCOPE_STORE:
                return self._set_store_variable(name, new_value)
            elif reference == self.SCOPE_GLOBALS:
                return self._set_global(name, new_value)
            elif reference in self._references:
                return self._set_reference_member(reference, name, new_value)
            else:
                return {"success": False, "message": "Unknown reference"}

        except Exception as e:
            return {"success": False, "message": str(e)}

    def _set_store_variable(self, name: str, value: Any) -> dict:
        """Set a variable in Ren'Py's store."""
        try:
            import renpy

            if hasattr(renpy, "store"):
                setattr(renpy.store, name, value)

                # Screens can show the variable.
                renpy.exports.restart_interaction()

                return {
                    "success": True,
                    "value": self._format_value(value),
                    "type": type(value).__name__,
                    "variablesReference": self._get_reference(value) if self._is_expandable(value) else 0,
                }
            return {"success": False, "message": "Store not available"}
        except Exception as e:
            return {"success": False, "message": str(e)}

    def _set_global(self, name: str, value: Any) -> dict:
        """Set a Python global variable."""
        try:
            import renpy

            if hasattr(renpy, "python") and hasattr(renpy.python, "store_dicts"):
                store_dicts = renpy.python.store_dicts
                if "store" in store_dicts:
                    store_dicts["store"][name] = value
                    return {
                        "success": True,
                        "value": self._format_value(value),
                        "type": type(value).__name__,
                        "variablesReference": 0,
                    }
            return {"success": False, "message": "Globals not available"}
        except Exception as e:
            return {"success": False, "message": str(e)}

    def _set_reference_member(self, reference: int, name: str, value: Any) -> dict:
        """Set a member of a referenced object."""
        obj = self._references.get(reference)
        if obj is None:
            return {"success": False, "message": "Reference not found"}

        try:
            if isinstance(obj, FrameType):
                set_local(obj, name, value)
            elif isinstance(obj, dict):
                # The name can be the repr of a key.
                try:
                    import renpy

                    key = renpy.python.py_eval(name)
                except Exception:
                    key = name
                obj[key] = value
            elif isinstance(obj, list):
                # Name is like "[0]" or just "0"
                index = int(name.strip("[]"))
                obj[index] = value
            else:
                # Generic object attribute
                setattr(obj, name, value)

            return {
                "success": True,
                "value": self._format_value(value),
                "type": type(value).__name__,
                "variablesReference": 0,
            }
        except Exception as e:
            return {"success": False, "message": str(e)}
