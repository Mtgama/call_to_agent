import json
from types import SimpleNamespace

import pytest

from phone_agent.agent.agy_worker import TaskSnapshot, WorkerState
from phone_agent.ai.avalai import AvalAIClient
from phone_agent.ai.concierge import ConciergeReply, VoiceConcierge
from phone_agent.config import Settings


class FakeBackend:
    def __init__(self) -> None:
        self.started: list[tuple[str, bool]] = []
        self.cancelled = False
        self.status = TaskSnapshot(state=WorkerState.IDLE)

    async def start_task(self, instruction: str, new_conversation: bool = False) -> None:
        self.started.append((instruction, new_conversation))
        self.status = TaskSnapshot(
            state=WorkerState.RUNNING,
            instruction=instruction,
            last_activity="running pytest",
        )

    def get_status(self) -> TaskSnapshot:
        return self.status

    async def cancel(self) -> None:
        self.cancelled = True
        self.status = TaskSnapshot(state=WorkerState.CANCELLED, last_activity="لغو شد")

    def consume_completion(self) -> TaskSnapshot | None:
        return None


def _tool_call(call_id: str, name: str, args: dict) -> SimpleNamespace:
    return SimpleNamespace(
        id=call_id,
        type="function",
        function=SimpleNamespace(name=name, arguments=json.dumps(args)),
    )


class ScriptedAI:
    def __init__(self, responses: list[SimpleNamespace]) -> None:
        self.responses = list(responses)
        self.calls: list[list[dict]] = []

    async def chat(self, messages: list[dict], tools: list[dict] | None = None):
        self.calls.append(list(messages))
        return self.responses.pop(0)


async def test_concierge_dispatches_tool_and_returns_spoken_persian() -> None:
    backend = FakeBackend()
    # Dispatch should return instant cached Persian ack WITHOUT needing a 2nd LLM round-trip
    ai = ScriptedAI(
        [
            SimpleNamespace(
                content=None,
                tool_calls=[
                    _tool_call(
                        "tc1",
                        "dispatch_to_antigravity",
                        {"instruction": "run pytest", "new_conversation": False},
                    )
                ],
            ),
        ]
    )
    concierge = VoiceConcierge(ai, backend)  # type: ignore[arg-type]
    reply = await concierge.handle_user_utterance("تست‌ها رو اجرا کن")

    assert isinstance(reply, ConciergeReply)
    assert reply.should_hangup is False
    assert "آنتی‌گرویتی" in reply.spoken_text
    assert backend.started == [("run pytest", False)]
    assert len(ai.calls) == 1


async def test_concierge_executes_instant_system_command() -> None:
    backend = FakeBackend()
    ran: list[tuple[str, bool]] = []

    async def fake_cmd(command: str, background: bool) -> str:
        ran.append((command, background))
        return "Volume set to 80%"

    ai = ScriptedAI(
        [
            SimpleNamespace(
                content=None,
                tool_calls=[
                    _tool_call(
                        "tc_sys",
                        "run_system_command",
                        {"command": "wpctl set-volume @DEFAULT_AUDIO_SINK@ 15%+", "background": False},
                    )
                ],
            ),
            SimpleNamespace(content="صدا رو زیاد کردم.", tool_calls=[]),
        ]
    )
    concierge = VoiceConcierge(ai, backend, system_command_runner=fake_cmd)  # type: ignore[arg-type]
    reply = await concierge.handle_user_utterance("صدا رو زیاد کن")

    assert ran == [("wpctl set-volume @DEFAULT_AUDIO_SINK@ 15%+", False)]
    assert "زیاد" in reply.spoken_text


async def test_concierge_send_sms_uses_default_recipient() -> None:
    backend = FakeBackend()
    sent: list[tuple[str, str]] = []

    async def fake_sms(to: str, body: str) -> int:
        sent.append((to, body))
        return 1

    ai = ScriptedAI(
        [
            SimpleNamespace(
                content=None,
                tool_calls=[
                    _tool_call("tc_sms", "send_sms", {"message": "کار انجام شد"})
                ],
            ),
            SimpleNamespace(content="پیامک ارسال شد.", tool_calls=[]),
        ]
    )
    concierge = VoiceConcierge(
        ai,  # type: ignore[arg-type]
        backend,
        sms_sender=fake_sms,
        default_sms_recipient="09120000002",
    )
    reply = await concierge.handle_user_utterance("برام پیامک بفرست که کار انجام شد")
    assert sent == [("09120000002", "کار انجام شد")]
    assert "پیامک" in reply.spoken_text


async def test_concierge_disables_system_command_when_opted_out() -> None:
    backend = FakeBackend()
    ran = False

    async def fake_cmd(command: str, background: bool) -> str:
        nonlocal ran
        ran = True
        return "should not run"

    ai = ScriptedAI(
        [
            SimpleNamespace(
                content=None,
                tool_calls=[
                    _tool_call("tc1", "run_system_command", {"command": "echo hi"})
                ],
            ),
            SimpleNamespace(content="اجرای دستور سیستمی غیرفعال است.", tool_calls=[]),
        ]
    )
    concierge = VoiceConcierge(
        ai,  # type: ignore[arg-type]
        backend,
        system_command_runner=fake_cmd,
        allow_system_commands=False,
    )
    await concierge.handle_user_utterance("یه دستور اجرا کن")
    assert ran is False


async def test_avalai_client_caches_repeated_tts_phrases() -> None:
    tts_calls = 0

    class FakeSpeechResponse:
        async def aread(self) -> bytes:
            return b"CACHED_MP3"

    class FakeSpeech:
        async def create(self, **kwargs):
            nonlocal tts_calls
            tts_calls += 1
            return FakeSpeechResponse()

    fake_openai = SimpleNamespace(
        audio=SimpleNamespace(transcriptions=None, speech=FakeSpeech()),
        chat=SimpleNamespace(completions=None),
    )
    settings = Settings(
        base_url="https://api.avalai.ir/v1",
        aval_ai_api_key="sk-test",
    )
    client = AvalAIClient(settings, client=fake_openai)  # type: ignore[arg-type]
    a1 = await client.synthesize_speech("سلام")
    a2 = await client.synthesize_speech("سلام")
    assert a1 == b"CACHED_MP3" and a2 == b"CACHED_MP3"
    assert tts_calls == 1


async def test_concierge_checks_status_and_cancels_task() -> None:
    backend = FakeBackend()
    backend.status = TaskSnapshot(
        state=WorkerState.RUNNING,
        instruction="refactor auth",
        last_activity="ویرایش auth.py",
    )
    ai = ScriptedAI(
        [
            SimpleNamespace(
                content=None,
                tool_calls=[_tool_call("tc1", "get_antigravity_status", {})],
            ),
            SimpleNamespace(
                content="الان در حال ویرایش فایل auth هست.",
                tool_calls=[],
            ),
            SimpleNamespace(
                content=None,
                tool_calls=[_tool_call("tc2", "cancel_antigravity_task", {})],
            ),
            SimpleNamespace(
                content="کار متوقف شد.",
                tool_calls=[],
            ),
        ]
    )
    concierge = VoiceConcierge(ai, backend)  # type: ignore[arg-type]
    r1 = await concierge.handle_user_utterance("تا کجا پیش رفت؟")
    assert "auth" in r1.spoken_text

    r2 = await concierge.handle_user_utterance("لغوش کن")
    assert backend.cancelled is True
    assert "متوقف" in r2.spoken_text


async def test_concierge_hangup_tool_sets_flag() -> None:
    backend = FakeBackend()
    ai = ScriptedAI(
        [
            SimpleNamespace(
                content=None,
                tool_calls=[_tool_call("tc1", "hangup_call", {"reason": "user goodbye"})],
            ),
            SimpleNamespace(content="خداحافظ!", tool_calls=[]),
        ]
    )
    concierge = VoiceConcierge(ai, backend)  # type: ignore[arg-type]
    reply = await concierge.handle_user_utterance("ممنون خداحافظ")
    assert reply.should_hangup is True
    assert "خداحافظ" in reply.spoken_text


async def test_announce_task_completion_summarizes_result_and_errors() -> None:
    backend = FakeBackend()
    ai = ScriptedAI(
        [
            SimpleNamespace(content="همه ۱۲ تست بدون خطا پاس شدند.", tool_calls=[]),
            SimpleNamespace(content="متاسفانه اجرا به خطا خورد.", tool_calls=[]),
        ]
    )
    concierge = VoiceConcierge(ai, backend)  # type: ignore[arg-type]

    done_snap = TaskSnapshot(
        state=WorkerState.DONE,
        instruction="run tests",
        response_text="```bash\n12 passed in 0.4s\n```",
    )
    r_done = await concierge.announce_task_completion(done_snap)
    assert "۱۲ تست" in r_done.spoken_text

    err_snap = TaskSnapshot(
        state=WorkerState.ERROR,
        instruction="deploy",
        error_text="Permission denied",
    )
    r_err = await concierge.announce_task_completion(err_snap)
    assert "خطا" in r_err.spoken_text


async def test_avalai_client_passes_correct_endpoints_and_voice_params() -> None:
    recorded: dict[str, object] = {}

    class FakeTranscriptions:
        async def create(self, **kwargs):
            recorded["stt"] = kwargs
            return SimpleNamespace(text="سلام دنیا")

    class FakeSpeechResponse:
        async def aread(self) -> bytes:
            return b"FAKE_MP3_BYTES"

    class FakeSpeech:
        async def create(self, **kwargs):
            recorded["tts"] = kwargs
            return FakeSpeechResponse()

    class FakeCompletions:
        async def create(self, **kwargs):
            recorded["chat"] = kwargs
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content="ok", tool_calls=[]))]
            )

    fake_openai = SimpleNamespace(
        audio=SimpleNamespace(transcriptions=FakeTranscriptions(), speech=FakeSpeech()),
        chat=SimpleNamespace(completions=FakeCompletions()),
    )
    settings = Settings(
        base_url="https://api.avalai.ir/v1",
        aval_ai_api_key="sk-test",
        stt_model="groq.whisper-large-v3-turbo",
        tts_model="gemini-2.5-flash-tts",
        tts_voice="Zephyr",
        concierge_model="gemini-2.5-flash",
    )
    client = AvalAIClient(settings, client=fake_openai)  # type: ignore[arg-type]

    text = await client.transcribe_wav(b"RIFF....", language="fa")
    assert text == "سلام دنیا"
    stt_kwargs = recorded["stt"]
    assert isinstance(stt_kwargs, dict)
    assert stt_kwargs["model"] == "groq.whisper-large-v3-turbo"
    assert stt_kwargs["language"] == "fa"
    assert stt_kwargs["file"] == ("audio.wav", b"RIFF....", "audio/wav")

    audio = await client.synthesize_speech("سلام")
    assert audio == b"FAKE_MP3_BYTES"
    tts_kwargs = recorded["tts"]
    assert isinstance(tts_kwargs, dict)
    assert tts_kwargs["model"] == "gemini-2.5-flash-tts"
    assert tts_kwargs["input"] == "سلام"


async def test_concierge_trim_history_never_orphans_tool_messages() -> None:
    backend = FakeBackend()
    responses = []
    # 5 turns where each turn issues 2 parallel tool calls (4 messages per turn = 20+ total)
    for idx in range(6):
        responses.append(
            SimpleNamespace(
                content=None,
                tool_calls=[
                    _tool_call(f"tc_{idx}_a", "get_antigravity_status", {}),
                    _tool_call(f"tc_{idx}_b", "get_antigravity_status", {}),
                ],
            )
        )
        responses.append(SimpleNamespace(content=f"جواب {idx}", tool_calls=[]))

    ai = ScriptedAI(responses)
    concierge = VoiceConcierge(ai, backend, max_history=6)  # type: ignore[arg-type]

    for idx in range(6):
        await concierge.handle_user_utterance(f"سؤال {idx}")

    # Every call sent to the LLM must start with system followed by a user message (never orphaned tool/assistant)
    for sent_messages in ai.calls:
        assert sent_messages[0]["role"] == "system"
        assert len(sent_messages) >= 2
        assert sent_messages[1]["role"] == "user"
        for i, msg in enumerate(sent_messages):
            if msg["role"] == "tool":
                # Must have an earlier assistant message with tool_calls in the same window
                assert any(
                    m["role"] == "assistant" and m.get("tool_calls")
                    for m in sent_messages[:i]
                )
