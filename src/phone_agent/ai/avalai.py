from __future__ import annotations

import asyncio
from collections.abc import Sequence
from typing import Any

from openai import AsyncOpenAI

from phone_agent.config import Settings


class AvalAIClient:
    """Async OpenAI-compatible client targeting AvalAI for STT, TTS, and Concierge chat."""

    def __init__(self, settings: Settings, client: AsyncOpenAI | None = None) -> None:
        self._settings = settings
        self._client = client or AsyncOpenAI(
            api_key=settings.aval_ai_api_key,
            base_url=settings.base_url,
            timeout=30.0,
        )
        self._tts_cache: dict[tuple[str, str, str], bytes] = {}

    async def prewarm_phrases(self, phrases: Sequence[str]) -> None:
        unique = [p.strip() for p in dict.fromkeys(phrases) if p.strip()]
        if not unique:
            return
        await asyncio.gather(
            *(self.synthesize_speech(p) for p in unique),
            return_exceptions=True,
        )

    async def transcribe_wav(self, wav_bytes: bytes, language: str = "fa") -> str:
        resp = await self._client.audio.transcriptions.create(
            model=self._settings.stt_model,
            file=("audio.wav", wav_bytes, "audio/wav"),
            language=language,
        )
        text = getattr(resp, "text", None)
        if text is None and isinstance(resp, str):
            text = resp
        return (text or "").strip()

    async def synthesize_speech(self, text: str) -> bytes:
        cleaned = text.strip()
        voice_str = self._settings.tts_voice or "alloy"
        cache_key = (self._settings.tts_model, voice_str, cleaned)
        cached = self._tts_cache.get(cache_key)
        if cached is not None:
            return cached

        voice: Any = voice_str
        try:
            resp = await self._client.audio.speech.create(
                model=self._settings.tts_model,
                voice=voice,
                input=cleaned,
                response_format="mp3",
            )
            audio = await resp.aread()
        except Exception:
            if "gemini" in self._settings.tts_model.lower():
                resp = await self._client.audio.speech.create(
                    model=self._settings.tts_model,
                    voice={"name": voice_str, "languageCode": "fa-IR"},  # type: ignore[arg-type]
                    input=cleaned,
                    response_format="mp3",
                )
                audio = await resp.aread()
            else:
                raise

        if audio and len(self._tts_cache) < 64:
            self._tts_cache[cache_key] = audio
        return audio

    async def chat(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
    ) -> Any:
        kwargs: dict[str, Any] = {
            "model": self._settings.concierge_model,
            "messages": messages,
            "temperature": 0.3,
        }
        if tools:
            kwargs["tools"] = tools
            kwargs["tool_choice"] = "auto"
        resp = await self._client.chat.completions.create(**kwargs)
        return resp.choices[0].message
