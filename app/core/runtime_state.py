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
            if not isinstance(data, dict):
                return {}
            family = data.get("active_family")
            data["active_family"] = {"ipv60": "lax", "ipv6": "jpn"}.get(family, family)
            selections = data.get("pool_selections", {})
            if not isinstance(selections, dict):
                selections = {}
            data["pool_selections"] = {
                "cf": selections.get("cf") if selections.get("cf") in ("lax", "fra") else "lax",
                "g": selections.get("g") if selections.get("g") in ("jpn", "fra") else "jpn",
            }
            return data
        except (OSError, json.JSONDecodeError):
            return {}

    def get(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._data)

    def get_selected_config(self) -> str | None:
        with self._lock:
            value = self._data.get("selected_config")
            return value if isinstance(value, str) and value else None

    def get_pool_selections(self) -> dict[str, str]:
        with self._lock:
            selections = self._data.get("pool_selections", {})
            if not isinstance(selections, dict):
                selections = {}
            return {
                "cf": selections.get("cf") if selections.get("cf") in ("lax", "fra") else "lax",
                "g": selections.get("g") if selections.get("g") in ("jpn", "fra") else "jpn",
            }

    def set_pool_selection(self, group: str, family: str) -> None:
        allowed = {"cf": ("lax", "fra"), "g": ("jpn", "fra")}
        if group not in allowed or family not in allowed[group]:
            raise ValueError(f"pool {family!r} is not valid for config group {group!r}")
        with self._lock:
            selections = self._data.setdefault("pool_selections", {"cf": "lax", "g": "jpn"})
            if not isinstance(selections, dict):
                selections = {"cf": "lax", "g": "jpn"}
                self._data["pool_selections"] = selections
            selections[group] = family
            self._save()

    def get_domain_states(self, config_key: str) -> dict[str, str]:
        with self._lock:
            all_states = self._data.get("domain_states", {})
            states = all_states.get(config_key, {}) if isinstance(all_states, dict) else {}
            return {str(key): str(value) for key, value in states.items()
                    if isinstance(key, str) and isinstance(value, str)} if isinstance(states, dict) else {}

    def set_active(self, family: str, ip: str, config_path: str, config_key: str,
                   domain: str | None = None,
                   domain_states: dict[str, str] | None = None,
                   node_ips: dict[str, str] | None = None) -> None:
        if not isinstance(config_key, str) or not config_key:
            raise ValueError("config_key must be a non-empty string")
        family = {"ipv60": "lax", "ipv6": "jpn"}.get(family, family)
        if family not in ("lax", "jpn", "fra"):
            raise ValueError("family must be lax, jpn, or fra")
        with self._lock:
            previous_domain = self._data.get("active_domain")
            previous_config = self._data.get("config_key")
            previous_ip = self._data.get("active_ip")
            previous_family = self._data.get("active_family")
            now = time.time()
            if previous_ip != ip or previous_family != family or previous_config != config_key:
                self._data["ip_updated_at"] = now
            elif not self._data.get("ip_updated_at"):
                self._data["ip_updated_at"] = self._data.get("updated_at", now)
            normalized_nodes = ({str(tag): str(node_ip) for tag, node_ip in node_ips.items()
                                 if str(tag) and str(node_ip)} if isinstance(node_ips, dict) else {"primary": ip})
            previous_nodes = self._data.get("node_ips", {})
            previous_node_times = self._data.get("node_ip_updated_at", {})
            if not isinstance(previous_nodes, dict):
                previous_nodes = {}
            if not isinstance(previous_node_times, dict):
                previous_node_times = {}
            node_times = {tag: (previous_node_times.get(tag, now)
                                if previous_nodes.get(tag) == node_ip and previous_config == config_key
                                else now)
                          for tag, node_ip in normalized_nodes.items()}
            self._data["node_ips"] = normalized_nodes
            self._data["node_ip_updated_at"] = node_times
            if domain is None:
                self._data.pop("active_domain", None)
                self._data.pop("domain_updated_at", None)
            else:
                self._data["active_domain"] = domain
                if previous_domain != domain or previous_config != config_key:
                    self._data["domain_updated_at"] = time.time()
            if domain_states is not None:
                all_states = self._data.setdefault("domain_states", {})
                if not isinstance(all_states, dict):
                    all_states = {}
                    self._data["domain_states"] = all_states
                all_states[config_key] = {str(key): str(value) for key, value in domain_states.items()}
                self._data["active_domains"] = dict(all_states[config_key])
            self._data.update({
                "active_family": family, "active_ip": ip,
                "config_path": config_path, "config_key": config_key,
                "selected_config": config_key, "updated_at": now,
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
