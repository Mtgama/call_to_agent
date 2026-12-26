from __future__ import annotations

import asyncio
import json
import logging
import os
import signal
import subprocess
import sys
import time
from dataclasses import dataclass, replace
from enum import Enum
from typing import Any, Protocol

from phone_agent.agent.state import ConversationStateStore
from phone_agent.config import Settings

logger = logging.getLogger(__name__)


def _spawn_process_group_kwargs() -> dict[str, Any]:
    if os.name == "nt":
        return {"creationflags": getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)}
    return {"start_new_session": True}


async def _terminate_process_tree(proc: asyncio.subprocess.Process) -> None:
    if proc.returncode is not None:
        return
    if os.name == "nt":
        try:
            killer = await asyncio.create_subprocess_exec(
                "taskkill",
                "/F",
                "/T",
                "/PID",
                str(proc.pid),
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            await asyncio.wait_for(killer.wait(), timeout=5.0)
        except Exception:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
        try:
            await asyncio.wait_for(proc.wait(), timeout=3.0)
        except asyncio.TimeoutError:
            pass
        return

    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    try:
        await asyncio.wait_for(proc.wait(), timeout=3.0)
    except asyncio.TimeoutError:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        try:
            await asyncio.wait_for(proc.wait(), timeout=2.0)
        except asyncio.TimeoutError:
            pass


class WorkerState(Enum):
    IDLE = "idle"
    RUNNING = "running"
    DONE = "done"
    ERROR = "error"
    CANCELLED = "cancelled"


@dataclass(frozen=True)
class TaskSnapshot:
    state: WorkerState = WorkerState.IDLE
    instruction: str = ""
    last_activity: str = ""
    conversation_id: str = ""
    response_text: str = ""
    error_text: str = ""


class AgentBackend(Protocol):
    async def start_task(self, instruction: str, new_conversation: bool = False) -> None: ...
    def get_status(self) -> TaskSnapshot: ...
    async def cancel(self) -> None: ...
    def consume_completion(self) -> TaskSnapshot | None: ...


class AgyCliBackend:
    """Async subprocess backend driving `agy --output-format stream-json`."""

    def __init__(
        self,
        settings: Settings,
        state_store: ConversationStateStore,
        executable: str = "agy",
    ) -> None:
        self._settings = settings
        self._state_store = state_store
        self._executable = executable
        self._proc: asyncio.subprocess.Process | None = None
        self._reader_task: asyncio.Task[None] | None = None
        self._cancel_requested = False
        self._pending_completion: TaskSnapshot | None = None
        self._result_override: TaskSnapshot | None = None
        saved_conv = state_store.load_last_conversation_id() or ""
        self._snapshot = TaskSnapshot(
            state=WorkerState.IDLE,
            conversation_id=saved_conv,
        )

    def get_status(self) -> TaskSnapshot:
        return self._snapshot

    def consume_completion(self) -> TaskSnapshot | None:
        item = self._pending_completion
        self._pending_completion = None
        return item

    def _build_env(self) -> dict[str, str]:
        env = os.environ.copy()
        if self._settings.agy_http_proxy:
            env["HTTP_PROXY"] = self._settings.agy_http_proxy
            env["http_proxy"] = self._settings.agy_http_proxy
        if self._settings.agy_https_proxy:
            env["HTTPS_PROXY"] = self._settings.agy_https_proxy
            env["https_proxy"] = self._settings.agy_https_proxy
        if self._settings.agy_all_proxy:
            env["ALL_PROXY"] = self._settings.agy_all_proxy
            env["all_proxy"] = self._settings.agy_all_proxy
        return env

    def _build_command(self, instruction: str, conversation_id: str) -> list[str]:
        cmd = [
            self._executable,
            "--output-format",
            "stream-json",
            "--disable-slash-commands",
            "--mode",
            self._settings.agy_mode,
        ]
        if self._settings.agy_model:
            cmd.extend(["--model", self._settings.agy_model])
        if self._settings.agy_dangerously_skip_permissions:
            cmd.append("--dangerously-skip-permissions")
        if conversation_id:
            cmd.extend(["--conversation", conversation_id])
        cmd.extend(["-p", instruction])
        return cmd

    async def start_task(self, instruction: str, new_conversation: bool = False) -> None:
        if self._proc is not None and self._proc.returncode is None:
            await self.cancel()

        self._cancel_requested = False
        self._pending_completion = None
        self._result_override = None
        conv_id = "" if new_conversation else (
            self._snapshot.conversation_id
            or self._state_store.load_last_conversation_id()
            or ""
        )

        cmd = self._build_command(instruction, conv_id)
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                cwd=str(self._settings.agy_workspace),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                limit=10 * 1024 * 1024,
                env=self._build_env(),
                **_spawn_process_group_kwargs(),
            )
        except OSError as exc:
            self._snapshot = TaskSnapshot(
                state=WorkerState.ERROR,
                instruction=instruction,
                last_activity="خطا در شروع اجرا",
                conversation_id=conv_id,
                error_text=str(exc),
            )
            self._pending_completion = self._snapshot
            raise

        self._proc = proc
        self._snapshot = TaskSnapshot(
            state=WorkerState.RUNNING,
            instruction=instruction,
            last_activity="شروع اجرا در Antigravity",
            conversation_id=conv_id,
        )
        self._reader_task = asyncio.create_task(self._read_process(proc))

    def _handle_event(self, payload: dict[str, Any]) -> None:
        event_type = str(payload.get("event", "")).lower()

        top_conv = payload.get("conversation_id")
        if isinstance(top_conv, str) and top_conv.strip():
            self._snapshot = replace(self._snapshot, conversation_id=top_conv.strip())
            self._state_store.save_last_conversation_id(top_conv.strip())

        if event_type == "result":
            result_obj = payload.get("result")
            if isinstance(result_obj, dict):
                res_conv = result_obj.get("conversation_id")
                if isinstance(res_conv, str) and res_conv.strip():
                    self._snapshot = replace(self._snapshot, conversation_id=res_conv.strip())
                    self._state_store.save_last_conversation_id(res_conv.strip())
                status = str(result_obj.get("status", "")).upper()
                response = str(result_obj.get("response", "") or "")
                error = str(result_obj.get("error", "") or "")
                if status == "ERROR" or error:
                    self._result_override = replace(
                        self._snapshot,
                        state=WorkerState.ERROR,
                        error_text=error or "Antigravity returned an error",
                        response_text=response,
                        last_activity="خطا در اجرا",
                    )
                else:
                    self._result_override = replace(
                        self._snapshot,
                        state=WorkerState.DONE,
                        response_text=response,
                        error_text="",
                        last_activity="انجام شد",
                    )
            return

        # Track intermediate tool or assistant activity for live status inquiries
        tool_name = payload.get("name") or payload.get("tool_name")
        summary = payload.get("summary") or payload.get("text") or payload.get("message")
        if tool_name and summary:
            activity = f"{tool_name}: {str(summary)[:120]}"
        elif tool_name:
            activity = f"اجرای ابزار {tool_name}"
        elif summary and isinstance(summary, str):
            activity = summary[:120]
        elif event_type:
            activity = f"وضعیت: {event_type}"
        else:
            return
        self._snapshot = replace(self._snapshot, last_activity=activity)

    async def _drain_stderr(self, stream: asyncio.StreamReader, max_bytes: int = 8192) -> bytes:
        tail = bytearray()
        while True:
            chunk = await stream.read(4096)
            if not chunk:
                break
            tail.extend(chunk)
            if len(tail) > max_bytes:
                del tail[: len(tail) - max_bytes]
        return bytes(tail)

    async def _read_process(self, proc: asyncio.subprocess.Process) -> None:
        assert proc.stdout is not None
        assert proc.stderr is not None
        stderr_task = asyncio.create_task(self._drain_stderr(proc.stderr))
        try:
            while True:
                try:
                    line_bytes = await proc.stdout.readline()
                except ValueError:
                    # Line exceeded stream limit; skip remainder safely
                    continue
                if not line_bytes:
                    break
                line = line_bytes.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                try:
                    payload = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(payload, dict):
                    self._handle_event(payload)

            stderr_bytes = await stderr_task
            rc = await proc.wait()

            if self._cancel_requested:
                self._snapshot = replace(
                    self._snapshot,
                    state=WorkerState.CANCELLED,
                    last_activity="لغو شد",
                )
                return

            if self._result_override is not None:
                final_snap = self._result_override
            elif rc == 0:
                final_snap = replace(
                    self._snapshot,
                    state=WorkerState.DONE,
                    last_activity="انجام شد",
                )
            else:
                err = stderr_bytes.decode("utf-8", errors="replace").strip()
                final_snap = replace(
                    self._snapshot,
                    state=WorkerState.ERROR,
                    error_text=err or f"agy exited with code {rc}",
                    last_activity="خطا در اجرا",
                )
            self._snapshot = final_snap
            self._pending_completion = final_snap
        except asyncio.CancelledError:
            stderr_task.cancel()
            try:
                await stderr_task
            except (asyncio.CancelledError, Exception):
                pass
            self._snapshot = replace(
                self._snapshot,
                state=WorkerState.CANCELLED,
                last_activity="لغو شد",
            )
            raise
        except Exception as exc:
            stderr_task.cancel()
            try:
                await stderr_task
            except (asyncio.CancelledError, Exception):
                pass
            err_snap = replace(
                self._snapshot,
                state=WorkerState.ERROR,
                error_text=str(exc),
                last_activity="خطا در خواندن خروجی",
            )
            self._snapshot = err_snap
            self._pending_completion = err_snap
        finally:
            if self._proc is proc:
                self._proc = None

    async def cancel(self) -> None:
        self._cancel_requested = True
        self._pending_completion = None
        proc = self._proc
        if proc is not None and proc.returncode is None:
            await _terminate_process_tree(proc)

        if self._reader_task is not None:
            if not self._reader_task.done():
                self._reader_task.cancel()
            try:
                await self._reader_task
            except (asyncio.CancelledError, Exception):
                pass
            self._reader_task = None

        self._proc = None
        if self._snapshot.state == WorkerState.RUNNING:
            self._snapshot = replace(
                self._snapshot,
                state=WorkerState.CANCELLED,
                last_activity="لغو شد",
            )
