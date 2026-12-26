from __future__ import annotations

from collections.abc import Sequence

_DIGIT_TRANSLATION = str.maketrans(
    "۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩",
    "01234567890123456789",
)


def normalize_phone_number(raw: str) -> str:
    """Normalize Iranian and international phone numbers to canonical digits."""
    if not raw:
        return ""
    translated = raw.translate(_DIGIT_TRANSLATION)
    digits = "".join(ch for ch in translated if ch.isdigit())
    if not digits:
        return ""
    if digits.startswith("00"):
        digits = digits[2:]
    if len(digits) == 11 and digits.startswith("09"):
        digits = "98" + digits[1:]
    return digits


def is_caller_allowed(caller: str, allowed: Sequence[str]) -> bool:
    """Fail-closed whitelist check for normalized caller IDs."""
    normalized_caller = normalize_phone_number(caller)
    if not normalized_caller or not allowed:
        return False
    allowed_set = {
        norm for item in allowed if (norm := normalize_phone_number(item))
    }
    return normalized_caller in allowed_set
