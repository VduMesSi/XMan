from __future__ import annotations

import ipaddress
import json
import os
import random
import sqlite3
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

FAMILIES = {"lax": 6, "jpn": 6, "fra": 6}
LEGACY_FAMILIES = {"ipv60": "lax", "ipv6": "jpn"}

def normalize_family(family: str) -> str:
    return LEGACY_FAMILIES.get(family, family)


def ip_weight(meta: dict[str, Any]) -> float:
    latency = float(meta.get("lat") or 100.0)
    ok, fail = int(meta.get("ok", 0)), int(meta.get("fail", 0))
    return ((ok + 1) / (ok + fail + 2)) / (latency + 30.0)


class PoolRepository:
    """Read legacy pool snapshots; store Xray feedback in a separate overlay.

    Legacy /data files are intentionally never written by this class.
    """

    def __init__(self, data_dir: Path | None = None, state_dir: Path | None = None):
        self.data_dir = Path(data_dir or os.getenv("LEGACY_DATA_DIR", "/data"))
        self.state_dir = Path(state_dir or os.getenv("XMAN_STATE_DIR", "/opt/xray-manager/data"))
        self.overlay_path = self.state_dir / "pool-feedback.json"
        self._lock = threading.RLock()
        self._overlay = self._load_overlay()

    def _load_overlay(self) -> dict[str, Any]:
        try:
            data = json.loads(self.overlay_path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                return {}
            for old, new in LEGACY_FAMILIES.items():
                legacy = data.pop(old, None)
                if not isinstance(legacy, dict):
                    continue
                canonical = data.get(new)
                if not isinstance(canonical, dict):
                    canonical = {}
                merged = dict(canonical)
                for ip, old_meta in legacy.items():
                    if ip not in canonical:
                        merged[ip] = old_meta
                        continue
                    new_meta = canonical[ip]
                    if isinstance(old_meta, dict) and isinstance(new_meta, dict):
                        combined = {**old_meta, **new_meta}
                        for counter in ("ok", "fail"):
                            combined[counter] = int(old_meta.get(counter, 0)) + int(new_meta.get(counter, 0))
                        combined["cool_until"] = max(
                            float(old_meta.get("cool_until", 0) or 0),
                            float(new_meta.get("cool_until", 0) or 0),
                        )
                        merged[ip] = combined
                data[new] = merged
            return data
        except FileNotFoundError:
            return {}
        except (OSError, json.JSONDecodeError):
            return {}

    def _save_overlay(self) -> None:
        self.state_dir.mkdir(parents=True, exist_ok=True)
        fd, name = tempfile.mkstemp(prefix="pool-feedback-", suffix=".tmp", dir=self.state_dir)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(self._overlay, stream, ensure_ascii=False, indent=2)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(name, self.overlay_path)
        finally:
            try:
                os.unlink(name)
            except FileNotFoundError:
                pass

    def _load_family(self, family: str) -> dict[str, Any]:
        family = normalize_family(family)
        if family not in FAMILIES:
            raise ValueError(f"unsupported pool family: {family}")
        path = self.data_dir / family / f"pool_state_{family}.json"
        if not path.is_file():
            old = {"lax": "ipv60", "jpn": "ipv6"}.get(family)
            if old:
                legacy = self.data_dir / old / f"pool_state_{old}.json"
                if legacy.is_file():
                    path = legacy
        try:
            state = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {"ips": {}, "burned": {}, "meta": {}}
        except json.JSONDecodeError as exc:
            raise ValueError(f"invalid pool state JSON: {path}") from exc
        required = ("ips", "burned", "meta")
        if (
            not isinstance(state, dict)
            or any(key not in state or not isinstance(state[key], dict) for key in required)
        ):
            raise ValueError(f"invalid pool state format: {path}; expected dict fields: {', '.join(required)}")
        return state

    def list_candidates(self, family: str, now: float | None = None) -> list[dict[str, Any]]:
        family = normalize_family(family)
        now = time.time() if now is None else now
        state = self._load_family(family)
        with self._lock:
            overlay = json.loads(json.dumps(self._overlay.get(family, {})))
        result = []
        for raw_ip, legacy_meta in state["ips"].items():
            try:
                addr = ipaddress.ip_address(raw_ip)
            except ValueError:
                continue
            if addr.version != FAMILIES[family] or not isinstance(legacy_meta, dict):
                continue
            if float(state["burned"].get(raw_ip, 0) or 0) > now:
                continue
            feedback = overlay.get(raw_ip, {})
            cool_until = max(float(legacy_meta.get("cool_until", 0) or 0),
                             float(feedback.get("cool_until", 0) or 0))
            if cool_until > now:
                continue
            meta = dict(legacy_meta)
            meta["ok"] = int(meta.get("ok", 0)) + int(feedback.get("ok", 0))
            meta["fail"] = int(meta.get("fail", 0)) + int(feedback.get("fail", 0))
            meta["lat"] = meta.get("lat", 100.0)
            result.append({
                "ip": str(addr),
                "family": family,
                "latency_ms": meta.get("lat"),
                "ok": meta["ok"],
                "fail": meta["fail"],
                "cool_until": cool_until,
                "weight": ip_weight(meta),
            })
        return sorted(result, key=lambda item: item["weight"], reverse=True)

    def mark_result(self, family: str, ip: str, success: bool) -> None:
        family = normalize_family(family)
        addr = ipaddress.ip_address(ip)
        if family not in FAMILIES or addr.version != FAMILIES[family]:
            raise ValueError("IP address family mismatch")
        with self._lock:
            family_data = self._overlay.setdefault(family, {})
            item = family_data.setdefault(str(addr), {"ok": 0, "fail": 0, "cool_until": 0})
            key = "ok" if success else "fail"
            item[key] = int(item.get(key, 0)) + 1
            if not success:
                item["cool_until"] = time.time() + random.uniform(6 * 3600, 24 * 3600)
            self._save_overlay()

    def counts(self) -> dict[str, dict[str, int]]:
        result = {}
        for family in FAMILIES:
            state = self._load_family(family)
            result[family] = {
                "total": len(state["ips"]),
                "burned": len(state["burned"]),
                "available": len(self.list_candidates(family)),
            }
        return result

    def permanent_counts(self) -> dict[str, dict[str, int | bool]]:
        """Read permanent-IP quality counts from the shared SQLite databases.

        The databases are owned by IP Pool Manager. Xray Manager opens them
        read-only and never creates, migrates, or modifies their schema.
        """
        result: dict[str, dict[str, int | bool]] = {}
        quality_dir = self.data_dir / "quality"
        for family in FAMILIES:
            path = quality_dir / f"{family}.sqlite3"
            if not path.is_file():
                old = {"lax": "ipv60", "jpn": "ipv6"}.get(family)
                if old:
                    legacy = quality_dir / f"{old}.sqlite3"
                    if legacy.is_file():
                        path = legacy
            counts = {"available": False, "total": 0, "active": 0, "historical": 0}
            if not path.is_file():
                result[family] = counts
                continue
            try:
                uri = path.resolve().as_uri() + "?mode=ro"
                with sqlite3.connect(uri, uri=True, timeout=2) as connection:
                    rows = connection.execute(
                        "SELECT status, COUNT(*) FROM permanent_ips GROUP BY status"
                    ).fetchall()
                counts["total"] = sum(int(row[1]) for row in rows)
                for status, amount in rows:
                    if status in ("active", "historical"):
                        counts[status] = int(amount)
                counts["available"] = True
            except (OSError, sqlite3.Error) as exc:
                # Keep the dashboard available if a quality DB is absent or
                # temporarily unavailable; do not report an invalid zero.
                import logging
                logging.getLogger("xray-manager").warning(
                    "Could not read permanent IP database %s: %s", path, exc
                )
            result[family] = counts
        return result

    def domain_fault_events(self, limit: int = 20) -> list[dict[str, Any]]:
        """Read IP Pool Manager domain incidents from its shared SQLite DB, read-only."""
        path = self.data_dir / "quality" / "domain_faults.sqlite3"
        if not path.is_file():
            return []
        try:
            uri = path.resolve().as_uri() + "?mode=ro"
            with sqlite3.connect(uri, uri=True, timeout=2) as connection:
                rows = connection.execute(
                    "SELECT family,host,event,category,message,timestamp "
                    "FROM domain_events ORDER BY id DESC LIMIT ?",
                    (max(1, min(int(limit), 100)),),
                ).fetchall()
            output = []
            for family, host, event, category, message, timestamp in rows:
                labels = {
                    "dns_config": "DNS/域名配置故障",
                    "tls_sni": "TLS/SNI 故障",
                    "http_host": "HTTP Host/状态码故障",
                    "test_domain_unavailable": "测试域名不可用",
                    "ipv6_connect": "IPv6 TCP 连接故障",
                    "multi_domain_https_failed": "三个测试域名均失败（待二次验证）",
                }
                label = "故障恢复" if event == "recovered" else labels.get(category, "扫描故障")
                detail = f"{label}: {host} ({family})"
                if message:
                    detail += f" — {message}"
                output.append({
                    "timestamp": timestamp,
                    "level": "INFO" if event == "recovered" else "WARNING",
                    "source": "ip-pool-manager",
                    "message": detail,
                })
            return output
        except (OSError, sqlite3.Error) as exc:
            import logging
            logging.getLogger("xray-manager").warning(
                "Could not read IP Pool domain fault history %s: %s", path, exc
            )
            return []
