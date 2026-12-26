from __future__ import annotations

import asyncio
import json
import logging
import time
import urllib.error
import urllib.request
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import Any, Protocol

from phone_agent.phone_gateway.adb_call import _default_adb_runner
from phone_agent.security.phone_numbers import is_caller_allowed, normalize_phone_number

logger = logging.getLogger(__name__)

BRIDGE_PACKAGE = "com.phoneagent.smsbridge"
BRIDGE_ACTIVITY = f"{BRIDGE_PACKAGE}/.MainActivity"
BRIDGE_REMOTE_PORT = 18765


@dataclass(frozen=True)
class IncomingSms:
    sms_id: str
    sender: str
    body: str
    timestamp_ms: int


class SmsGateway(Protocol):
    async def ensure_ready(self) -> None: ...
    async def poll_incoming(self) -> list[IncomingSms]: ...
    async def send_sms(self, to: str, body: str) -> int: ...


class AdbSmsBridgeGateway:
    """USB-forwarded HTTP bridge to com.phoneagent.smsbridge with strict number whitelisting."""

    def __init__(
        self,
        allowed_numbers: Sequence[str],
        adb_serial: str = "",
        adb_runner: Callable[[list[str]], Awaitable[str]] | None = None,
        http_requester: Callable[[str, str, dict[str, Any] | None], Awaitable[dict[str, Any]]] | None = None,
        initial_since_ms: int | None = None,
    ) -> None:
        self._allowed_numbers = tuple(allowed_numbers)
        self._adb_serial = adb_serial.strip()
        self._adb_runner = adb_runner or _default_adb_runner
        self._http_requester = http_requester
        self._local_port: int | None = None
        self._since_ms = initial_since_ms if initial_since_ms is not None else int(time.time() * 1000)
        self._seen_ids: set[str] = set()
        self._seen_sigs: set[tuple[str, str]] = set()

    @property
    def local_port(self) -> int | None:
        return self._local_port

    def _prefix(self) -> list[str]:
        return ["-s", self._adb_serial] if self._adb_serial else []

    async def _run_adb(self, *args: str) -> str:
        return await self._adb_runner([*self._prefix(), *args])

    async def _request(
        self, method: str, path: str, body: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        if self._http_requester is not None:
            return await self._http_requester(method, path, body)
        if self._local_port is None:
            raise RuntimeError("SMS bridge is not initialized; call ensure_ready() first.")

        url = f"http://127.0.0.1:{self._local_port}{path}"

        def _sync_req() -> dict[str, Any]:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
            headers = {"Content-Type": "application/json; charset=utf-8"} if data is not None else {}
            req = urllib.request.Request(url, data=data, headers=headers, method=method)
            with urllib.request.urlopen(req, timeout=8.0) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
            return json.loads(raw) if raw else {}

        return await asyncio.to_thread(_sync_req)

    async def ensure_ready(self) -> None:
        if self._local_port is None:
            port_out = (await self._run_adb("forward", "tcp:0", f"tcp:{BRIDGE_REMOTE_PORT}")).strip()
            last_line = port_out.splitlines()[-1].strip() if port_out else ""
            if not last_line.isdigit():
                raise RuntimeError(f"Failed to forward SMS bridge port over ADB: {port_out!r}")
            self._local_port = int(last_line)

        await self._run_adb("shell", "am", "start", "-n", BRIDGE_ACTIVITY)

        last_err: Exception | None = None
        for _ in range(10):
            try:
                res = await self._request("GET", "/health")
                if res.get("ok"):
                    return
            except Exception as exc:
                last_err = exc
            await asyncio.sleep(0.3)
        raise RuntimeError(f"Android SMS bridge health check failed: {last_err}")

    async def poll_incoming(self) -> list[IncomingSms]:
        res = await self._request("GET", f"/poll?since={self._since_ms}")
        if not res.get("ok"):
            return []

        accepted: list[IncomingSms] = []
        for item in res.get("messages", []):
            if not isinstance(item, dict):
                continue
            sms_id = str(item.get("id", "")).strip()
            sender = str(item.get("sender", "")).strip()
            body = str(item.get("body", "")).strip()
            ts = int(item.get("timestamp", 0) or 0)
            if not body or not sender:
                continue
            if ts > self._since_ms:
                self._since_ms = ts

            norm_sender = normalize_phone_number(sender)
            sig = (norm_sender, body)
            if (sms_id and sms_id in self._seen_ids) or sig in self._seen_sigs:
                continue
            if sms_id:
                self._seen_ids.add(sms_id)
            self._seen_sigs.add(sig)
            if len(self._seen_ids) > 500:
                self._seen_ids.clear()
            if len(self._seen_sigs) > 500:
                self._seen_sigs.clear()

            if not is_caller_allowed(sender, self._allowed_numbers):
                logger.debug("Ignoring SMS from unauthorized sender.")
                continue

            accepted.append(
                IncomingSms(
                    sms_id=sms_id or f"sms-{ts}",
                    sender=sender,
                    body=body,
                    timestamp_ms=ts,
                )
            )
        return accepted

    async def send_sms(self, to: str, body: str) -> int:
        cleaned_to = to.strip()
        cleaned_body = body.strip()
        if not cleaned_to or not cleaned_body:
            raise ValueError("SMS recipient and body must be non-empty")
        if not is_caller_allowed(cleaned_to, self._allowed_numbers):
            raise PermissionError("Recipient number is not in allowed numbers list")

        res = await self._request("POST", "/send", {"to": cleaned_to, "body": cleaned_body})
        if not res.get("ok"):
            raise RuntimeError(f"SMS send failed: {res.get('error', 'unknown error')}")
        return int(res.get("parts", 1))
