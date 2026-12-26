from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable

from phone_agent.agent.agy_worker import AgentBackend
from phone_agent.ai.avalai import AvalAIClient
from phone_agent.ai.concierge import VoiceConcierge
from phone_agent.audio.transport import AudioTransport
from phone_agent.audio.vad import VoiceActivityDetector, pcm_to_wav
from phone_agent.security.dtmf import PinGate, detect_dtmf_digit, extract_spoken_pin

logger = logging.getLogger(__name__)

_FRAME_BYTES = 960  # 30ms @ 16kHz mono s16le
_STRIP_CHARS = " .،؟?!…\n\r\t-–—,;:\"'()[]{}"

PIN_PROMPT_PHRASE = "سلام. لطفاً رمز ورود را بزنید یا بگویید."
GREETING_PHRASE = "وصل شدید. در خدمتم."
PIN_WRONG_PHRASE = "رمز اشتباه است، لطفاً دوباره وارد کنید."
PIN_NO_DIGITS_PHRASE = "عددی شنیده نشد، لطفاً رمز را دوباره بزنید یا بگویید."
PIN_LOCKED_PHRASE = "رمز ورود سه بار اشتباه بود. تماس قطع می‌شود."

SESSION_STATIC_PHRASES = (
    PIN_PROMPT_PHRASE,
    GREETING_PHRASE,
    PIN_WRONG_PHRASE,
    PIN_NO_DIGITS_PHRASE,
    PIN_LOCKED_PHRASE,
)


class CallSession:
    """Half-duplex voice loop coordinating PIN verification, AvalAI Concierge, and Antigravity."""

    def __init__(
        self,
        transport: AudioTransport,
        vad: VoiceActivityDetector,
        ai_client: AvalAIClient,
        concierge: VoiceConcierge,
        backend: AgentBackend,
        pin_gate: PinGate | None = None,
        on_hangup: Callable[[], Awaitable[None]] | None = None,
        sample_rate: int = 16000,
    ) -> None:
        self._transport = transport
        self._vad = vad
        self._ai = ai_client
        self._concierge = concierge
        self._backend = backend
        self._pin_gate = pin_gate
        self._on_hangup = on_hangup
        self._sample_rate = sample_rate

    async def _speak(self, text: str, stop_event: asyncio.Event) -> None:
        cleaned = text.strip()
        if not cleaned or stop_event.is_set():
            return
        audio = await self._ai.synthesize_speech(cleaned)
        if stop_event.is_set():
            return
        await self._transport.play_audio(audio)
        if not stop_event.is_set():
            await self._transport.drain_input(0.15)
            self._vad.reset()

    async def _read_frame_poll(self, stop_event: asyncio.Event) -> bytes | None:
        if stop_event.is_set():
            return None
        try:
            return await asyncio.wait_for(
                self._transport.read_frame(_FRAME_BYTES),
                timeout=0.1,
            )
        except asyncio.TimeoutError:
            return b""

    async def _run_pin_gate(self, stop_event: asyncio.Event) -> bool:
        assert self._pin_gate is not None
        await self._speak(PIN_PROMPT_PHRASE, stop_event)

        dtmf_chunk = bytearray()
        last_dtmf: str | None = None

        while not stop_event.is_set() and not self._pin_gate.is_verified:
            if self._pin_gate.is_locked:
                await self._speak(PIN_LOCKED_PHRASE, stop_event)
                if self._on_hangup is not None:
                    await self._on_hangup()
                return False

            frame = await self._read_frame_poll(stop_event)
            if frame is None:
                return False
            if not frame:
                continue

            # 1) Check keypad DTMF over ~90ms windows with debounce
            dtmf_chunk.extend(frame)
            if len(dtmf_chunk) >= _FRAME_BYTES * 3:
                digit = detect_dtmf_digit(bytes(dtmf_chunk), self._sample_rate)
                dtmf_chunk.clear()
                if digit is None:
                    last_dtmf = None
                else:
                    # Keep DTMF tones out of VAD so keypad beeps never trigger failed spoken PIN checks
                    self._vad.reset()
                    if digit != last_dtmf:
                        last_dtmf = digit
                        outcome = self._pin_gate.feed_dtmf(digit)
                        if outcome == "verified":
                            return True
                        if outcome == "locked":
                            await self._speak(PIN_LOCKED_PHRASE, stop_event)
                            if self._on_hangup is not None:
                                await self._on_hangup()
                            return False
                        if outcome == "failed":
                            await self._speak(PIN_WRONG_PHRASE, stop_event)
                    continue

            if last_dtmf is not None:
                # Still inside a DTMF burst; do not feed to VAD
                continue

            # 2) Spoken PIN fallback via VAD -> STT
            utterance = self._vad.feed(frame)
            if utterance is not None:
                text = await self._ai.transcribe_wav(
                    pcm_to_wav(utterance, self._sample_rate), language="fa"
                )
                if not text.strip(_STRIP_CHARS):
                    continue
                if not extract_spoken_pin(text):
                    await self._speak(PIN_NO_DIGITS_PHRASE, stop_event)
                    continue
                if self._pin_gate.verify_spoken(text):
                    return True
                if self._pin_gate.is_locked:
                    await self._speak(PIN_LOCKED_PHRASE, stop_event)
                    if self._on_hangup is not None:
                        await self._on_hangup()
                    return False
                await self._speak(PIN_WRONG_PHRASE, stop_event)

        return self._pin_gate.is_verified

    async def _run_body(self, stop_event: asyncio.Event) -> None:
        if self._pin_gate is not None and not self._pin_gate.is_verified:
            unlocked = await self._run_pin_gate(stop_event)
            if not unlocked or stop_event.is_set():
                return

        await self._speak(GREETING_PHRASE, stop_event)

        while not stop_event.is_set():
            completed = self._backend.consume_completion()
            if completed is not None:
                summary = await self._concierge.announce_task_completion(completed)
                await self._speak(summary.spoken_text, stop_event)
                continue

            frame = await self._read_frame_poll(stop_event)
            if frame is None:
                break
            if not frame:
                continue

            utterance = self._vad.feed(frame)
            if utterance is None:
                continue

            wav_bytes = pcm_to_wav(utterance, self._sample_rate)
            text = await self._ai.transcribe_wav(wav_bytes, language="fa")
            if not text.strip(_STRIP_CHARS):
                continue

            logger.info("Caller said: %s", text)
            reply = await self._concierge.handle_user_utterance(text)
            await self._speak(reply.spoken_text, stop_event)

            if reply.should_hangup:
                if self._on_hangup is not None:
                    await self._on_hangup()
                break

    async def run(self, stop_event: asyncio.Event) -> None:
        await self._transport.start()
        body_task = asyncio.create_task(self._run_body(stop_event))
        stop_waiter = asyncio.create_task(stop_event.wait())
        try:
            done, _ = await asyncio.wait(
                {body_task, stop_waiter},
                return_when=asyncio.FIRST_COMPLETED,
            )
            if stop_waiter in done and not body_task.done():
                body_task.cancel()
            try:
                await body_task
            except asyncio.CancelledError:
                pass
        finally:
            if not stop_waiter.done():
                stop_waiter.cancel()
                try:
                    await stop_waiter
                except asyncio.CancelledError:
                    pass
            await self._transport.stop_playback()
            await self._backend.cancel()
            await self._transport.close()
