from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


class FaultHistory(logging.Handler):
    """Persist a bounded, credential-redacted history of manager warnings/errors."""

    def __init__(self, path: Path | None = None, limit: int = 20):
        super().__init__(level=logging.WARNING)
        self.path = Path(path or os.getenv("XMAN_STATE_DIR", "/opt/xray-manager/data")) / "faults.json"
        self.limit = limit
        self._lock = threading.RLock()
        self._items = self._load()

    def _load(self) -> list[dict[str, Any]]:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(data, list):
                return [item for item in data if isinstance(item, dict)][-self.limit:]
        except (OSError, json.JSONDecodeError):
            pass
        return []

    @staticmethod
    def _safe_message(message: str) -> str:
        message = re.sub(r"(?i)(authorization\s*[:=]\s*bearer\s+)\S+", r"\1[REDACTED]", message)
        message = re.sub(r"(?i)((?:password|passwd|token|secret)\s*[:=]\s*)[^\s,;]+", r"\1[REDACTED]", message)
        for key, value in os.environ.items():
            if any(marker in key.upper() for marker in ("TOKEN", "PASSWORD", "SECRET")) and value and len(value) >= 6:
                message = message.replace(value, "[REDACTED]")
        return message[:1000]

    def emit(self, record: logging.LogRecord) -> None:
        try:
            item = {
                "timestamp": datetime.fromtimestamp(record.created, timezone.utc).isoformat(timespec="seconds"),
                "level": record.levelname,
                "source": record.name,
                "message": self._safe_message(self.format(record)),
            }
            with self._lock:
                self._items.append(item)
                self._items = self._items[-self.limit:]
                self.path.parent.mkdir(parents=True, exist_ok=True)
                temporary = self.path.with_suffix(".tmp")
                temporary.write_text(json.dumps(self._items, ensure_ascii=False, indent=2), encoding="utf-8")
                os.replace(temporary, self.path)
        except Exception:
            # Fault recording must never disrupt the manager's normal logging.
            self.handleError(record)

    def list_recent(self) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(item) for item in reversed(self._items)]
