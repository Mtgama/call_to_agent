from __future__ import annotations

import array
import math
import re
from typing import Literal

_ROW_FREQS = (697, 770, 852, 941)
_COL_FREQS = (1209, 1336, 1477, 1633)
_DTMF_GRID = (
    ("1", "2", "3", "A"),
    ("4", "5", "6", "B"),
    ("7", "8", "9", "C"),
    ("*", "0", "#", "D"),
)

_DIGIT_TRANSLATION = str.maketrans(
    "۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩",
    "01234567890123456789",
)

_PERSIAN_WORD_TO_DIGIT = {
    "صفر": "0",
    "یک": "1",
    "يک": "1",
    "دو": "2",
    "سه": "3",
    "چهار": "4",
    "پنج": "5",
    "شش": "6",
    "شیش": "6",
    "هفت": "7",
    "هشت": "8",
    "نه": "9",
    "zero": "0",
    "one": "1",
    "two": "2",
    "three": "3",
    "four": "4",
    "five": "5",
    "six": "6",
    "seven": "7",
    "eight": "8",
    "nine": "9",
}


def _goertzel_power(samples: array.array, freq: float, sample_rate: int) -> float:
    n = len(samples)
    if n == 0:
        return 0.0
    omega = 2.0 * math.pi * freq / sample_rate
    coeff = 2.0 * math.cos(omega)
    s_prev = 0.0
    s_prev2 = 0.0
    for x in samples:
        s = x + coeff * s_prev - s_prev2
        s_prev2 = s_prev
        s_prev = s
    power = s_prev2 * s_prev2 + s_prev * s_prev - coeff * s_prev * s_prev2
    return max(0.0, power) / (n * n)


def detect_dtmf_digit(pcm_s16le: bytes, sample_rate: int = 16000) -> str | None:
    """Detect a single DTMF digit in a mono 16-bit signed little-endian PCM chunk."""
    usable_len = len(pcm_s16le) - (len(pcm_s16le) % 2)
    if usable_len < 320:
        return None
    samples = array.array("h")
    samples.frombytes(pcm_s16le[:usable_len])
    if len(samples) == 0:
        return None

    total_energy = sum(s * s for s in samples) / len(samples)
    if total_energy < 50_000.0:
        return None

    row_powers = [_goertzel_power(samples, f, sample_rate) for f in _ROW_FREQS]
    col_powers = [_goertzel_power(samples, f, sample_rate) for f in _COL_FREQS]

    best_row_idx = max(range(len(_ROW_FREQS)), key=lambda i: row_powers[i])
    best_col_idx = max(range(len(_COL_FREQS)), key=lambda i: col_powers[i])
    best_row = row_powers[best_row_idx]
    best_col = col_powers[best_col_idx]

    other_rows = max(p for i, p in enumerate(row_powers) if i != best_row_idx)
    other_cols = max(p for i, p in enumerate(col_powers) if i != best_col_idx)

    # Require both row and column tones to dominate other DTMF bins and explain enough signal energy.
    if best_row <= 0 or best_col <= 0:
        return None
    if best_row < other_rows * 4.0 or best_col < other_cols * 4.0:
        return None
    if (best_row + best_col) < total_energy * 0.15:
        return None
    twist = max(best_row, best_col) / min(best_row, best_col)
    if twist > 8.0:
        return None

    return _DTMF_GRID[best_row_idx][best_col_idx]


_DIACRITICS_RE = re.compile(r"[\u064b-\u065f\u0670\u0640]")
_TOKEN_RE = re.compile(r"[0-9]+|[\u0621-\u064a\u067e\u0686\u0698\u06a9\u06af\u06cc\u0649\u06a4a-z]+")


def extract_spoken_pin(text: str) -> str:
    """Extract ASCII PIN digits from Persian/Arabic numerals or spoken Persian/English words."""
    if not text:
        return ""
    cleaned = _DIACRITICS_RE.sub("", text.translate(_DIGIT_TRANSLATION).lower())
    tokens = _TOKEN_RE.findall(cleaned)
    out: list[str] = []
    for tok in tokens:
        if tok.isdigit():
            out.append(tok)
        elif tok in _PERSIAN_WORD_TO_DIGIT:
            out.append(_PERSIAN_WORD_TO_DIGIT[tok])
    return "".join(out)


class PinGate:
    """Verifies a numeric PIN via DTMF keypad or spoken digits with lockout."""

    def __init__(self, expected_pin: str, max_attempts: int = 3) -> None:
        self._expected = expected_pin.translate(_DIGIT_TRANSLATION).strip()
        self._max_attempts = max(1, max_attempts)
        self._failed_attempts = 0
        self._buffer = ""
        self._verified = self._expected == ""

    @property
    def is_verified(self) -> bool:
        return self._verified

    @property
    def is_locked(self) -> bool:
        return not self._verified and self._failed_attempts >= self._max_attempts

    @property
    def attempts_remaining(self) -> int:
        if self._verified:
            return self._max_attempts - self._failed_attempts
        return max(0, self._max_attempts - self._failed_attempts)

    def _evaluate(self, candidate: str) -> Literal["verified", "failed", "locked"]:
        if self._verified:
            return "verified"
        if self.is_locked:
            return "locked"
        if candidate == self._expected:
            self._verified = True
            return "verified"
        self._failed_attempts += 1
        if self._failed_attempts >= self._max_attempts:
            return "locked"
        return "failed"

    def feed_dtmf(self, digit: str) -> Literal["verified", "failed", "locked"] | None:
        if self._verified:
            return "verified"
        if self.is_locked:
            return "locked"
        if digit == "*":
            self._buffer = ""
            return None
        if digit == "#":
            candidate = self._buffer
            self._buffer = ""
            return self._evaluate(candidate)
        if digit.isdigit():
            self._buffer += digit
            if len(self._buffer) >= len(self._expected):
                candidate = self._buffer
                self._buffer = ""
                return self._evaluate(candidate)
        return None

    def verify_spoken(self, text: str) -> bool:
        if self._verified:
            return True
        if self.is_locked:
            return False
        candidate = extract_spoken_pin(text)
        return self._evaluate(candidate) == "verified"
