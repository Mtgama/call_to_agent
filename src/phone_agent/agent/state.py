from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path


class ConversationStateStore:
    """Atomic JSON persistence for the last phone conversation ID."""

    def __init__(self, path: Path) -> None:
        self._path = path

    @property
    def path(self) -> Path:
        return self._path

    def load_last_conversation_id(self) -> str | None:
        if not self._path.exists():
            return None
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        conv_id = data.get("last_conversation_id")
        if isinstance(conv_id, str) and conv_id.strip():
            return conv_id.strip()
        return None

    def save_last_conversation_id(self, conversation_id: str) -> None:
        cleaned = conversation_id.strip()
        if not cleaned:
            return
        self._path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps({"last_conversation_id": cleaned}, ensure_ascii=False, indent=2)
        fd, tmp_name = tempfile.mkstemp(dir=self._path.parent, prefix=".state-", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(payload)
            os.replace(tmp_name, self._path)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise
