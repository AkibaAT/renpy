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

"""Stores, finds and verifies breakpoints."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Callable, Optional

from .script_index import normalize_path


@dataclass(slots=True)
class Breakpoint:
    """Represents a single breakpoint."""

    id: int
    file: str  # Normalized file path
    line: int  # The line it stops at
    requested_line: int = 0  # The line it was set on
    verified: bool = True  # Whether the breakpoint is at a valid location
    condition: Optional[str] = None  # Optional condition expression
    hit_condition: Optional[str] = None  # Optional hit count condition (e.g., ">5", "==10")
    log_message: Optional[str] = None  # Optional log message (for logpoints)
    hit_count: int = field(default=0, compare=False)  # Number of times hit

    def to_dap(self) -> dict:
        """Convert to DAP Breakpoint format."""
        return {
            "id": self.id,
            "verified": self.verified,
            "line": self.line,
            "source": {"path": self.file},
        }

    def matches_hit_count(self) -> bool:
        """Check the hit condition, such as ">5" or "%2"."""
        condition = (self.hit_condition or "").strip()
        count = self.hit_count

        if not condition:
            return True

        try:
            if condition.startswith(">="):
                return count >= int(condition[2:])
            elif condition.startswith("<="):
                return count <= int(condition[2:])
            elif condition.startswith("=="):
                return count == int(condition[2:])
            elif condition.startswith("!="):
                return count != int(condition[2:])
            elif condition.startswith(">"):
                return count > int(condition[1:])
            elif condition.startswith("<"):
                return count < int(condition[1:])
            elif condition.startswith("%"):
                n = int(condition[1:])
                return n > 0 and count % n == 0
            else:
                return count == int(condition)
        except ValueError:
            return True


class BreakpointManager:
    """Keeps breakpoints by normalized path, for quick lookups."""

    def __init__(self):
        # Maps normalized paths to breakpoints by line.
        self._breakpoints: dict[str, dict[int, Breakpoint]] = {}
        self._next_id = 1

        # File names with breakpoints, to rule files out quickly.
        self._basenames_with_breakpoints: set[str] = set()

    def set_breakpoints(
        self,
        file: str,
        breakpoint_data: list[dict],
        resolve_line: Callable[[str, int], Optional[int]],
    ) -> list[Breakpoint]:
        """Replace the breakpoints of a file."""
        normalized = normalize_path(file)

        # Clear existing breakpoints for this file
        self._breakpoints[normalized] = {}

        # Create new breakpoints
        breakpoints = []
        for bp_data in breakpoint_data:
            line = bp_data.get("line", 0)
            if not line:
                continue

            resolved = resolve_line(normalized, line)

            bp = Breakpoint(
                id=self._next_id,
                file=normalized,
                line=resolved or line,
                requested_line=line,
                verified=resolved is not None,
                condition=bp_data.get("condition"),
                hit_condition=bp_data.get("hitCondition"),
                log_message=bp_data.get("logMessage"),
            )
            self._next_id += 1
            self._breakpoints[normalized][bp.line] = bp
            breakpoints.append(bp)

        # Update basename index
        self._rebuild_basename_index()

        return breakpoints

    def resolve_again(self, resolve_line: Callable[[str, int], Optional[int]]) -> list[Breakpoint]:
        """Move breakpoints to a new script. Returns the changed ones."""
        changed = []

        for file, bps in self._breakpoints.items():
            for bp in bps.values():
                resolved = resolve_line(file, bp.requested_line)
                line = resolved or bp.requested_line
                verified = resolved is not None

                if (line, verified) != (bp.line, bp.verified):
                    bp.line = line
                    bp.verified = verified
                    changed.append(bp)

            self._breakpoints[file] = {bp.line: bp for bp in bps.values()}

        return changed

    def clear_all(self) -> None:
        """Clear all breakpoints."""
        self._breakpoints.clear()
        self._basenames_with_breakpoints.clear()

    def _rebuild_basename_index(self) -> None:
        """Rebuild the basename index for fast rejection."""
        self._basenames_with_breakpoints = {
            os.path.basename(path)
            for path, bps in self._breakpoints.items()
            if bps  # Only include files with actual breakpoints
        }

    def check_breakpoint(self, filename: str, line: int) -> Optional[Breakpoint]:
        """Return the verified breakpoint at a line, or None."""
        # Fast path: check basename first to avoid expensive normalization
        basename = os.path.basename(filename)
        if basename not in self._basenames_with_breakpoints:
            return None

        # Slower path: normalize and check exact match
        normalized = normalize_path(filename)
        file_bps = self._breakpoints.get(normalized)
        if file_bps:
            bp = file_bps.get(line)
            if bp and bp.verified:
                return bp
        return None

    def has_breakpoints(self) -> bool:
        """Check if any breakpoints are set. O(1) operation."""
        return bool(self._basenames_with_breakpoints)
