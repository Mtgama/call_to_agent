from __future__ import annotations

import os
import sys
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import dotenv_values

_DIGIT_TRANSLATION = str.maketrans(
    "۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩",
    "01234567890123456789",
)


def _parse_bool(value: str | None, default: bool = False) -> bool:
    if value is None or not value.strip():
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _parse_csv(value: str | None) -> tuple[str, ...]:
    if not value:
        return ()
    return tuple(item.strip() for item in value.split(",") if item.strip())


def _default_state_file() -> Path:
    if sys.platform == "win32":
        local_app_data = os.environ.get("LOCALAPPDATA")
        base = Path(local_app_data) if local_app_data else Path.home() / "AppData" / "Local"
        return base / "phone_agent" / "state.json"
    return Path.home() / ".local" / "state" / "phone_agent" / "state.json"


@dataclass(frozen=True)
class Settings:
    base_url: str
    aval_ai_api_key: str
    allowed_callers: tuple[str, ...] = ()
    default_call_number: str = ""
    call_pin: str = ""
    phone_bt_mac: str = ""
    adb_serial: str = ""
    audio_backend: str = "auto"
    audio_input_device: str = ""
    audio_output_device: str = ""
    allow_system_commands: bool = True
    stt_model: str = "groq.whisper-large-v3-turbo"
    tts_model: str = "eleven_v4_turbo"
    tts_voice: str = "EXAVITQu4vr4xnSDxMaL"
    concierge_model: str = "gpt-4.1-mini"
    agy_workspace: Path = Path(".")
    agy_mode: str = "auto"
    agy_model: str = "Gemini Hydrogen (Low)"
    agy_dangerously_skip_permissions: bool = True
    agy_http_proxy: str = ""
    agy_https_proxy: str = ""
    agy_all_proxy: str = ""
    state_file: Path = field(default_factory=_default_state_file)

    @property
    def sms_allowed_numbers(self) -> tuple[str, ...]:
        items: list[str] = list(self.allowed_callers)
        if self.default_call_number and self.default_call_number not in items:
            items.append(self.default_call_number)
        return tuple(items)

    def validate_for_phone_mode(self) -> None:
        self.validate_api_credentials()
        if not self.allowed_callers:
            raise ValueError(
                "ALLOWED_CALLERS must contain at least one authorized phone number before running phone mode"
            )
        if self.call_pin:
            normalized_pin = self.call_pin.translate(_DIGIT_TRANSLATION).strip()
            if not normalized_pin.isdigit():
                raise ValueError("CALL_PIN must contain digits only (e.g. 1234)")
        if not self.agy_workspace.is_dir():
            raise ValueError(f"AGY_WORKSPACE does not exist or is not a directory: {self.agy_workspace}")

    def validate_api_credentials(self) -> None:
        if not self.base_url.strip():
            raise ValueError("BASE_URL must be configured in .env")
        if not self.aval_ai_api_key.strip():
            raise ValueError("AVAL_AI_API_KEY must be configured in .env")


def load_settings(env_path: Path | None = None) -> Settings:
    target = env_path if env_path is not None else Path(".env")
    file_values: dict[str, str] = {}
    if target.exists():
        raw = dotenv_values(target)
        file_values = {k: v for k, v in raw.items() if v is not None}

    def get(key: str, default: str = "") -> str:
        env_val = os.environ.get(key)
        if env_val is not None and env_val.strip() != "":
            return env_val.strip()
        file_val = file_values.get(key)
        if file_val is not None and file_val.strip() != "":
            return file_val.strip()
        return default

    workspace_raw = get("AGY_WORKSPACE", ".")
    state_raw = get("STATE_FILE", "")
    state_file = Path(state_raw).expanduser() if state_raw else _default_state_file()

    return Settings(
        base_url=get("BASE_URL", "").rstrip("/"),
        aval_ai_api_key=get("AVAL_AI_API_KEY", ""),
        allowed_callers=_parse_csv(get("ALLOWED_CALLERS", "")),
        default_call_number=get("DEFAULT_CALL_NUMBER", ""),
        call_pin=get("CALL_PIN", ""),
        phone_bt_mac=get("PHONE_BT_MAC", ""),
        adb_serial=get("ADB_SERIAL", ""),
        audio_backend=get("AUDIO_BACKEND", "auto").lower(),
        audio_input_device=get("AUDIO_INPUT_DEVICE", ""),
        audio_output_device=get("AUDIO_OUTPUT_DEVICE", ""),
        allow_system_commands=_parse_bool(get("ALLOW_SYSTEM_COMMANDS", "true"), default=True),
        stt_model=get("STT_MODEL", "groq.whisper-large-v3-turbo"),
        tts_model=get("TTS_MODEL", "eleven_v4_turbo"),
        tts_voice=get("TTS_VOICE", "EXAVITQu4vr4xnSDxMaL"),
        concierge_model=get("CONCIERGE_MODEL", "gpt-4.1-mini"),
        agy_workspace=Path(workspace_raw).expanduser().resolve(),
        agy_mode=get("AGY_MODE", "auto"),
        agy_model=get("AGY_MODEL", "Gemini Hydrogen (Low)"),
        agy_dangerously_skip_permissions=_parse_bool(
            get("AGY_DANGEROUSLY_SKIP_PERMISSIONS", "true"), default=True
        ),
        agy_http_proxy=get("AGY_HTTP_PROXY", ""),
        agy_https_proxy=get("AGY_HTTPS_PROXY", ""),
        agy_all_proxy=get("AGY_ALL_PROXY", ""),
        state_file=state_file,
    )
