from __future__ import annotations

import array
import io
import math
import wave
from collections import deque


def pcm_to_wav(pcm_s16le: bytes, sample_rate: int = 16000) -> bytes:
    """Wrap raw mono 16-bit signed little-endian PCM bytes in a WAV container."""
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm_s16le)
    return buf.getvalue()


def _frame_rms(frame_pcm: bytes) -> float:
    usable = len(frame_pcm) - (len(frame_pcm) % 2)
    if usable == 0:
        return 0.0
    samples = array.array("h")
    samples.frombytes(frame_pcm[:usable])
    if not samples:
        return 0.0
    mean_sq = sum(s * s for s in samples) / len(samples)
    return math.sqrt(mean_sq)


class VoiceActivityDetector:
    """Energy-based streaming VAD with pre-buffer, silence flush, and max duration cap."""

    def __init__(
        self,
        sample_rate: int = 16000,
        frame_ms: int = 30,
        silence_ms: int = 550,
        max_utterance_ms: int = 25000,
        pre_buffer_ms: int = 240,
        energy_threshold: float = 450.0,
    ) -> None:
        self._sample_rate = sample_rate
        self._frame_ms = max(10, frame_ms)
        self._silence_frames_needed = max(1, silence_ms // self._frame_ms)
        self._max_frames = max(1, max_utterance_ms // self._frame_ms)
        self._pre_buffer_len = max(1, pre_buffer_ms // self._frame_ms)
        self._threshold = energy_threshold

        self._pre_buffer: deque[bytes] = deque(maxlen=self._pre_buffer_len)
        self._active_frames: list[bytes] = []
        self._in_speech = False
        self._silence_count = 0

    def reset(self) -> None:
        self._pre_buffer.clear()
        self._active_frames.clear()
        self._in_speech = False
        self._silence_count = 0

    def feed(self, frame_pcm: bytes) -> bytes | None:
        if not frame_pcm:
            return None
        is_speech = _frame_rms(frame_pcm) >= self._threshold

        if not self._in_speech:
            if is_speech:
                self._in_speech = True
                self._silence_count = 0
                self._active_frames = list(self._pre_buffer)
                self._pre_buffer.clear()
                self._active_frames.append(frame_pcm)
                if len(self._active_frames) >= self._max_frames:
                    return self._flush()
            else:
                self._pre_buffer.append(frame_pcm)
            return None

        self._active_frames.append(frame_pcm)
        if is_speech:
            self._silence_count = 0
        else:
            self._silence_count += 1

        if (
            self._silence_count >= self._silence_frames_needed
            or len(self._active_frames) >= self._max_frames
        ):
            return self._flush()
        return None

    def _flush(self) -> bytes:
        data = b"".join(self._active_frames)
        self.reset()
        return data
