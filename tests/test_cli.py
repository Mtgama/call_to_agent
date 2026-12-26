from pathlib import Path
from types import SimpleNamespace

import pytest

from phone_agent import cli


def test_cli_subcommands_parse_correctly() -> None:
    parser = cli.build_parser()

    args1 = parser.parse_args(["doctor"])
    assert args1.command == "doctor"

    args2 = parser.parse_args(["test-local", "--skip-pin", "--source", "mic1", "--sink", "spk1"])
    assert args2.command == "test-local"
    assert args2.skip_pin is True
    assert args2.source == "mic1"
    assert args2.sink == "spk1"

    args3 = parser.parse_args(["test-bt"])
    assert args3.command == "test-bt"

    args4 = parser.parse_args(["--env", "/tmp/x.env", "run"])
    assert args4.command == "run"
    assert args4.env == Path("/tmp/x.env")

    args5 = parser.parse_args(["call", "--skip-pin"])
    assert args5.command == "call"
    assert args5.number is None
    assert args5.skip_pin is True

    args6 = parser.parse_args(["sms-send", "-m", "سلام"])
    assert args6.command == "sms-send"
    assert args6.number is None
    assert args6.message == "سلام"


def test_cli_run_refuses_empty_allowed_callers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    for key in ("BASE_URL", "AVAL_AI_API_KEY", "ALLOWED_CALLERS"):
        monkeypatch.delenv(key, raising=False)

    env_file = tmp_path / ".env"
    env_file.write_text(
        "BASE_URL=https://api.avalai.ir/v1\nAVAL_AI_API_KEY=sk-secret-value\n",
        encoding="utf-8",
    )
    rc = cli.main(["--env", str(env_file), "run"])
    captured = capsys.readouterr()
    assert rc != 0
    assert "ALLOWED_CALLERS" in (captured.err + captured.out)
    assert "sk-secret-value" not in (captured.err + captured.out)


def test_cli_doctor_reports_checks_without_leaking_secrets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    for key in ("BASE_URL", "AVAL_AI_API_KEY", "ALLOWED_CALLERS"):
        monkeypatch.delenv(key, raising=False)

    secret = "sk-super-secret-do-not-print"
    env_file = tmp_path / ".env"
    env_file.write_text(
        f"BASE_URL=https://api.avalai.ir/v1\nAVAL_AI_API_KEY={secret}\nALLOWED_CALLERS=+989123456789\n",
        encoding="utf-8",
    )

    async def fake_cmd(*args: str) -> tuple[int, str]:
        if args[0] == "pactl":
            return 0, "53\tbluez_output.AA_BB_CC_DD_EE_FF.1\tPipeWire\ts16le\tIDLE\n"
        if args[0] == "adb":
            return 0, "List of devices attached\nEMU1\tdevice\n"
        if args[0] == "bluetoothctl":
            return 0, "Device AA:BB:CC:DD:EE:FF Android8\n"
        if args[0] == "agy":
            return 0, "agy 1.0.0\n"
        return 0, "ok"

    class FakeAI:
        def __init__(self, settings) -> None:
            pass

        async def chat(self, messages, tools=None):
            return SimpleNamespace(content="سلام")

        async def synthesize_speech(self, text: str) -> bytes:
            return b"FAKE_MP3"

        async def transcribe_wav(self, wav_bytes: bytes, language: str = "fa") -> str:
            return "سلام"

    async def fake_to_wav(audio_bytes: bytes) -> bytes:
        return b"RIFF....WAVE"

    monkeypatch.setattr(cli, "_run_cmd", fake_cmd)
    monkeypatch.setattr(cli, "AvalAIClient", FakeAI)
    monkeypatch.setattr(cli, "_audio_bytes_to_wav", fake_to_wav)
    monkeypatch.setattr(cli.shutil, "which", lambda name: f"/usr/bin/{name}")

    rc = cli.main(["--env", str(env_file), "doctor"])
    captured = capsys.readouterr()
    combined = captured.out + captured.err
    assert rc == 0
    assert secret not in combined
    assert "AvalAI" in combined
    if cli.sys.platform == "linux":
        assert "PipeWire" in combined
    else:
        assert "System Tools" in combined


async def test_cli_test_bt_handles_read_timeout_and_eof(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio
    from phone_agent.config import Settings
    from phone_agent.phone_gateway.adb_call import CallSnapshot, CallState

    class FakeController:
        def __init__(self, **kwargs) -> None:
            pass

        async def is_device_connected(self) -> bool:
            return True

        async def get_call_snapshot(self) -> CallSnapshot:
            return CallSnapshot(CallState.OFFHOOK, "+989123456789")

    class TimeoutThenEofTransport:
        def __init__(self, **kwargs) -> None:
            self.calls = 0
            self.closed = False

        async def start(self) -> None:
            pass

        async def play_audio(self, audio: bytes) -> None:
            pass

        async def drain_input(self, duration_s: float = 0.25) -> None:
            pass

        async def read_frame(self, num_bytes: int) -> bytes | None:
            self.calls += 1
            if self.calls == 1:
                await asyncio.sleep(1.0)  # triggers 0.5s TimeoutError in test-bt
            return None  # triggers EOF exit instead of spinning 20s

        async def close(self) -> None:
            self.closed = True

    class FakeAI:
        def __init__(self, settings) -> None:
            pass

        async def synthesize_speech(self, text: str) -> bytes:
            return b"MP3"

    monkeypatch.setattr(cli, "AdbCallController", FakeController)
    monkeypatch.setattr(cli, "create_bluetooth_transport", lambda _s: TimeoutThenEofTransport())
    monkeypatch.setattr(cli, "AvalAIClient", FakeAI)

    settings = Settings(
        base_url="https://api.avalai.ir/v1",
        aval_ai_api_key="sk-test",
        allowed_callers=("+989123456789",),
    )
    rc = await asyncio.wait_for(cli._cmd_test_bt(settings), timeout=2.0)
    assert rc == 1


async def test_watch_disconnect_handles_adb_errors() -> None:
    import asyncio

    class FlakyController:
        def __init__(self) -> None:
            self.calls = 0

        async def get_call_snapshot(self):
            self.calls += 1
            raise TimeoutError("adb hung")

    call_stop = asyncio.Event()
    daemon_stop = asyncio.Event()
    await asyncio.wait_for(
        cli._watch_disconnect(
            FlakyController(),  # type: ignore[arg-type]
            call_stop,
            daemon_stop,
            poll_interval=0.01,
            max_consecutive_errors=3,
        ),
        timeout=1.0,
    )
    assert call_stop.is_set() is True
