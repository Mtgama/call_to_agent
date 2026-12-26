import math
import struct

from phone_agent.security.dtmf import PinGate, detect_dtmf_digit, extract_spoken_pin
from phone_agent.security.phone_numbers import is_caller_allowed, normalize_phone_number

DTMF_FREQS = {
    "1": (697, 1209),
    "2": (697, 1336),
    "3": (697, 1477),
    "4": (770, 1209),
    "5": (770, 1336),
    "6": (770, 1477),
    "7": (852, 1209),
    "8": (852, 1336),
    "9": (852, 1477),
    "*": (941, 1209),
    "0": (941, 1336),
    "#": (941, 1477),
}


def synth_dtmf(digit: str, sample_rate: int = 16000, duration: float = 0.1) -> bytes:
    f1, f2 = DTMF_FREQS[digit]
    n = int(sample_rate * duration)
    samples = []
    for i in range(n):
        t = i / sample_rate
        val = int(12000 * (math.sin(2 * math.pi * f1 * t) + math.sin(2 * math.pi * f2 * t)) / 2)
        samples.append(val)
    return struct.pack(f"<{n}h", *samples)


def test_normalize_iranian_and_international_numbers() -> None:
    assert normalize_phone_number("+98 912-345-6789") == "989123456789"
    assert normalize_phone_number("00989123456789") == "989123456789"
    assert normalize_phone_number("09123456789") == "989123456789"
    assert normalize_phone_number("۰۹۱۲۳۴۵۶۷۸۹") == "989123456789"
    assert normalize_phone_number("٩٨٩١٢٣٤٥٦٧٨٩") == "989123456789"
    assert is_caller_allowed("09123456789", ["+989123456789"]) is True
    assert is_caller_allowed("09120000000", ["+989123456789"]) is False
    assert is_caller_allowed("09123456789", []) is False
    assert is_caller_allowed("", ["+989123456789"]) is False


def test_detect_dtmf_digit_on_synthesized_tones() -> None:
    assert detect_dtmf_digit(synth_dtmf("5", 16000, 0.1), 16000) == "5"
    assert detect_dtmf_digit(synth_dtmf("#", 16000, 0.1), 16000) == "#"
    assert detect_dtmf_digit(synth_dtmf("0", 16000, 0.1), 16000) == "0"
    assert detect_dtmf_digit(b"\x00\x00" * 1600, 16000) is None


def test_extract_spoken_pin_handles_persian_words_and_numerals() -> None:
    assert extract_spoken_pin("یک دو سه چهار") == "1234"
    assert extract_spoken_pin("۱۲ ۳۴") == "1234"
    assert extract_spoken_pin("رمز من صفر نه هشت هفت است") == "0987"


def test_extract_spoken_pin_handles_persian_punctuation_and_diacritics() -> None:
    assert extract_spoken_pin("یک، دو، سه، چهار") == "1234"
    assert extract_spoken_pin("یک، دو، سه، چهار؟") == "1234"
    assert extract_spoken_pin("نُه هشت هفت شش") == "9876"
    assert extract_spoken_pin("رمز من یک؛ دو؛ سه؛ چهار.") == "1234"


def test_pin_gate_accepts_persian_spoken_and_locks_after_three_failures() -> None:
    gate = PinGate("1234", max_attempts=3)
    assert gate.verify_spoken("۹۹۹۹") is False
    assert gate.attempts_remaining == 2
    assert gate.verify_spoken("یک دو سه چهار") is True
    assert gate.is_verified is True

    gate2 = PinGate("4321", max_attempts=3)
    for _ in range(3):
        assert gate2.verify_spoken("0000") is False
    assert gate2.is_locked is True
    assert gate2.attempts_remaining == 0


def test_pin_gate_dtmf_buffering_and_hash_submission() -> None:
    gate = PinGate("1234", max_attempts=3)
    assert gate.feed_dtmf("1") is None
    assert gate.feed_dtmf("2") is None
    assert gate.feed_dtmf("3") is None
    assert gate.feed_dtmf("4") == "verified"
    assert gate.is_verified is True

    gate2 = PinGate("1234", max_attempts=2)
    assert gate2.feed_dtmf("9") is None
    assert gate2.feed_dtmf("#") == "failed"
    assert gate2.feed_dtmf("8") is None
    assert gate2.feed_dtmf("#") == "locked"
    assert gate2.is_locked is True
