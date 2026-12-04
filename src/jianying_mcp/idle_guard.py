# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""IdleYieldGuard (10s keyboard/mouse silence auto-yield/resume) and clipboard preservation."""

from __future__ import annotations

import contextlib
import ctypes
import math
import os
import subprocess
import sys
import time
from typing import Any, Callable, Iterator, TypeVar

T = TypeVar("T")


class _CGPoint(ctypes.Structure):
    _fields_ = [("x", ctypes.c_double), ("y", ctypes.c_double)]


_CG = None
_CF = None


def _ensure_cg() -> tuple[Any, Any]:
    global _CG, _CF
    if _CG is not None and _CF is not None:
        return _CG, _CF
    cg = ctypes.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
    cf = ctypes.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
    cg.CGEventSourceSecondsSinceLastEventType.argtypes = [ctypes.c_int32, ctypes.c_uint32]
    cg.CGEventSourceSecondsSinceLastEventType.restype = ctypes.c_double
    cg.CGEventCreate.argtypes = [ctypes.c_void_p]
    cg.CGEventCreate.restype = ctypes.c_void_p
    cg.CGEventGetLocation.argtypes = [ctypes.c_void_p]
    cg.CGEventGetLocation.restype = _CGPoint
    cf.CFRelease.argtypes = [ctypes.c_void_p]
    _CG = cg
    _CF = cf
    return _CG, _CF


class UserTouchYield(RuntimeError):
    """Raised during wait/guard checks or cross-channel post-action checks on physical input."""


class UserTouchYieldAfterCommit(UserTouchYield):
    """Raised when user input interrupts after a non-idempotent edit already committed."""


class IdleYieldGuard:
    """Stop on physical mouse/keyboard touch and auto-resume pre-commit steps after silence."""

    K_ANY_INPUT = 0xFFFFFFFF
    K_KEY_DOWN = 10
    K_SCROLL_WHEEL = 22
    JITTER_TOL = 0.001

    def __init__(self, quiet_seconds: float | None = None) -> None:
        if quiet_seconds is not None:
            self.quiet_seconds = float(quiet_seconds)
        else:
            raw = os.environ.get("JIANYING_MCP_IDLE_SEC", os.environ.get("JY_IDLE_QUIET_SEC", "10.0"))
            self.quiet_seconds = float(raw)
        self.active = False
        self.last_ai_end_mono = 0.0
        self.idle_at_ai_end = 0.0
        self.hid_idle_at_ai_end = 0.0
        self.scroll_idle_at_ai_end = 0.0
        self.last_check_any_idle: float | None = None
        self.last_check_hid_idle: float | None = None
        self.last_check_scroll_idle: float | None = None
        self.expected_cursor: tuple[float, float] | None = None
        self.yield_events: list[dict[str, Any]] = []
        self._commit_stack: list[dict[str, Any]] = []
        self._standalone_committed = False
        self._standalone_commit_detail = ""
        self._in_action_baseline: dict[str, Any] | None = None

    @property
    def _op_committed(self) -> bool:
        if self._commit_stack:
            return bool(self._commit_stack[-1]["committed"])
        return self._standalone_committed

    @_op_committed.setter
    def _op_committed(self, value: bool) -> None:
        if self._commit_stack:
            self._commit_stack[-1]["committed"] = bool(value)
        else:
            self._standalone_committed = bool(value)

    @property
    def _op_commit_detail(self) -> str:
        if self._commit_stack:
            return str(self._commit_stack[-1]["detail"])
        return self._standalone_commit_detail

    @_op_commit_detail.setter
    def _op_commit_detail(self, value: str) -> None:
        if self._commit_stack:
            self._commit_stack[-1]["detail"] = str(value)
        else:
            self._standalone_commit_detail = str(value)

    @staticmethod
    def get_idle(source_state: int, event_type: int) -> float:
        cg, _ = _ensure_cg()
        return float(cg.CGEventSourceSecondsSinceLastEventType(source_state, event_type))

    def get_any_idle(self) -> float:
        return min(self.get_idle(1, self.K_ANY_INPUT), self.get_idle(0, self.K_ANY_INPUT))

    def get_hid_idle(self) -> float:
        return self.get_idle(1, self.K_ANY_INPUT)

    def get_key_idle(self) -> float:
        return min(self.get_idle(1, self.K_KEY_DOWN), self.get_idle(0, self.K_KEY_DOWN))

    def get_scroll_idle(self) -> float:
        return min(self.get_idle(1, self.K_SCROLL_WHEEL), self.get_idle(0, self.K_SCROLL_WHEEL))

    @staticmethod
    def get_cursor_pos() -> tuple[float, float]:
        cg, cf = _ensure_cg()
        ev = cg.CGEventCreate(None)
        if not ev:
            return (0.0, 0.0)
        try:
            pt = cg.CGEventGetLocation(ev)
            return (float(pt.x), float(pt.y))
        finally:
            cf.CFRelease(ev)

    def reset_commit_state(self) -> None:
        if self._commit_stack:
            self._commit_stack[-1]["committed"] = False
            self._commit_stack[-1]["detail"] = ""
        else:
            self._standalone_committed = False
            self._standalone_commit_detail = ""

    def mark_committed(self, detail: str = "gui_action") -> None:
        if self._commit_stack:
            # Propagate commit flag upward across nested non-idempotent scopes; stop at idempotent boundaries.
            for frame in reversed(self._commit_stack):
                frame["committed"] = True
                frame["detail"] = detail
                if frame["idempotent"]:
                    break
        else:
            self._standalone_committed = True
            self._standalone_commit_detail = detail

    def wait_for_silence(self, label: str = "") -> None:
        if self.quiet_seconds <= 0:
            self.active = True
            self._snapshot_baselines(mark_commit=False)
            return
        announced = False
        while True:
            idle_s = self.get_any_idle()
            if idle_s >= self.quiet_seconds:
                if announced:
                    print(
                        f"[IdleYieldGuard] Resuming '{label or 'task'}' after {idle_s:.1f}s continuous silence.",
                        file=sys.stderr,
                        flush=True,
                    )
                self.active = True
                self._snapshot_baselines(mark_commit=False)
                return
            if not announced:
                remain = max(0.0, self.quiet_seconds - idle_s)
                print(
                    f"[IdleYieldGuard] Waiting for {self.quiet_seconds:.0f}s keyboard/mouse silence before '{label or 'task'}' (idle={idle_s:.1f}s, ~{remain:.1f}s left)...",
                    file=sys.stderr,
                    flush=True,
                )
                announced = True
            time.sleep(0.10)

    def _snapshot_baselines(self, *, mark_commit: bool) -> None:
        if mark_commit:
            self.mark_committed("gui_action")
        if self.quiet_seconds > 0:
            # Warm/sample CoreGraphics idles BEFORE monotonic timestamp so syscall latency never skews toward false positives.
            any_idle = self.get_any_idle()
            hid_idle = self.get_hid_idle()
            scroll_idle = self.get_scroll_idle()
            cursor = self.get_cursor_pos()
            self.last_ai_end_mono = time.monotonic()
            self.idle_at_ai_end = any_idle
            self.hid_idle_at_ai_end = hid_idle
            self.scroll_idle_at_ai_end = scroll_idle
            self.last_check_any_idle = any_idle
            self.last_check_hid_idle = hid_idle
            self.last_check_scroll_idle = scroll_idle
            self.expected_cursor = cursor
        else:
            self.last_ai_end_mono = time.monotonic()
            self.idle_at_ai_end = 0.0
            self.hid_idle_at_ai_end = 0.0
            self.scroll_idle_at_ai_end = 0.0
            self.last_check_any_idle = None
            self.last_check_hid_idle = None
            self.last_check_scroll_idle = None
            self.expected_cursor = None

    def check_or_yield(self) -> None:
        if self.quiet_seconds <= 0:
            return
        if not self.active:
            self.wait_for_silence("initial")
        if self.expected_cursor is not None:
            cx, cy = self.get_cursor_pos()
            ex, ey = self.expected_cursor
            if math.hypot(cx - ex, cy - ey) > 4.0:
                self.active = False
                raise UserTouchYield(f"mouse_moved({ex:.0f},{ey:.0f}->{cx:.0f},{cy:.0f})")

        # Read monotonic timestamp BEFORE querying idles so CG IPC overhead can only make measured idles slightly >= expected.
        dt = max(0.0, time.monotonic() - self.last_ai_end_mono)

        scroll_idle = self.get_scroll_idle()
        exp_scroll = self.scroll_idle_at_ai_end + dt - self.JITTER_TOL
        if scroll_idle < exp_scroll or (
            self.last_check_scroll_idle is not None and scroll_idle + self.JITTER_TOL < self.last_check_scroll_idle
        ):
            self.active = False
            raise UserTouchYield(f"scroll_wheel({scroll_idle:.3f}s)")
        self.last_check_scroll_idle = scroll_idle

        hid_idle = self.get_hid_idle()
        exp_hid = self.hid_idle_at_ai_end + dt - self.JITTER_TOL
        if hid_idle < exp_hid or (
            self.last_check_hid_idle is not None and hid_idle + self.JITTER_TOL < self.last_check_hid_idle
        ):
            self.active = False
            raise UserTouchYield(f"hid_input(idle={hid_idle:.3f}s,dt={dt:.3f}s)")
        self.last_check_hid_idle = hid_idle

        any_idle = self.get_any_idle()
        exp_any = self.idle_at_ai_end + dt - self.JITTER_TOL
        if any_idle < exp_any or (
            self.last_check_any_idle is not None and any_idle + self.JITTER_TOL < self.last_check_any_idle
        ):
            self.active = False
            raise UserTouchYield(f"key_or_mouse_input(idle={any_idle:.3f}s,dt={dt:.3f}s)")
        self.last_check_any_idle = any_idle

    def begin_ai_action(self, action_kind: str = "generic") -> None:
        self.check_or_yield()
        if self.quiet_seconds > 0:
            key_idle = self.get_key_idle()
            scroll_idle = self.get_scroll_idle()
            hid_idle = self.get_hid_idle()
            cursor = self.get_cursor_pos()
            self._in_action_baseline = {
                "action_kind": action_kind,
                "key_idle": key_idle,
                "scroll_idle": scroll_idle,
                "hid_idle": hid_idle,
                "cursor": cursor,
                "mono": time.monotonic(),
            }
        else:
            self._in_action_baseline = None

    def end_ai_action(self, action_kind: str | None = None) -> None:
        base = self._in_action_baseline
        self._in_action_baseline = None
        self.mark_committed("gui_action")
        if self.quiet_seconds > 0 and base is not None:
            kind = action_kind or str(base["action_kind"])
            dt_call = max(0.0, time.monotonic() - float(base["mono"]))
            scroll_idle = self.get_scroll_idle()
            if scroll_idle < float(base["scroll_idle"]) + dt_call - self.JITTER_TOL:
                self.active = False
                raise UserTouchYield(f"scroll_during_{kind}_action({scroll_idle:.3f}s)")
            if kind in ("pointer", "non_input"):
                key_idle = self.get_key_idle()
                if key_idle < float(base["key_idle"]) + dt_call - self.JITTER_TOL:
                    self.active = False
                    raise UserTouchYield(f"key_during_{kind}_action({key_idle:.3f}s)")
            if kind in ("keyboard", "non_input"):
                cx, cy = self.get_cursor_pos()
                bx, by = base["cursor"]
                if math.hypot(cx - bx, cy - by) > 4.0:
                    self.active = False
                    raise UserTouchYield(f"mouse_moved_during_{kind}_action({bx:.0f},{by:.0f}->{cx:.0f},{cy:.0f})")
            if kind == "non_input":
                hid_idle = self.get_hid_idle()
                if hid_idle < float(base["hid_idle"]) + dt_call - self.JITTER_TOL:
                    self.active = False
                    raise UserTouchYield(f"hid_during_non_input_action({hid_idle:.3f}s)")
        self._snapshot_baselines(mark_commit=False)

    def guarded_sleep(self, sec: float) -> None:
        if self.quiet_seconds <= 0:
            time.sleep(max(0.0, sec))
            return
        deadline = time.monotonic() + max(0.0, sec)
        while True:
            self.check_or_yield()
            rem = deadline - time.monotonic()
            if rem <= 0:
                return
            time.sleep(min(0.04, rem))

    def record_yield(
        self,
        step_name: str,
        reason: str,
        *,
        aborted_after_commit: bool = False,
        resumed: bool | None = None,
    ) -> None:
        self.yield_events.append({
            "step": step_name,
            "reason": reason,
            "aborted_after_commit": bool(aborted_after_commit),
            "resumed": (not aborted_after_commit) if resumed is None else bool(resumed),
            "outcome": "aborted_after_commit" if aborted_after_commit else "resumed_after_silence",
            "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
        })
        if len(self.yield_events) > 50:
            self.yield_events = self.yield_events[-50:]


GUARD = IdleYieldGuard()


def run_with_idle_resume(
    step_name: str,
    fn: Callable[[], T],
    guard: IdleYieldGuard | None = None,
    on_yield: Callable[[UserTouchYield], None] | None = None,
    *,
    idempotent: bool = False,
) -> T:
    """Execute fn under IdleYieldGuard; yield on user input and refuse blind replay after non-idempotent commits."""
    g = guard or GUARD
    scope = {"idempotent": bool(idempotent), "committed": False, "detail": ""}
    g._commit_stack.append(scope)
    try:
        while True:
            scope["committed"] = False
            scope["detail"] = ""
            try:
                if not g.active:
                    g.wait_for_silence(step_name)
                else:
                    g.check_or_yield()
                return fn()
            except UserTouchYield as exc:
                after_commit = (not idempotent) and bool(scope["committed"])
                g.record_yield(
                    step_name,
                    str(exc),
                    aborted_after_commit=after_commit,
                    resumed=not after_commit,
                )
                if after_commit:
                    print(
                        f"[IdleYieldGuard] '{step_name}' aborted immediately after commit due to user input ({exc}).",
                        file=sys.stderr,
                        flush=True,
                    )
                    if on_yield:
                        on_yield(exc)
                    wrapped = UserTouchYieldAfterCommit(
                        f"'{step_name}' yielded after mutating step committed ({scope['detail']}): {exc}; "
                        "refusing automatic replay to prevent duplicate side effects"
                    )
                    if hasattr(exc, "partial_result"):
                        wrapped.partial_result = exc.partial_result
                    raise wrapped from exc
                print(
                    f"[IdleYieldGuard] '{step_name}' yielded to user input ({exc}); waiting {g.quiet_seconds:.0f}s silence to resume...",
                    file=sys.stderr,
                    flush=True,
                )
                if on_yield:
                    on_yield(exc)
    finally:
        if g._commit_stack and g._commit_stack[-1] is scope:
            g._commit_stack.pop()
        else:
            g._commit_stack = [f for f in g._commit_stack if f is not scope]


@contextlib.contextmanager
def clipboard_guard(text: str) -> Iterator[None]:
    """Temporarily place text on macOS pasteboard and restore user's previous clipboard right after."""
    prev_proc = subprocess.run(["pbpaste"], capture_output=True)
    subprocess.run(["pbcopy"], input=text.encode("utf-8"), check=True)
    try:
        yield
    finally:
        if prev_proc.returncode == 0:
            subprocess.run(["pbcopy"], input=prev_proc.stdout, check=False)
