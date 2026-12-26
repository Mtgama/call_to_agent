import asyncio
import math
import struct

from phone_agent.agent.agy_worker import TaskSnapshot, WorkerState
from phone_agent.ai.concierge import ConciergeReply
from phone_agent.audio.vad import VoiceActivityDetector
from phone_agent.security.dtmf import PinGate
from phone_agent.voice.session import CallSession


def _speech_burst(frames: int = 5, silence_frames: int = 3) -> list[bytes]:
    n = 480  # 30ms @ 16kHz
    loud = struct.pack(
        f"<{n}h",
        *[int(7000 * math.sin(2 * math.pi * 440 * i / 16000)) for i in range(n)],
    )
    quiet = b"\x00\x00" * n
    return [loud] * frames + [quiet] * silence_frames


class FakeTransport:
    def __init__(self, frames: list[bytes]) -> None:
        self.frames = list(frames)
        self.started = False
        self.closed = False
        self.stopped_playback = 0
        self.drained = 0
        self.played: list[bytes] = []

    async def start(self) -> None:
        self.started = True

    async def read_frame(self, num_bytes: int) -> bytes | None:
        if self.frames:
            return self.frames.pop(0)
        await asyncio.sleep(0.02)
        return b"\x00" * num_bytes

    async def play_audio(self, audio_bytes: bytes) -> None:
        self.played.append(audio_bytes)

    async def stop_playback(self) -> None:
        self.stopped_playback += 1

    async def drain_input(self, duration_s: float = 0.25) -> None:
        self.drained += 1

    async def close(self) -> None:
        self.closed = True


class FakeAI:
    def __init__(self, transcripts: list[str]) -> None:
        self.transcripts = list(transcripts)
        self.synthesized: list[str] = []

    async def transcribe_wav(self, wav_bytes: bytes, language: str = "fa") -> str:
        return self.transcripts.pop(0) if self.transcripts else ""

    async def synthesize_speech(self, text: str) -> bytes:
        self.synthesized.append(text)
        return text.encode("utf-8")


class FakeConcierge:
    def __init__(self) -> None:
        self.received: list[str] = []
        self.announced: list[TaskSnapshot] = []

    async def handle_user_utterance(self, text: str) -> ConciergeReply:
        self.received.append(text)
        return ConciergeReply(spoken_text=f"پاسخ به {text}", should_hangup="خداحافظ" in text)

    async def announce_task_completion(self, snapshot: TaskSnapshot) -> ConciergeReply:
        self.announced.append(snapshot)
        return ConciergeReply(spoken_text="کار تمام شد.")


class FakeBackend:
    def __init__(self, completion: TaskSnapshot | None = None) -> None:
        self.cancelled = False
        self._completion = completion

    async def start_task(self, instruction: str, new_conversation: bool = False) -> None:
        pass

    def get_status(self) -> TaskSnapshot:
        return TaskSnapshot(state=WorkerState.RUNNING)

    async def cancel(self) -> None:
        self.cancelled = True

    def consume_completion(self) -> TaskSnapshot | None:
        item = self._completion
        self._completion = None
        return item


def _fast_vad() -> VoiceActivityDetector:
    return VoiceActivityDetector(
        sample_rate=16000,
        frame_ms=30,
        silence_ms=90,  # 3 frames
        max_utterance_ms=5000,
        pre_buffer_ms=60,
        energy_threshold=500.0,
    )


async def test_session_requires_pin_before_dispatching_and_hangs_up_on_three_failures() -> None:
    frames = _speech_burst() + _speech_burst() + _speech_burst()
    transport = FakeTransport(frames)
    ai = FakeAI(["0000", "1111", "2222"])
    concierge = FakeConcierge()
    backend = FakeBackend()
    hung_up = False

    async def on_hangup() -> None:
        nonlocal hung_up
        hung_up = True

    session = CallSession(
        transport=transport,
        vad=_fast_vad(),
        ai_client=ai,  # type: ignore[arg-type]
        concierge=concierge,  # type: ignore[arg-type]
        backend=backend,
        pin_gate=PinGate("9876", max_attempts=3),
        on_hangup=on_hangup,
    )
    stop_event = asyncio.Event()
    await asyncio.wait_for(session.run(stop_event), timeout=3.0)

    assert hung_up is True
    assert concierge.received == []
    assert backend.cancelled is True
    assert transport.closed is True


async def test_session_ignores_empty_or_punctuation_stt_transcripts() -> None:
    frames = _speech_burst() + _speech_burst() + _speech_burst()
    transport = FakeTransport(frames)
    ai = FakeAI(["", "...", "خداحافظ"])
    concierge = FakeConcierge()
    backend = FakeBackend()

    session = CallSession(
        transport=transport,
        vad=_fast_vad(),
        ai_client=ai,  # type: ignore[arg-type]
        concierge=concierge,  # type: ignore[arg-type]
        backend=backend,
        pin_gate=None,
    )
    stop_event = asyncio.Event()
    await asyncio.wait_for(session.run(stop_event), timeout=3.0)

    assert concierge.received == ["خداحافظ"]


async def test_session_proactively_announces_background_task_completion() -> None:
    done = TaskSnapshot(state=WorkerState.DONE, instruction="tests", response_text="all ok")
    transport = FakeTransport([])
    ai = FakeAI([])
    concierge = FakeConcierge()
    backend = FakeBackend(completion=done)
    stop_event = asyncio.Event()

    async def stop_soon() -> None:
        await asyncio.sleep(0.15)
        stop_event.set()

    session = CallSession(
        transport=transport,
        vad=_fast_vad(),
        ai_client=ai,  # type: ignore[arg-type]
        concierge=concierge,  # type: ignore[arg-type]
        backend=backend,
        pin_gate=None,
    )
    stopper = asyncio.create_task(stop_soon())
    await asyncio.wait_for(session.run(stop_event), timeout=3.0)
    await stopper

    assert concierge.announced == [done]
    assert "کار تمام شد." in ai.synthesized


async def test_session_cancels_backend_and_stops_tts_immediately_on_disconnect() -> None:
    transport = FakeTransport([])
    ai = FakeAI([])
    concierge = FakeConcierge()
    backend = FakeBackend()
    stop_event = asyncio.Event()

    async def disconnect_soon() -> None:
        await asyncio.sleep(0.08)
        stop_event.set()

    session = CallSession(
        transport=transport,
        vad=_fast_vad(),
        ai_client=ai,  # type: ignore[arg-type]
        concierge=concierge,  # type: ignore[arg-type]
        backend=backend,
        pin_gate=None,
    )
    trigger = asyncio.create_task(disconnect_soon())
    await asyncio.wait_for(session.run(stop_event), timeout=3.0)
    await trigger

    assert transport.stopped_playback >= 1
    assert backend.cancelled is True
    assert transport.closed is True


async def test_session_half_duplex_drains_audio_after_tts() -> None:
    frames = _speech_burst()
    transport = FakeTransport(frames)
    ai = FakeAI(["خداحافظ"])
    concierge = FakeConcierge()
    backend = FakeBackend()

    session = CallSession(
        transport=transport,
        vad=_fast_vad(),
        ai_client=ai,  # type: ignore[arg-type]
        concierge=concierge,  # type: ignore[arg-type]
        backend=backend,
        pin_gate=None,
    )
    stop_event = asyncio.Event()
    await asyncio.wait_for(session.run(stop_event), timeout=3.0)

    # At least initial greeting + final reply each drained input
    assert transport.drained >= 2
    assert len(transport.played) >= 2


async def test_session_disconnect_interrupts_active_play_audio_immediately() -> None:
    playback_started = asyncio.Event()

    class SlowPlayTransport(FakeTransport):
        async def play_audio(self, audio_bytes: bytes) -> None:
            playback_started.set()
            await asyncio.sleep(30.0)

    transport = SlowPlayTransport([])
    ai = FakeAI([])
    concierge = FakeConcierge()
    backend = FakeBackend()
    stop_event = asyncio.Event()

    session = CallSession(
        transport=transport,
        vad=_fast_vad(),
        ai_client=ai,  # type: ignore[arg-type]
        concierge=concierge,  # type: ignore[arg-type]
        backend=backend,
        pin_gate=None,
    )

    task = asyncio.create_task(session.run(stop_event))
    await asyncio.wait_for(playback_started.wait(), timeout=1.0)
    stop_event.set()
    await asyncio.wait_for(task, timeout=0.5)

    assert transport.stopped_playback >= 1
    assert backend.cancelled is True
    assert transport.closed is True


async def test_session_pin_gate_ignores_dtmf_in_vad_and_empty_digit_noise() -> None:
    def _tone(f1: int, f2: int, duration: float = 0.09) -> bytes:
        n = int(16000 * duration)
        return struct.pack(
            f"<{n}h",
            *[
                int(
                    12000
                    * (math.sin(2 * math.pi * f1 * i / 16000) + math.sin(2 * math.pi * f2 * i / 16000))
                    / 2
                )
                for i in range(n)
            ],
        )

    # 3 filler STT bursts with no digits ("ممنون", "بله", "الو") must NOT lock out the caller,
    # and DTMF digit '1' (697+1209) followed by pause + '2' (697+1336) must NOT trigger VAD->STT failure.
    tone_1 = _tone(697, 1209, 0.09)
    tone_2 = _tone(697, 1336, 0.09)
    quiet = b"\x00\x00" * 480
    dtmf_frames = [
        tone_1[0:960],
        tone_1[960:1920],
        tone_1[1920:2880],
        quiet,
        quiet,
        quiet,
        quiet,
        tone_2[0:960],
        tone_2[960:1920],
        tone_2[1920:2880],
    ]
    frames = _speech_burst() + _speech_burst() + _speech_burst() + dtmf_frames + _speech_burst()
    transport = FakeTransport(frames)
    ai = FakeAI(["ممنون", "بله", "الو", "خداحافظ"])
    concierge = FakeConcierge()
    backend = FakeBackend()
    gate = PinGate("12", max_attempts=3)

    session = CallSession(
        transport=transport,
        vad=_fast_vad(),
        ai_client=ai,  # type: ignore[arg-type]
        concierge=concierge,  # type: ignore[arg-type]
        backend=backend,
        pin_gate=gate,
    )
    stop_event = asyncio.Event()
    await asyncio.wait_for(session.run(stop_event), timeout=3.0)

    assert gate.is_verified is True
    assert gate.is_locked is False
    assert concierge.received == ["خداحافظ"]
