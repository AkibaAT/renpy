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
import os
import threading
from collections.abc import Callable

from .script_index import normalize_path


@dataclasses.dataclass(slots=True)
class Breakpoint:
    id: int
    file: str
    line: int
    requested_line: int = 0
    verified: bool = True
    condition: str | None = None
    hit_condition: str | None = None
    log_message: str | None = None
    hit_count: int = dataclasses.field(default=0, compare=False)

    def to_dap(self):
        return {
            "id": self.id,
            "verified": self.verified,
            "line": self.line,
            "source": {"path": self.file},
        }

    def matches_hit_count(self):
        """
        Checks the hit condition, such as ">5" or "%2".
        """

        condition = (self.hit_condition or "").strip()
        count = self.hit_count

        if not condition:
            return True

        try:
            if condition.startswith(">="):
                return count >= int(condition[2:])
            if condition.startswith("<="):
                return count <= int(condition[2:])
            if condition.startswith("=="):
                return count == int(condition[2:])
            if condition.startswith("!="):
                return count != int(condition[2:])
            if condition.startswith("="):
                return count == int(condition[1:])
            if condition.startswith(">"):
                return count > int(condition[1:])
            if condition.startswith("<"):
                return count < int(condition[1:])
            if condition.startswith("%"):
                n = int(condition[1:])
                return n > 0 and count % n == 0
            return count == int(condition)
        except ValueError:
            return False


class BreakpointManager:
    """
    Keeps breakpoints by normalized path, for quick lookups.
    """

    def __init__(self):
        self._lock = threading.RLock()

        # Maps normalized paths to breakpoints by id so multiple breakpoints can share a line.
        self._breakpoints: dict[str, dict[int, Breakpoint]] = {}
        self._next_id = 1

        # File names with breakpoints, to rule files out quickly.
        self._basenames_with_breakpoints: set[str] = set()

    def next_id(self) -> int:
        with self._lock:
            bp_id = self._next_id
            self._next_id += 1
            return bp_id

    def set_breakpoints(
        self,
        file: str,
        breakpoint_data: list[dict],
        resolve_line: Callable[[str, int], int | None],
    ) -> list[Breakpoint]:
        """
        Replaces the breakpoints of a file.
        """

        normalized = normalize_path(file)
        key = os.path.normcase(normalized)

        with self._lock:
            previous: dict[tuple[int, str | None, str | None, str | None], list[Breakpoint]] = {}
            for old_bp in self._breakpoints.get(key, {}).values():
                sig = (old_bp.requested_line, old_bp.condition, old_bp.hit_condition, old_bp.log_message)
                previous.setdefault(sig, []).append(old_bp)

            file_bps = {}
            breakpoints = []

            for bp_data in breakpoint_data:
                condition = bp_data.get("condition") if isinstance(bp_data.get("condition"), str) else None
                hit_condition = bp_data.get("hitCondition") if isinstance(bp_data.get("hitCondition"), str) else None
                log_message = bp_data.get("logMessage") if isinstance(bp_data.get("logMessage"), str) else None

                line = bp_data.get("line", 0)
                if not isinstance(line, int) or isinstance(line, bool) or line <= 0:
                    bp = Breakpoint(
                        id=self.next_id(),
                        file=normalized,
                        line=0,
                        requested_line=0,
                        verified=False,
                        condition=condition,
                        hit_condition=hit_condition,
                        log_message=log_message,
                    )
                    breakpoints.append(bp)
                    continue

                resolved = resolve_line(normalized, line)
                sig = (line, condition, hit_condition, log_message)
                reused = previous.get(sig)
                if reused:
                    bp = reused.pop(0)
                    bp.line = resolved or line
                    bp.verified = resolved is not None
                else:
                    bp = Breakpoint(
                        id=self.next_id(),
                        file=normalized,
                        line=resolved or line,
                        requested_line=line,
                        verified=resolved is not None,
                        condition=condition,
                        hit_condition=hit_condition,
                        log_message=log_message,
                    )
                file_bps[bp.id] = bp
                breakpoints.append(bp)

            if file_bps:
                self._breakpoints[key] = file_bps
            else:
                self._breakpoints.pop(key, None)

            self._rebuild_basename_index()

            return breakpoints

    def resolve_again(self, resolve_line: Callable[[str, int], int | None]) -> list[Breakpoint]:
        """
        Moves breakpoints to a new script and returns the changed ones.
        """

        changed = []

        with self._lock:
            for bps in self._breakpoints.values():
                for bp in bps.values():
                    resolved = resolve_line(bp.file, bp.requested_line)
                    line = resolved or bp.requested_line
                    verified = resolved is not None

                    if (line, verified) != (bp.line, bp.verified):
                        bp.line = line
                        bp.verified = verified
                        changed.append(bp)

            self._rebuild_basename_index()

        return changed

    def clear_all(self):
        with self._lock:
            self._breakpoints.clear()
            self._basenames_with_breakpoints.clear()

    def _rebuild_basename_index(self):
        self._basenames_with_breakpoints = {
            os.path.normcase(os.path.basename(path))
            for path, bps in self._breakpoints.items()
            if any(bp.verified for bp in bps.values())
        }

    def check_breakpoints(self, filename: str, line: int) -> list[Breakpoint]:
        """
        Returns all verified breakpoints at a line.
        """

        basename = os.path.normcase(os.path.basename(filename))
        with self._lock:
            if basename not in self._basenames_with_breakpoints:
                return []

            normalized = os.path.normcase(normalize_path(filename))
            file_bps = self._breakpoints.get(normalized)
            if not file_bps:
                return []
            return [bp for bp in file_bps.values() if bp.verified and bp.line == line]

    def has_breakpoints(self) -> bool:
        with self._lock:
            return bool(self._basenames_with_breakpoints)
