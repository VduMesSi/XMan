from __future__ import annotations

import json
import os
import tempfile
import threading
import time
from pathlib import Path
from typing import Any


class RuntimeState:
    def __init__(self, path: Path | None = None):
        self.path = Path(path or os.getenv("XMAN_STATE_DIR", "/opt/xray-manager/data")) / "runtime.json"
        self._lock = threading.RLock()
        self._data = self._load()

    def _load(self) -> dict[str, Any]:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, json.JSONDecodeError):
            return {}

    def get(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._data)

    VALID_CONFIGS = frozenset({"cf1", "cf2", "g1", "g2"})

    def get_selected_config(self) -> str | None:
        with self._lock:
            value = self._data.get("selected_config")
            # Invalid/stale persisted values must never reach CONFIG_OPTIONS[key].
            return value if isinstance(value, str) and value in self.VALID_CONFIGS else None

    def set_selected_config(self, config_key: str) -> None:
        if config_key not in self.VALID_CONFIGS:
            raise ValueError("config must be one of cf1, cf2, g1, g2")
        with self._lock:
            self._data["selected_config"] = config_key
            self._data["updated_at"] = time.time()
            self._data["revision"] = int(self._data.get("revision", 0)) + 1
            self._save()

    def set_active(self, family: str, ip: str, config_path: str, config_key: str) -> None:
        if config_key not in self.VALID_CONFIGS:
            raise ValueError("config must be one of cf1, cf2, g1, g2")
        if family not in ("ipv60", "ipv6"):
            raise ValueError("family must be ipv60 or ipv6")
        with self._lock:
            self._data.update({
                "active_family": family, "active_ip": ip,
                "config_path": config_path, "config_key": config_key,
                "selected_config": config_key, "updated_at": time.time(),
                "revision": int(self._data.get("revision", 0)) + 1,
            })
            self._save()

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, name = tempfile.mkstemp(prefix="runtime-", suffix=".tmp", dir=self.path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(self._data, stream, ensure_ascii=False, indent=2)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(name, self.path)
        finally:
            try:
                os.unlink(name)
            except FileNotFoundError:
                pass
