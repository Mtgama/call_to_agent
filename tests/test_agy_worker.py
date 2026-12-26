import asyncio
import json
import os
import stat
import sys
from pathlib import Path

import pytest

from phone_agent.agent.agy_worker import AgyCliBackend, WorkerState
from phone_agent.agent.state import ConversationStateStore
from phone_agent.config import Settings


def _make_script(tmp_path: Path, name: str, body: str) -> str:
    script = tmp_path / name
    if os.name == "nt":
        py_file = tmp_path / f"{name}.py"
        py_file.write_text(body, encoding="utf-8")
        bat = tmp_path / f"{name}.cmd"
        bat.write_text(f'@echo off\r\n"{sys.executable}" "{py_file}" %*\r\n', encoding="utf-8")
        return str(bat)
    script.write_text(f"#!{sys.executable}\n{body}", encoding="utf-8")
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    return str(script)


def _settings(tmp_path: Path, **overrides) -> Settings:
    defaults = dict(
        base_url="https://api.avalai.ir/v1",
        aval_ai_api_key="sk-test",
        agy_workspace=tmp_path,
        agy_mode="auto",
        state_file=tmp_path / "state.json",
    )
    defaults.update(overrides)
    return Settings(**defaults)


def test_state_store_roundtrip_and_atomic_write(tmp_path: Path) -> None:
    store = ConversationStateStore(tmp_path / "nested" / "state.json")
    assert store.load_last_conversation_id() is None

    store.save_last_conversation_id("conv-101")
    assert store.load_last_conversation_id() == "conv-101"

    store.save_last_conversation_id("conv-202")
    assert store.load_last_conversation_id() == "conv-202"


async def test_agy_backend_parses_stream_json_and_resumes_conversation(tmp_path: Path) -> None:
    args_log = tmp_path / "args.json"
    exe = _make_script(
        tmp_path,
        "fake_agy.py",
        f"""
import json, sys
with open({str(args_log)!r}, "a", encoding="utf-8") as f:
    f.write(json.dumps(sys.argv[1:]) + "\\n")
print("WARNING: non-json noise line", flush=True)
print(json.dumps({{"event": "init", "conversation_id": "conv-42"}}), flush=True)
print(json.dumps({{"event": "tool_call", "name": "run_command", "summary": "running pytest"}}), flush=True)
print(json.dumps({{"event": "result", "result": {{"conversation_id": "conv-42", "status": "OK", "response": "Tests passed"}}}}), flush=True)
""",
    )
    store = ConversationStateStore(tmp_path / "state.json")
    backend = AgyCliBackend(_settings(tmp_path), store, executable=exe)

    await backend.start_task("run tests")
    for _ in range(100):
        if backend.get_status().state != WorkerState.RUNNING:
            break
        await asyncio.sleep(0.02)

    snap = backend.get_status()
    assert snap.state == WorkerState.DONE
    assert snap.response_text == "Tests passed"
    assert snap.conversation_id == "conv-42"
    assert store.load_last_conversation_id() == "conv-42"

    completed = backend.consume_completion()
    assert completed is not None and completed.response_text == "Tests passed"
    assert backend.consume_completion() is None

    # Second call resumes conv-42
    await backend.start_task("follow up")
    for _ in range(100):
        if backend.get_status().state != WorkerState.RUNNING:
            break
        await asyncio.sleep(0.02)

    # Third call starts fresh
    await backend.start_task("fresh start", new_conversation=True)
    for _ in range(100):
        if backend.get_status().state != WorkerState.RUNNING:
            break
        await asyncio.sleep(0.02)

    calls = [json.loads(line) for line in args_log.read_text(encoding="utf-8").splitlines()]
    assert "--conversation" not in calls[0]
    assert "--conversation" in calls[1]
    assert calls[1][calls[1].index("--conversation") + 1] == "conv-42"
    assert "--conversation" not in calls[2]


async def test_agy_backend_handles_error_result_gracefully(tmp_path: Path) -> None:
    exe = _make_script(
        tmp_path,
        "fake_agy_err.py",
        """
import json, sys
print(json.dumps({"event": "result", "result": {"conversation_id": "", "status": "ERROR", "response": "", "error": "quota exceeded"}}), flush=True)
sys.exit(1)
""",
    )
    store = ConversationStateStore(tmp_path / "state.json")
    backend = AgyCliBackend(_settings(tmp_path), store, executable=exe)

    await backend.start_task("do thing")
    for _ in range(100):
        if backend.get_status().state != WorkerState.RUNNING:
            break
        await asyncio.sleep(0.02)

    snap = backend.get_status()
    assert snap.state == WorkerState.ERROR
    assert "quota exceeded" in snap.error_text
    completed = backend.consume_completion()
    assert completed is not None and completed.state == WorkerState.ERROR


async def test_agy_backend_cancel_kills_process_group(tmp_path: Path) -> None:
    pid_file = tmp_path / "child.pid"
    exe = _make_script(
        tmp_path,
        "fake_agy_slow.py",
        f"""
import subprocess, sys, time
child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
with open({str(pid_file)!r}, "w", encoding="utf-8") as f:
    f.write(str(child.pid))
time.sleep(60)
""",
    )
    store = ConversationStateStore(tmp_path / "state.json")
    backend = AgyCliBackend(_settings(tmp_path), store, executable=exe)

    await backend.start_task("slow task")
    for _ in range(100):
        if pid_file.exists():
            break
        await asyncio.sleep(0.02)
    assert pid_file.exists()
    child_pid = int(pid_file.read_text(encoding="utf-8").strip())

    await backend.cancel()
    assert backend.get_status().state == WorkerState.CANCELLED

    # Confirm child process in process group was also terminated
    await asyncio.sleep(0.1)
    if os.name != "nt":
        with pytest.raises(ProcessLookupError):
            os.kill(child_pid, 0)


async def test_agy_backend_injects_proxy_only_when_configured(tmp_path: Path) -> None:
    env_dump = tmp_path / "env.json"
    exe = _make_script(
        tmp_path,
        "fake_agy_env.py",
        f"""
import json, os
with open({str(env_dump)!r}, "w", encoding="utf-8") as f:
    json.dump({{"HTTP_PROXY": os.environ.get("HTTP_PROXY"), "HTTPS_PROXY": os.environ.get("HTTPS_PROXY")}}, f)
print(json.dumps({{"event": "result", "result": {{"conversation_id": "c1", "status": "OK", "response": "ok"}}}}), flush=True)
""",
    )
    store = ConversationStateStore(tmp_path / "state.json")
    settings = _settings(
        tmp_path,
        agy_http_proxy="http://127.0.0.1:10809",
        agy_https_proxy="http://127.0.0.1:10809",
    )
    backend = AgyCliBackend(settings, store, executable=exe)

    await backend.start_task("check proxy")
    for _ in range(100):
        if backend.get_status().state != WorkerState.RUNNING:
            break
        await asyncio.sleep(0.02)

    dumped = json.loads(env_dump.read_text(encoding="utf-8"))
    assert dumped["HTTP_PROXY"] == "http://127.0.0.1:10809"
    assert dumped["HTTPS_PROXY"] == "http://127.0.0.1:10809"


async def test_agy_backend_handles_large_stderr_large_stdout_and_missing_exe(tmp_path: Path) -> None:
    exe = _make_script(
        tmp_path,
        "fake_agy_big.py",
        """
import json, sys
# Write >100 KiB to stderr before writing stdout (would deadlock if stderr isn't drained concurrently)
sys.stderr.write("E" * 120000 + "\\n")
sys.stderr.flush()
# Write a >100 KiB JSON line to stdout (exceeds default 64 KiB StreamReader limit)
big_text = "A" * 100000
print(json.dumps({"event": "result", "result": {"conversation_id": "big-1", "status": "OK", "response": big_text}}), flush=True)
""",
    )
    store = ConversationStateStore(tmp_path / "state.json")
    backend = AgyCliBackend(_settings(tmp_path), store, executable=exe)

    await backend.start_task("big output")
    for _ in range(150):
        if backend.get_status().state != WorkerState.RUNNING:
            break
        await asyncio.sleep(0.02)

    snap = backend.get_status()
    assert snap.state == WorkerState.DONE
    assert len(snap.response_text) == 100000
    assert backend.consume_completion() is not None

    # Missing executable must transition to ERROR (not remain stuck in RUNNING)
    missing_backend = AgyCliBackend(
        _settings(tmp_path), store, executable=str(tmp_path / "does_not_exist")
    )
    with pytest.raises(OSError):
        await missing_backend.start_task("boom")
    assert missing_backend.get_status().state == WorkerState.ERROR
