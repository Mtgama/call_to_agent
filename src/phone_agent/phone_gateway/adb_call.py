from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from enum import Enum

from phone_agent.security.phone_numbers import is_caller_allowed

logger = logging.getLogger(__name__)

_STATE_RE = re.compile(r"\bmCallState\s*=\s*(\d+)")
_NUMBER_RE = re.compile(r"\bmCallIncomingNumber\s*=\s*(.*)")
_TELECOM_ACTIVE_RE = re.compile(r"\bACTIVE\b")
_DIAL_ALLOWED_RE = re.compile(r"^\+?[0-9*#]+$")


class CallState(Enum):
    IDLE = 0
    RINGING = 1
    OFFHOOK = 2


@dataclass(frozen=True)
class CallSnapshot:
    state: CallState
    incoming_number: str = ""


def parse_telephony_registry(output: str) -> CallSnapshot:
    """Parse Android 8 `dumpsys telephony.registry` across single or dual SIM slots."""
    slots: list[tuple[CallState, str]] = []
    current_state: CallState | None = None
    current_number = ""

    def flush() -> None:
        nonlocal current_state, current_number
        if current_state is not None:
            slots.append((current_state, current_number))
            current_state = None
            current_number = ""

    for raw_line in output.splitlines():
        line = raw_line.strip()
        if line.startswith("Phone Id="):
            flush()
            continue

        state_match = _STATE_RE.search(line)
        if state_match:
            if current_state is not None:
                flush()
            code = int(state_match.group(1))
            if code == 1:
                current_state = CallState.RINGING
            elif code == 2:
                current_state = CallState.OFFHOOK
            else:
                current_state = CallState.IDLE
            continue

        num_match = _NUMBER_RE.search(line)
        if num_match:
            val = num_match.group(1).strip()
            if val.lower() in {"null", "none", ""}:
                val = ""
            current_number = val

    flush()

    for priority in (CallState.RINGING, CallState.OFFHOOK):
        for state, number in slots:
            if state == priority:
                return CallSnapshot(state=state, incoming_number=number)
    return CallSnapshot(state=CallState.IDLE, incoming_number="")


def parse_telecom_call_active(output: str) -> bool:
    """Return True if an active (answered) call exists inside the live mCalls section."""
    in_calls = False
    for raw_line in output.splitlines():
        stripped = raw_line.strip()
        if stripped.startswith("mCalls:"):
            in_calls = True
            continue
        if in_calls and (
            stripped.startswith("PhoneAccountRegistrar:")
            or stripped.startswith("Historical Calls:")
            or stripped.startswith("Analytics:")
        ):
            break
        if in_calls and stripped.startswith("[") and _TELECOM_ACTIVE_RE.search(stripped):
            return True
    return False


_ADB_TIMEOUT_S = 5.0


async def _default_adb_runner(args: list[str]) -> str:
    proc = await asyncio.create_subprocess_exec(
        "adb",
        *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=_ADB_TIMEOUT_S)
    except asyncio.TimeoutError as exc:
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        await proc.wait()
        raise TimeoutError(f"adb command timed out after {_ADB_TIMEOUT_S}s: {args}") from exc
    return stdout.decode("utf-8", errors="replace")


class AdbCallController:
    """Controls Android 8 incoming calls over USB ADB with fail-closed caller whitelisting."""

    def __init__(
        self,
        allowed_callers: Sequence[str],
        adb_serial: str = "",
        poll_interval: float = 0.5,
        adb_runner: Callable[[list[str]], Awaitable[str]] | None = None,
        answer_verify_delay: float = 0.6,
    ) -> None:
        self._allowed_callers = tuple(allowed_callers)
        self._adb_serial = adb_serial.strip()
        self._poll_interval = poll_interval
        self._adb_runner = adb_runner or _default_adb_runner
        self._answer_verify_delay = answer_verify_delay

    def _prefix(self) -> list[str]:
        return ["-s", self._adb_serial] if self._adb_serial else []

    async def _run_adb(self, *args: str) -> str:
        return await self._adb_runner([*self._prefix(), *args])

    async def is_device_connected(self) -> bool:
        out = await self._adb_runner(["devices"])
        for line in out.splitlines()[1:]:
            parts = line.strip().split()
            if len(parts) >= 2 and parts[1] == "device":
                if not self._adb_serial or parts[0] == self._adb_serial:
                    return True
        return False

    async def get_call_snapshot(self) -> CallSnapshot:
        out = await self._run_adb("shell", "dumpsys", "telephony.registry")
        return parse_telephony_registry(out)

    async def answer_call(self) -> None:
        await self._run_adb("shell", "input", "keyevent", "KEYCODE_HEADSETHOOK")
        await asyncio.sleep(self._answer_verify_delay)
        snap = await self.get_call_snapshot()
        if snap.state == CallState.RINGING:
            await self._run_adb("shell", "input", "keyevent", "KEYCODE_CALL")

    async def hangup_call(self) -> None:
        await self._run_adb("shell", "input", "keyevent", "KEYCODE_ENDCALL")

    async def dial_call(self, number: str) -> None:
        cleaned = number.strip().replace(" ", "").replace("-", "")
        if not _DIAL_ALLOWED_RE.match(cleaned):
            raise ValueError(f"Invalid dial number: {number!r}")
        await self._run_adb(
            "shell",
            "am",
            "start",
            "-a",
            "android.intent.action.CALL",
            "-d",
            f"tel:{cleaned}",
        )

    async def wait_for_call_active(
        self,
        timeout_s: float = 45.0,
        stop_event: asyncio.Event | None = None,
    ) -> bool:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout_s
        saw_offhook = False
        while loop.time() < deadline:
            if stop_event is not None and stop_event.is_set():
                return False
            telecom_out = await self._run_adb("shell", "dumpsys", "telecom")
            if parse_telecom_call_active(telecom_out):
                return True
            snap = await self.get_call_snapshot()
            if snap.state == CallState.OFFHOOK:
                saw_offhook = True
            elif saw_offhook and snap.state == CallState.IDLE:
                return False
            await asyncio.sleep(self._poll_interval)
        return False

    async def wait_for_allowed_call(
        self, stop_event: asyncio.Event | None = None
    ) -> CallSnapshot:
        last_rejected_number: str | None = None
        while True:
            if stop_event is not None and stop_event.is_set():
                raise asyncio.CancelledError("Controller stopped")

            snap = await self.get_call_snapshot()
            if snap.state == CallState.IDLE:
                last_rejected_number = None
            elif snap.state == CallState.RINGING:
                if is_caller_allowed(snap.incoming_number, self._allowed_callers):
                    logger.info("Authorized call detected; answering.")
                    await self.answer_call()
                    return snap
                if snap.incoming_number != last_rejected_number:
                    logger.warning("Ignoring unauthorized incoming call.")
                    last_rejected_number = snap.incoming_number

            await asyncio.sleep(self._poll_interval)
