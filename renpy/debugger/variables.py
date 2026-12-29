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

import ctypes
import functools
import inspect
import itertools
import threading
import types

import renpy

from .formatting import format_value

_locals_to_fast = getattr(ctypes.pythonapi, "PyFrame_LocalsToFast", None)
if _locals_to_fast is not None:
    _locals_to_fast.argtypes = [ctypes.py_object, ctypes.c_int]
    _locals_to_fast.restype = None


def set_function_local(frame: types.FrameType, name: str, value) -> None:
    """Sets a local or closure variable of a frame."""

    if not isinstance(frame, types.FrameType):
        raise TypeError("Expected a frame object")

    frame.f_locals[name] = value
    if _locals_to_fast is not None:
        _locals_to_fast(frame, 0)

MAX_ITEMS = 100
MAX_STORE_ITEMS = 1000
MAX_STRING_LENGTH = 1000
MAX_REFERENCES = 4096

CONTAINER_NAMES = (
    (dict, "dict"),
    (list, "list"),
    (tuple, "tuple"),
    (set, "set"),
    (frozenset, "frozenset"),
)


class _GlobalsScope:
    """
    Marks a frame globals dict so it cannot collide with user tuples.
    """

    __slots__ = ("mapping",)

    def __init__(self, mapping: dict):
        self.mapping = mapping


def _iter_object_attributes(obj):
    if isinstance(obj, renpy.defaultstore._Config):
        for name, value in sorted(renpy.config.__dict__.items()):
            if not name.startswith("_") and not callable(value):
                yield name, value
        return

    try:
        names = dir(obj)
    except (*renpy.game.CONTROL_EXCEPTIONS, renpy.display.core.EndInteraction):
        raise
    except Exception:
        return

    for name in names:
        if name.startswith("_"):
            continue

        try:
            static_attr = inspect.getattr_static(obj, name)
        except (*renpy.game.CONTROL_EXCEPTIONS, renpy.display.core.EndInteraction):
            raise
        except Exception:
            continue

        if isinstance(static_attr, (property, functools.cached_property, types.GetSetDescriptorType)):
            continue
        if (
            not isinstance(static_attr, types.MemberDescriptorType)
            and hasattr(type(static_attr), "__get__")
            and not callable(static_attr)
        ):
            continue

        try:
            value = getattr(obj, name)
        except (*renpy.game.CONTROL_EXCEPTIONS, renpy.display.core.EndInteraction):
            raise
        except Exception:
            continue

        if not callable(value):
            yield name, value


def _safe_key_repr(key) -> str:
    try:
        return repr(key)
    except (*renpy.game.CONTROL_EXCEPTIONS, renpy.display.core.EndInteraction):
        raise
    except Exception:
        return f"<{type(key).__name__}>"


def set_local(frame: types.FrameType, name: str, value) -> None:
    """
    Assigns to a variable as code in `frame` would.
    """

    if not isinstance(name, str):
        raise TypeError("Variable name must be a string")

    code = frame.f_code

    if not code.co_flags & inspect.CO_OPTIMIZED:
        frame.f_locals[name] = value
    elif name in code.co_varnames + code.co_cellvars + code.co_freevars:
        set_function_local(frame, name, value)
    else:
        frame.f_globals[name] = value


class VariableInspector:
    """
    Describes variables, expanding complex objects when asked.
    """

    SCOPE_STORE = 1
    SCOPE_GLOBALS = 2

    def __init__(self):
        self._lock = threading.RLock()
        self._scope_references = {}
        self._references = {}
        self._next_ref = 1000

    def clear_references(self) -> None:
        with self._lock:
            # Late requests from this stop must never address an object at a later stop.
            self._scope_references.clear()
            self._references.clear()

    def get_frame(self, reference: int) -> types.FrameType | None:
        """
        Returns the Python frame for a locals scope reference, or None.
        """

        with self._lock:
            obj = self._scope_references.get(reference)
            if obj is None:
                obj = self._references.get(reference)
        return obj if isinstance(obj, types.FrameType) else None

    def _get_scope_reference(self, value) -> int:
        with self._lock:
            for ref, existing in self._scope_references.items():
                if existing is value or (
                    isinstance(existing, _GlobalsScope)
                    and isinstance(value, _GlobalsScope)
                    and existing.mapping is value.mapping
                ):
                    return ref
            if len(self._scope_references) >= MAX_REFERENCES:
                oldest = next(iter(self._scope_references))
                del self._scope_references[oldest]
            reference = self._next_ref
            self._next_ref += 1
            self._scope_references[reference] = value
            return reference

    def get_scopes(self, frame: types.FrameType | None) -> list[dict]:
        """
        Returns the variable scopes available for `frame`.
        """

        scopes = [
            {
                "name": "Store Variables",
                "variablesReference": self.SCOPE_STORE,
                "namedVariables": self._count_scope_variables(renpy.store.__dict__, include_callables=False),
                "expensive": False,
            }
        ]

        # Outside of functions, the locals are the store.
        if frame is not None and frame.f_locals is not frame.f_globals:
            scopes.insert(
                0,
                {
                    "name": "Locals",
                    "variablesReference": self._get_scope_reference(frame),
                    "namedVariables": self._count_scope_variables(frame.f_locals, include_callables=True),
                    "expensive": False,
                },
            )

        globals_ref = self.SCOPE_GLOBALS
        globals_ns = renpy.store.__dict__
        if frame is not None and frame.f_globals is not renpy.store.__dict__:
            globals_ns = frame.f_globals
            globals_ref = self._get_scope_reference(_GlobalsScope(globals_ns))

        scopes.append({
            "name": "Globals",
            "variablesReference": globals_ref,
            "namedVariables": self._count_scope_variables(globals_ns, include_callables=True),
            "expensive": True,
        })

        return scopes

    def _count_scope_variables(self, namespace, include_callables=True):
        return sum(
            1
            for name, value in list(namespace.items())
            if not name.startswith("_") and (include_callables or not callable(value))
        )

    def get_variables(self, reference: int, kind: str | None = None, page: slice | None = None) -> list[dict]:
        if reference in (self.SCOPE_STORE, self.SCOPE_GLOBALS):
            if kind == "indexed":
                return []
            return self._scope_variables(
                renpy.store.__dict__,
                page,
                include_callables=reference == self.SCOPE_GLOBALS,
                limit=MAX_STORE_ITEMS if reference == self.SCOPE_STORE else MAX_ITEMS,
            )

        with self._lock:
            obj = self._scope_references.get(reference)
            if obj is None:
                obj = self._references.get(reference)
        if obj is None:
            return []

        if isinstance(obj, _GlobalsScope):
            if kind == "indexed":
                return []
            return self._scope_variables(obj.mapping, page, include_callables=True)

        indexed = isinstance(obj, (list, tuple, set, frozenset))
        if kind is not None and kind != ("indexed" if indexed else "named"):
            return []
        if isinstance(obj, types.FrameType):
            return self._scope_variables(obj.f_locals, page)
        return self._expand_object(obj, page)

    def _get_reference(self, value):
        with self._lock:
            if len(self._references) >= MAX_REFERENCES:
                oldest = next(iter(self._references))
                del self._references[oldest]
            reference = self._next_ref
            self._next_ref += 1
            self._references[reference] = value
            return reference

    def _scope_variables(self, namespace, page, include_callables=True, limit=MAX_ITEMS):
        # Format only the selected names. Formatting can run game code and allocate references.
        items = sorted(
            (name, value)
            for name, value in list(namespace.items())
            if not name.startswith("_") and (include_callables or not callable(value))
        )
        total = len(items)
        window = page or slice(limit)
        variables = [self.format_variable(name, value) for name, value in items[window]]
        if page is None and total > limit:
            variables.append({
                "name": "...",
                "value": f"({total - limit} more variables)",
                "variablesReference": 0,
            })
        return variables

    def _expand_object(self, obj, page):
        # Keep the bounded preview for clients that don't request a page.
        window = page or slice(MAX_ITEMS)
        unit = "items"
        if isinstance(obj, dict):
            total = len(obj)
            start, stop, _ = window.indices(total)
            items = ((_safe_key_repr(k), v) for k, v in itertools.islice(obj.items(), start, stop))
        elif isinstance(obj, (list, tuple)):
            total = len(obj)
            start, stop, _ = window.indices(total)
            items = ((f"[{i}]", obj[i]) for i in range(start, stop))
        elif isinstance(obj, (set, frozenset)):
            total = len(obj)
            start, stop, _ = window.indices(total)
            values = itertools.islice(obj, start, stop)
            items = ((f"{{{i}}}", v) for i, v in enumerate(values, start))
        else:
            attrs = list(_iter_object_attributes(obj))
            total = len(attrs)
            unit = "attributes"
            items = attrs[window]

        variables = [self.format_variable(name, value) for name, value in items]
        if page is None and total > MAX_ITEMS:
            variables.append({
                "name": "...",
                "value": f"({total - MAX_ITEMS} more {unit})",
                "variablesReference": 0,
            })

        return variables

    def format_variable(self, name: str, value) -> dict:
        var = {
            "name": str(name),
            **self._describe_value(value),
        }
        return var

    def _describe_value(self, value) -> dict:
        info = {
            "value": self._format_value(value),
            "type": type(value).__name__,
            "variablesReference": 0,
        }

        if self._is_expandable(value):
            info["variablesReference"] = self._get_reference(value)

            if isinstance(value, dict):
                info["namedVariables"] = len(value)
            elif isinstance(value, (list, tuple, set, frozenset)):
                info["indexedVariables"] = len(value)

        return info

    def _format_value(self, value):
        try:
            if value is None:
                return "None"
            if isinstance(value, (bool, int, float)):
                return str(value)
            if isinstance(value, str):
                return repr(value[:MAX_STRING_LENGTH] + "..." if len(value) > MAX_STRING_LENGTH else value)
            if isinstance(value, bytes):
                return repr(value[:MAX_STRING_LENGTH] + b"..." if len(value) > MAX_STRING_LENGTH else value)

            for kind, label in CONTAINER_NAMES:
                if isinstance(value, kind):
                    return f"{label} ({len(value)} items)"

            return format_value(value, MAX_STRING_LENGTH)
        except (*renpy.game.CONTROL_EXCEPTIONS, renpy.display.core.EndInteraction):
            raise
        except Exception as e:
            return f"<error: {e}>"

    def _is_expandable(self, value):
        if value is None or isinstance(value, (bool, int, float, str, bytes)):
            return False
        if isinstance(value, (dict, list, tuple, set, frozenset)):
            return len(value) > 0
        if isinstance(value, renpy.defaultstore._Config):
            return any(not k.startswith("_") and not callable(v) for k, v in renpy.config.__dict__.items())
        # Inspect __dict__ and MemberDescriptorType slots without invoking @property getters or __getattr__.
        instance_dict = getattr(value, "__dict__", None)
        if isinstance(instance_dict, dict) and any(
            not k.startswith("_") and not callable(v) for k, v in instance_dict.items()
        ):
            return True
        descriptor_types = (
            classmethod,
            staticmethod,
            property,
            functools.cached_property,
            types.GetSetDescriptorType,
            types.WrapperDescriptorType,
            types.MethodDescriptorType,
        )
        for cls in type(value).__mro__:
            for k, v in cls.__dict__.items():
                if k.startswith("_"):
                    continue
                if isinstance(v, types.MemberDescriptorType):
                    try:
                        slot_value = v.__get__(value, type(value))
                    except AttributeError:
                        continue
                    if not callable(slot_value):
                        return True
                    continue
                if (
                    not isinstance(v, descriptor_types)
                    and not (hasattr(type(v), "__get__") and not callable(v))
                    and not callable(v)
                ):
                    return True
        return False

    def set_variable(self, reference: int, name: str, new_value) -> dict:
        try:
            if reference in (self.SCOPE_STORE, self.SCOPE_GLOBALS):
                return self._set_store_variable(name, new_value)
            with self._lock:
                if reference in self._scope_references:
                    obj = self._scope_references[reference]
                elif reference in self._references:
                    obj = self._references[reference]
                else:
                    return {"success": False, "message": "Unknown reference"}
            return self._set_object_member(obj, name, new_value)

        except (*renpy.game.CONTROL_EXCEPTIONS, renpy.display.core.EndInteraction):
            raise
        except Exception as e:
            return {"success": False, "message": str(e)}

    def _var_result(self, value) -> dict:
        return {
            "success": True,
            **self._describe_value(value),
        }

    def _set_store_variable(self, name, value):
        if name == "config" or isinstance(getattr(renpy.store, name, None), renpy.defaultstore._Config):
            return {"success": False, "message": "Cannot modify config at runtime"}
        setattr(renpy.store, name, value)
        renpy.exports.restart_interaction()
        return self._var_result(value)

    def _set_object_member(self, obj, name: str, value):
        if isinstance(obj, types.FrameType):
            set_local(obj, name, value)
        elif isinstance(obj, _GlobalsScope):
            target_val = obj.mapping.get(name)
            if name == "config" or isinstance(target_val, renpy.defaultstore._Config) or target_val is renpy.config:
                return {"success": False, "message": "Cannot modify config at runtime"}
            obj.mapping[name] = value
        elif isinstance(obj, renpy.defaultstore._Config) or obj is renpy.config:
            return {"success": False, "message": "Cannot modify config at runtime"}
        elif isinstance(obj, dict):
            # Match the name sent to the client. A repr need not be a Python literal.
            keys = (key for key in obj if _safe_key_repr(key) == name)
            matches = list(itertools.islice(keys, 2))
            if len(matches) != 1:
                return {"success": False, "message": "Dictionary key is missing or ambiguous"}
            obj[matches[0]] = value
        elif isinstance(obj, list):
            if not (name.startswith("[") and name.endswith("]")):
                return {"success": False, "message": f"Invalid list index: {name}"}
            index = int(name[1:-1])
            obj[index] = value
        elif isinstance(obj, tuple):
            return {"success": False, "message": "Cannot modify tuple elements"}
        elif isinstance(obj, (set, frozenset)):
            return {"success": False, "message": "Cannot modify set elements"}
        else:
            setattr(obj, name, value)

        renpy.exports.restart_interaction()
        return self._var_result(value)
