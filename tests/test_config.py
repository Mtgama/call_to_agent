from pathlib import Path
import pytest

from phone_agent.config import Settings, load_settings


def test_load_settings_reads_env_and_defaults(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for key in (
        "BASE_URL",
        "AVAL_AI_API_KEY",
        "ALLOWED_CALLERS",
        "CALL_PIN",
        "STT_MODEL",
        "TTS_MODEL",
        "CONCIERGE_MODEL",
        "AGY_MODE",
    ):
        monkeypatch.delenv(key, raising=False)

    env_file = tmp_path / ".env"
    env_file.write_text(
        "BASE_URL=https://api.avalai.ir/v1\n"
        "AVAL_AI_API_KEY=sk-test\n"
        "ALLOWED_CALLERS=+989121234567, 09351112233\n"
        "CALL_PIN=1234\n",
        encoding="utf-8",
    )
    s = load_settings(env_file)
    assert isinstance(s, Settings)
    assert s.base_url == "https://api.avalai.ir/v1"
    assert s.aval_ai_api_key == "sk-test"
    assert s.allowed_callers == ("+989121234567", "09351112233")
    assert s.call_pin == "1234"
    assert s.stt_model == "groq.whisper-large-v3-turbo"
    assert s.tts_model == "eleven_v4_turbo"
    assert s.tts_voice == "EXAVITQu4vr4xnSDxMaL"
    assert s.concierge_model == "gpt-4.1-mini"
    assert s.agy_mode == "auto"
    assert s.agy_model == "Gemini Hydrogen (Low)"
    assert s.agy_dangerously_skip_permissions is True


def test_validate_for_phone_mode_rejects_empty_allowed_callers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for key in ("BASE_URL", "AVAL_AI_API_KEY", "ALLOWED_CALLERS"):
        monkeypatch.delenv(key, raising=False)

    env_file = tmp_path / ".env"
    env_file.write_text(
        "BASE_URL=https://api.avalai.ir/v1\n"
        "AVAL_AI_API_KEY=sk-test\n",
        encoding="utf-8",
    )
    s = load_settings(env_file)
    with pytest.raises(ValueError, match="ALLOWED_CALLERS"):
        s.validate_for_phone_mode()


def test_validate_for_phone_mode_rejects_missing_api_credentials(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for key in ("BASE_URL", "AVAL_AI_API_KEY", "ALLOWED_CALLERS"):
        monkeypatch.delenv(key, raising=False)

    env_file = tmp_path / ".env"
    env_file.write_text("ALLOWED_CALLERS=+989121234567\n", encoding="utf-8")
    with pytest.raises(ValueError, match="BASE_URL"):
        load_settings(env_file).validate_for_phone_mode()

    env_file.write_text(
        "BASE_URL=https://api.avalai.ir/v1\nALLOWED_CALLERS=+989121234567\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="AVAL_AI_API_KEY"):
        load_settings(env_file).validate_for_phone_mode()


def test_validate_for_phone_mode_rejects_non_digit_pin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for key in ("BASE_URL", "AVAL_AI_API_KEY", "ALLOWED_CALLERS", "CALL_PIN"):
        monkeypatch.delenv(key, raising=False)

    env_file = tmp_path / ".env"
    env_file.write_text(
        "BASE_URL=https://api.avalai.ir/v1\n"
        "AVAL_AI_API_KEY=sk-test\n"
        "ALLOWED_CALLERS=+989120000001\n"
        "CALL_PIN=abcd\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="CALL_PIN"):
        load_settings(env_file).validate_for_phone_mode()
