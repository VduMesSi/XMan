from __future__ import annotations

import asyncio
import json
import logging
import math
import random
import os
import re
import secrets
import socket
import threading
import time
from datetime import datetime, time as datetime_time, timedelta, timezone
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import yaml
from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.responses import FileResponse

from .core.pool import PoolRepository
from .core.fault_history import FaultHistory
from .core.runtime_state import RuntimeState
from .core.selector import choose_distinct_ips, choose_ip
from .proxy.config_builder import build_runtime_config, build_probe_config, proxy_outbounds
from .services.xray_process import FullActivationError, LocalProxyError, ProbeVerificationError, ProxyVerificationError, XrayProcess
from .services.geo_manager import GeoManager

logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"))
fault_history = FaultHistory()
logging.getLogger().addHandler(fault_history)
log = logging.getLogger("xray-manager")
ROTATION_TIMEZONE = timezone(timedelta(hours=8), "Asia/Taipei")

def discover_config_files(config_dir: Path) -> dict[str, tuple[str, Path]]:
    """Discover config_<name>.json files; cf* uses lax and g* uses jpn."""
    discovered: dict[str, tuple[str, Path]] = {}
    if not config_dir.is_dir():
        log.warning("Config directory does not exist: %s", config_dir)
        return discovered
    for path in sorted(config_dir.iterdir(), key=lambda item: item.name.lower()):
        match = re.fullmatch(r"config_(.+)\.json", path.name, flags=re.IGNORECASE)
        if not match or not path.is_file():
            continue
        key = match.group(1).strip().lower()
        if not re.fullmatch(r"(?:cf|g)[a-z0-9_-]*[a-z0-9]|(?:cf|g)", key):
            log.warning("Ignoring config with invalid name: %s", path.name)
            continue
        if key.startswith("cf"):
            family = "lax"
        elif key.startswith("g"):
            family = "jpn"
        else:
            log.warning("Ignoring config %s: name must start with cf or g to identify its IP pool", path.name)
            continue
        if key in discovered:
            log.warning("Ignoring duplicate config name (case-insensitive): %s", path.name)
            continue
        discovered[key] = (family, path)
    return discovered


class Manager:
    def __init__(self) -> None:
        self.settings = self._load_settings()
        self._settings_file_signature = self._current_settings_signature()
        self.pools = PoolRepository()
        self.state = RuntimeState()
        credentials = self.settings.get("credentials", {})
        self.xray = XrayProcess(
            verify_user=os.getenv("XMAN_HTTP_USER") or str(credentials.get("http_user", "")),
            verify_password=os.getenv("XMAN_HTTP_PASSWORD") or str(credentials.get("http_password", "")),
        )
        self.geo = GeoManager()
        config_dir = Path(os.getenv("XMAN_CONFIG_DIR", "/opt/xray-manager/config"))
        self.config_dir = config_dir
        self.configs = discover_config_files(config_dir)
        log.info("Discovered %d Xray config(s): %s", len(self.configs), ", ".join(self.configs) or "(none)")
        self._rotation_lock = threading.RLock()
        self.health_fail = 0

    @staticmethod
    def rotation_window_open(now: datetime | None = None) -> bool:
        """Automatic IP/domain rotations are allowed from 08:15 through 23:59 Taipei time."""
        current = now or datetime.now(ROTATION_TIMEZONE)
        if current.tzinfo is None:
            current = current.replace(tzinfo=ROTATION_TIMEZONE)
        local_time = current.astimezone(ROTATION_TIMEZONE).time().replace(tzinfo=None)
        return local_time >= datetime_time(8, 15)

    @staticmethod
    def seconds_until_rotation_window(now: datetime | None = None) -> float:
        """Seconds until the next 08:15 Asia/Taipei automatic-rotation window."""
        current = now or datetime.now(ROTATION_TIMEZONE)
        if current.tzinfo is None:
            current = current.replace(tzinfo=ROTATION_TIMEZONE)
        local = current.astimezone(ROTATION_TIMEZONE)
        target_date = local.date() if local.time().replace(tzinfo=None) < datetime_time(8, 15) else local.date() + timedelta(days=1)
        target = datetime.combine(target_date, datetime_time(8, 15), tzinfo=ROTATION_TIMEZONE)
        return max(0.0, (target - local).total_seconds())

    @staticmethod
    def _settings_file_path() -> Path:
        path = Path(os.getenv("XMAN_SETTINGS", "/opt/xray-manager/config/settings.yaml"))
        if not path.exists():
            path = Path("/opt/xray-manager/config/settings.example.yaml")
        return path

    @staticmethod
    def _load_settings() -> dict[str, Any]:
        path = Manager._settings_file_path()
        data = yaml.safe_load(path.read_text(encoding="utf-8")) if path.exists() else {}
        return data if isinstance(data, dict) else {}

    def _current_settings_signature(self) -> tuple[str, int | None, int | None]:
        """Return a cheap file identity without reading the YAML contents."""
        path = self._settings_file_path()
        try:
            stat = path.stat()
            return (str(path), stat.st_mtime_ns, stat.st_size)
        except OSError:
            return (str(path), None, None)

    def reload_settings(self) -> None:
        """Reload settings only when the selected YAML file has changed."""
        path = self._settings_file_path()
        try:
            stat = path.stat()
            signature = (str(path), stat.st_mtime_ns, stat.st_size)
        except FileNotFoundError:
            signature = (str(path), None, None)

        if signature == self._settings_file_signature:
            return

        try:
            data = yaml.safe_load(path.read_text(encoding="utf-8")) if path.exists() else {}
            if not isinstance(data, dict):
                raise ValueError("settings root must be a YAML mapping")
        except (OSError, yaml.YAMLError, ValueError) as exc:
            # Remember this failed version too: don't parse/log the same bad file every 20s.
            self._settings_file_signature = signature
            log.error("Could not reload settings from %s; keeping last valid settings: %s", path, exc)
            return

        self.settings = data
        self._settings_file_signature = signature
        log.info("Reloaded settings from %s", path)

    @staticmethod
    def pool_group_for_config(config_key: str) -> str:
        if config_key.startswith("cf"):
            return "cf"
        if config_key.startswith("g"):
            return "g"
        raise ValueError(f"cannot determine pool group for config: {config_key}")

    def effective_family(self, config_key: str) -> str:
        return self.state.get_pool_selections()[self.pool_group_for_config(config_key)]

    def switch_pool(self, config_key: str, family: str) -> dict[str, Any]:
        # Serialize the pool selection change, activation, and rollback as one
        # transaction. RLock allows rotate() to take the same lock internally.
        with self._rotation_lock:
            self.refresh_configs()
            if config_key not in self.configs:
                raise ValueError(f"unknown config: {config_key}")
            group = self.pool_group_for_config(config_key)
            allowed = {"cf": ("lax", "fra"), "g": ("jpn", "fra")}
            if family not in allowed[group]:
                raise ValueError(f"pool {family!r} is not available for {group.upper()} configs")
            previous = self.state.get_pool_selections()[group]
            active_state = self.state.get()
            if (previous == family and active_state.get("config_key") == config_key
                    and active_state.get("active_family") == family):
                return {"ok": True, "config": config_key, "family": family,
                        "unchanged": True, "ip": self.state.get().get("active_ip")}
            self.state.set_pool_selection(group, family)
            try:
                result = self.rotate(family, config_key)
                result["pool_switched"] = True
                return result
            except Exception:
                self.state.set_pool_selection(group, previous)
                raise

    def domains_for(self, config_key: str | None) -> list[str]:
        """Read and validate the optional domain list for the active config key."""
        if not config_key:
            return []
        section = self.settings.get(config_key, {})
        if not isinstance(section, dict):
            return []
        raw_domains = section.get("domains", [])
        if not isinstance(raw_domains, list):
            log.warning("Ignoring invalid %s.domains: expected a list", config_key)
            return []
        domains: list[str] = []
        for raw in raw_domains:
            if not isinstance(raw, str):
                continue
            domain = raw.strip().lower().rstrip(".")
            if (domain and len(domain) <= 253
                    and re.fullmatch(r"(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}", domain)
                    and domain not in domains):
                domains.append(domain)
        return domains

    @staticmethod
    def _valid_domain_list(raw_domains: Any, label: str) -> list[str]:
        if not isinstance(raw_domains, list):
            log.warning("Ignoring invalid %s.domains: expected a list", label)
            return []
        domains: list[str] = []
        for raw in raw_domains:
            if not isinstance(raw, str):
                continue
            domain = raw.strip().lower().rstrip(".")
            if (domain and len(domain) <= 253
                    and re.fullmatch(r"(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}", domain)
                    and domain not in domains):
                domains.append(domain)
        return domains

    def domain_groups_for(self, config_key: str) -> list[dict[str, Any]]:
        """Return independently rotating domain groups for merged CF configs."""
        if config_key == "cf12":
            specs = (("cf1", "cf12-cf1-"), ("cf2", "cf12-cf2-"))
        elif config_key == "cfu":
            specs = (("cf5x", "cfu-5x-"), ("cf6x", "cfu-6x-"), ("cf7x", "cfu-7x-"))
        else:
            return []
        groups: list[dict[str, Any]] = []
        for key, prefix in specs:
            section = self.settings.get(key, {})
            if not isinstance(section, dict):
                continue
            domains = self._valid_domain_list(section.get("domains", []), key)
            if domains:
                groups.append({"key": key, "prefix": prefix, "domains": domains})
        return groups

    def domain_rotation_delay_for_group(self, group_key: str) -> float:
        section = self.settings.get(group_key, {})
        raw = section.get("domain_rotation_hours", [3, 6]) if isinstance(section, dict) else [3, 6]
        try:
            minimum, maximum = float(raw[0]), float(raw[1])
            if not (0.25 <= minimum <= maximum <= 24):
                raise ValueError
        except (TypeError, ValueError, IndexError, KeyError):
            log.warning("Invalid %s.domain_rotation_hours; using 3–6 hours", group_key)
            minimum, maximum = 3.0, 6.0
        return random.uniform(minimum * 3600, maximum * 3600)

    def _merged_domain_map(self, config_key: str, base: dict[str, Any]) -> tuple[dict[str, str], dict[str, str]]:
        groups = self.domain_groups_for(config_key)
        saved = self.state.get_domain_states(config_key)
        by_tag: dict[str, str] = {}
        selected: dict[str, str] = {}
        tags = [str(item.get("tag", "")) for item in base.get("outbounds", [])
                if isinstance(item, dict)]
        for group in groups:
            key, prefix, domains = group["key"], group["prefix"], group["domains"]
            current = saved.get(key)
            if not current:
                current = self._choose_from_domains(domains)
            if not current:
                continue
            selected[key] = current
            for tag in tags:
                if tag.startswith(prefix):
                    by_tag[tag] = current
        return by_tag, selected

    @staticmethod
    def _choose_from_domains(domains: list[str], current: str | None = None) -> str | None:
        if not domains:
            return None
        choices = [item for item in domains if item != current] or domains
        return random.choice(choices)

    def _validate_merged_template(self, config_key: str, base: dict[str, Any]) -> None:
        if config_key not in ("cf12", "cfu"):
            return
        expected = ({"cf12-cf1-": 3, "cf12-cf2-": 3} if config_key == "cf12"
                    else {"cfu-5x-": 2, "cfu-6x-": 2, "cfu-7x-": 2})
        proxy_tags = [str(item.get("tag", "")) for item in base.get("outbounds", [])
                      if isinstance(item, dict) and item.get("protocol") in ("vless", "vmess")]
        if len(proxy_tags) != 6:
            raise RuntimeError(f"{config_key} requires exactly six proxy outbounds; found {len(proxy_tags)}")
        for prefix, count in expected.items():
            actual = sum(tag.startswith(prefix) for tag in proxy_tags)
            if actual != count:
                raise RuntimeError(f"{config_key} requires {count} nodes with tag prefix {prefix}; found {actual}")

    def _balancer_options(self, config_key: str) -> tuple[str | None, list[str] | None]:
        if config_key == "cf12":
            return "cf12-balancer", ["cf12-"]
        if config_key == "cfu":
            return "cfu-balancer", ["cfu-"]
        return None, None

    def next_domain_rotation_delay(self, config_key: str) -> float:
        section = self.settings.get(config_key, {})
        raw = section.get("domain_rotation_hours", [3, 6]) if isinstance(section, dict) else [3, 6]
        try:
            minimum, maximum = float(raw[0]), float(raw[1])
            if not (0.25 <= minimum <= maximum <= 24):
                raise ValueError
        except (TypeError, ValueError, IndexError, KeyError):
            log.warning("Invalid %s.domain_rotation_hours; using 3–6 hours", config_key)
            minimum, maximum = 3.0, 6.0
        return random.uniform(minimum * 3600, maximum * 3600)

    def _choose_domain(self, config_key: str, current: str | None = None) -> str | None:
        domains = self.domains_for(config_key)
        if not domains:
            return None
        choices = [item for item in domains if item != current] or domains
        return random.choice(choices)

    def wan_alive(self, address_family: int = socket.AF_INET6) -> bool:
        """Probe WAN reachability with family-specific TCP/443 targets."""
        if address_family == socket.AF_INET:
            for host in ("1.1.1.1", "223.5.5.5"):
                try:
                    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as conn:
                        conn.settimeout(2)
                        conn.connect((host, 443))
                        return True
                except OSError as exc:
                    log.warning("IPv4 WAN probe failed: target=%s:443 error=%s: %s",
                                host, type(exc).__name__, exc)
            log.warning("IPv4 WAN probe failed: all targets unreachable")
            return False

        if address_family != socket.AF_INET6:
            raise ValueError("address_family must be socket.AF_INET or socket.AF_INET6")

        wan_check = self.settings.get("wan_check", {})
        ipv6_check = wan_check.get("ipv6", {}) if isinstance(wan_check, dict) else {}
        configured_targets = ipv6_check.get("targets") if isinstance(ipv6_check, dict) else None
        targets = configured_targets or ("ipv6.ustc.edu.cn", "test6.nju.edu.cn")
        if not isinstance(targets, (list, tuple)) or not targets:
            log.warning("IPv6 WAN probe configuration invalid; no targets configured")
            return False
        try:
            port = int(ipv6_check.get("port", 443))
            timeout = float(ipv6_check.get("timeout", 5))
            if not 1 <= port <= 65535 or not 0.5 <= timeout <= 30:
                raise ValueError
        except (TypeError, ValueError):
            log.warning("Invalid wan_check.ipv6 port/timeout; using port=443 timeout=5s")
            port, timeout = 443, 5.0

        for raw_host in targets:
            if not isinstance(raw_host, str) or not raw_host.strip():
                log.warning("Skipping invalid IPv6 WAN probe target: %r", raw_host)
                continue
            host = raw_host.strip()
            try:
                addresses = socket.getaddrinfo(host, port, socket.AF_INET6, socket.SOCK_STREAM)
            except socket.gaierror as exc:
                log.warning("IPv6 WAN probe DNS failed: target=%s error=%s: %s",
                            host, type(exc).__name__, exc)
                continue
            if not addresses:
                log.warning("IPv6 WAN probe DNS returned no AAAA address: target=%s", host)
                continue

            connected = False
            seen: set[tuple[str, int]] = set()
            for family, socktype, proto, _, sockaddr in addresses:
                endpoint = (sockaddr[0], sockaddr[1])
                if endpoint in seen:
                    continue
                seen.add(endpoint)
                try:
                    with socket.socket(family, socktype, proto) as conn:
                        conn.settimeout(timeout)
                        conn.connect(sockaddr)
                    log.info("IPv6 WAN probe succeeded: target=%s address=[%s]:%s",
                             host, endpoint[0], endpoint[1])
                    connected = True
                    break
                except OSError as exc:
                    log.warning("IPv6 WAN probe TCP failed: target=%s address=[%s]:%s error=%s: %s",
                                host, endpoint[0], endpoint[1], type(exc).__name__, exc)
            if connected:
                return True

        log.warning("IPv6 WAN probe failed: all configured university targets unreachable")
        return False

    def bootstrap(self) -> bool:
        saved_selection = self.state.get_selected_config()
        selected = saved_selection if saved_selection in self.configs else next(iter(self.configs), None)
        if selected is None:
            log.error("No usable config_*.json files found in %s", self.config_dir)
            return False
        family = self.effective_family(selected)
        if saved_selection == selected and self.state.get().get("active_family") == family:
            try:
                if self.xray.start_existing():
                    log.info("Restored last-known-good Xray config (%s)", selected)
                    return True
            except Exception:
                log.exception("Could not restore previous Xray config")
        if not self.rotation_window_open():
            log.info("Initial automatic Xray activation deferred until 08:15 Asia/Taipei")
            return False
        if not self.wan_alive(socket.AF_INET6):
            log.warning("WAN unavailable during bootstrap; preserving prior state without blaming an IP")
            return False
        try:
            self.rotate(family, selected)
            return True
        except Exception:
            log.exception("Initial Xray activation failed")
            return False

    def health_check(self) -> bool:
        running = self.xray.status()["running"]
        local_inbound_error = False
        try:
            if self.xray.verify():
                self.health_fail = 0
                return True
        except LocalProxyError:
            local_inbound_error = True
            log.exception("Xray local HTTP proxy inbound is unavailable")
        except Exception:
            log.exception("Xray proxy health verification raised an error")
        if not self.wan_alive():
            self.health_fail = 0
            log.warning("Proxy health check failed while WAN is unavailable; no IP feedback")
            return False

        if running and local_inbound_error:
            # A missing local listener is an Xray/config fault, not evidence against the exit IP.
            try:
                return self.xray.restart_existing()
            except Exception:
                log.exception("Local Xray restart failed; exit IP was not penalized")
                return False

        if running:
            self.health_fail += 1
            if self.health_fail < 2:
                log.warning("Proxy health probe failed once; waiting for confirmation")
                return False
            self.health_fail = 0
            # A single shared HTTP probe may traverse any round-robin outbound.
            # It cannot identify which node failed, so do not penalize an arbitrary IP.
            log.warning("Proxy health failure is not attributable to a specific balancer node; no per-node IP feedback")
        else:
            # A dead process is not itself evidence that the current exit IP is bad.
            try:
                if self.xray.start_existing():
                    return True
            except Exception:
                log.exception("Could not restart the last-known-good Xray config")

        selected = self.state.get_selected_config()
        if selected not in self.configs:
            selected = next(iter(self.configs), None)
        if selected is None:
            log.error("No usable config_*.json files found; cannot recover Xray")
            return False
        if not self.rotation_window_open():
            log.warning("Automatic Xray recovery rotation suppressed outside 08:15–23:59 Asia/Taipei")
            return False
        self.rotate(self.effective_family(selected), selected)
        return True

    @staticmethod
    def next_rotation_delay() -> float:
        # Preserve the audited Windows manager's 1–6 hour long-tail cadence.
        return min(max(random.lognormvariate(math.log(2.5 * 3600), 0.5),
                       3600), 6 * 3600)

    def refresh_configs(self) -> None:
        """Refresh settings and discover config files only on explicit API/user actions."""
        self.reload_settings()
        self.configs = discover_config_files(self.config_dir)

    def _runtime_domain_for_group(self, config_key: str, prefix: str) -> str | None:
        """Read the domain actually applied to active outbound(s), not just saved intent."""
        active = self.state.get()
        if active.get("config_key") != config_key:
            return None
        try:
            runtime = json.loads(self.xray.config_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        domains: list[str] = []
        for outbound in proxy_outbounds(runtime):
            tag = str(outbound.get("tag", ""))
            if not tag.startswith(prefix):
                continue
            stream = outbound.get("streamSettings", {})
            if not isinstance(stream, dict):
                continue
            tls = stream.get("tlsSettings", {})
            domain = tls.get("serverName") if isinstance(tls, dict) else None
            if not isinstance(domain, str) or not domain.strip():
                network = stream.get("network")
                transport = stream.get("xhttpSettings", {}) if network in ("xhttp", "splithttp") else stream.get("wsSettings", {})
                if isinstance(transport, dict):
                    domain = transport.get("host")
                    if not domain and isinstance(transport.get("headers"), dict):
                        domain = transport["headers"].get("Host")
            if isinstance(domain, str) and domain.strip() and domain.strip() not in domains:
                domains.append(domain.strip())
        return " / ".join(domains) if domains else None

    def list_configs(self) -> dict[str, Any]:
        self.refresh_configs()
        selected = self.state.get_selected_config()
        if selected not in self.configs:
            selected = next(iter(self.configs), None)
        active = self.state.get()
        return {
            "selected": selected,
            "pool_selections": self.state.get_pool_selections(),
            "configs": [
                {"key": key, "family": family, "pool": self.effective_family(key), "filename": path.name,
                 "available": path.is_file(),
                 "selected": key == selected,
                 "active": key == active.get("config_key"),
                 "current_domain": active.get("active_domain") if key == active.get("config_key") else None,
                 "domains": self.domains_for(key),
                 "domain_groups": [
                     {**group, "current_domain": (
                         self._runtime_domain_for_group(key, group["prefix"])
                         or self.state.get_domain_states(key).get(group["key"]) or None
                     )}
                     for group in self.domain_groups_for(key)
                 ]}
                for key, (family, path) in self.configs.items()
            ],
        }

    def activate_config(self, config_key: str, *, tcp443_only: bool = False) -> dict[str, Any]:
        """Activate a saved config; scheduled CFU may use TCP/443-only candidate checks."""
        with self._rotation_lock:
            self.refresh_configs()
            if config_key not in self.configs:
                raise ValueError(f"unknown config: {config_key}")
            family = self.effective_family(config_key)
            result = self.rotate(family, config_key, tcp443_only=tcp443_only)
            result["config"] = config_key
            return result

    def activate_midnight_cfu(self) -> dict[str, Any]:
        """Schedule CFU activation through the normal config activation path."""
        with self._rotation_lock:
            self.refresh_configs()
            config_key = "cfu"
            if config_key not in self.configs:
                raise ValueError("midnight activation requires config_cfu.json")

            previous_pool = self.state.get_pool_selections()["cf"]
            self.state.set_pool_selection("cf", "lax")
            try:
                try:
                    # Midnight CFU requires TCP/443 reachability only.
                    result = self.activate_config(config_key, tcp443_only=True)
                    result["midnight_activation"] = True
                    return result
                except RuntimeError as exc:
                    message = str(exc)
                    all_three_lax_failed = (
                        "rejected: first node " in message
                        and "failed on 3 distinct IP candidates" in message
                    )
                    if not all_three_lax_failed:
                        raise

                    log.warning(
                        "Midnight CFU activation: three distinct LAX candidates failed; "
                        "switching CF pool to FRA and retrying: %s", message
                    )
                    self.state.set_pool_selection("cf", "fra")
                    result = self.activate_config(config_key, tcp443_only=True)
                    result["midnight_activation"] = True
                    result["pool_fallback"] = {"from": "lax", "to": "fra"}
                    return result
            except Exception:
                # Restore the prior pool selection only if the complete
                # scheduled activation failed. The runtime remains untouched
                # by this state rollback.
                if self.state.get_pool_selections()["cf"] != previous_pool:
                    self.state.set_pool_selection("cf", previous_pool)
                raise

    def rotate(self, family: str, config_key: str | None = None,
               rotate_domain: bool = False, *, tcp443_only: bool = False) -> dict[str, Any]:
        """Activate a config; optionally use TCP/443-only verification for midnight CFU."""
        family = {"ipv60": "lax", "ipv6": "jpn"}.get(family, family)
        if family not in ("lax", "jpn", "fra"):
            raise ValueError("family must be lax, jpn, or fra")
        if config_key is None:
            selected = self.state.get_selected_config()
            if selected not in self.configs or self.effective_family(selected) != family:
                selected = next((key for key in self.configs
                                 if self.effective_family(key) == family), None)
            config_key = selected
        if config_key not in self.configs or self.effective_family(config_key) != family:
            raise ValueError(f"no available config for IP pool family {family}")
        if not self.geo.status()["ready"]:
            raise RuntimeError("GeoIP/GeoSite data is not ready; update Geo assets before activating Xray")
        if not self._rotation_lock.acquire(blocking=False):
            raise RuntimeError("rotation already in progress")
        try:
            candidates = self.pools.list_candidates(family)
            active = self.state.get()
            base_path = self.configs[config_key][1]
            if not base_path.is_file():
                raise FileNotFoundError(f"Missing {config_key} VLESS/VMess template: {base_path}")
            base = json.loads(base_path.read_text(encoding="utf-8"))
            self._validate_merged_template(config_key, base)
            proxy_items = proxy_outbounds(base)
            node_tags = [str(item.get("tag", "")) for item in proxy_items]
            if not node_tags or any(not tag for tag in node_tags) or len(set(node_tags)) != len(node_tags):
                raise RuntimeError("every proxy outbound must have a unique non-empty tag")

            attempted_first_ips: set[str] = set()
            tested_first_ips: set[str] = set()
            if active.get("active_family") == family and active.get("config_key") == config_key:
                previous_nodes = active.get("node_ips", {})
                if isinstance(previous_nodes, dict):
                    attempted_first_ips.update(str(value) for value in previous_nodes.values() if value)
                elif active.get("active_ip"):
                    attempted_first_ips.add(str(active["active_ip"]))

            proxy = self.settings.get("proxy", {})
            auth = self.settings.get("credentials", {})
            required = ("http_user", "http_password")
            if any(not (os.getenv("XMAN_" + key.upper()) or str(auth.get(key, "")).strip())
                   or str(os.getenv("XMAN_" + key.upper()) or auth.get(key, "")).startswith("CHANGE_ME")
                   for key in required):
                raise RuntimeError("Set unique HTTP proxy credentials; CHANGE_ME placeholders are rejected")

            def secret(key: str) -> str:
                return os.getenv("XMAN_" + key.upper()) or str(auth[key])

            domain_groups = self.domain_groups_for(config_key)
            domain_states: dict[str, str] = {}
            domain_by_tag: dict[str, str] = {}
            domain = None
            if domain_groups:
                domain_by_tag, domain_states = self._merged_domain_map(config_key, base)
            else:
                domains = self.domains_for(config_key)
                current_domain = active.get("active_domain") if active.get("config_key") == config_key else None
                domain = (self._choose_domain(config_key, current_domain) if rotate_domain
                          else current_domain if current_domain in domains else self._choose_domain(config_key))

            balancer_tag, balancer_selector = self._balancer_options(config_key)
            last_error = "no eligible candidate"
            failed_first_candidates: list[tuple[str, str]] = []
            successful_first_candidates: list[tuple[str, dict[str, str], str, dict[str, Any], str, dict[str, Any]]] = []
            for attempt_number in range(1, 4):
                try:
                    selected = choose_distinct_ips(candidates, len(node_tags), attempted_first_ips)
                except LookupError as exc:
                    last_error = str(exc)
                    break

                # The first template outbound is the only node used for the probe.
                # Other nodes receive distinct candidate IPs only after a valid
                # first-node candidate is selected; they are not individually tested.
                ip_by_tag = {tag: str(item["ip"]) for tag, item in zip(node_tags, selected)}
                first_tag = node_tags[0]
                first_ip = ip_by_tag[first_tag]
                attempted_first_ips.add(first_ip)
                tested_first_ips.add(first_ip)

                try:
                    with socket.create_connection((first_ip, 443), timeout=2.5):
                        pass
                except OSError as exc:
                    if not self.wan_alive():
                        raise RuntimeError("WAN unavailable during first-node TCP precheck; candidate not penalized") from exc
                    failure_reason = f"TCP/443 failed ({type(exc).__name__}: {exc})"
                    failed_first_candidates.append((first_ip, failure_reason))
                    last_error = f"first node {first_tag} {failure_reason} for candidate {attempt_number}/3"
                    log.warning("First-node candidate failed TCP precheck: config=%s node=%s ip=%s attempt=%d/3 error=%s",
                                config_key, first_tag, first_ip, attempt_number, exc)
                    continue

                built = build_runtime_config(
                    base, first_ip, str(proxy.get("listen_host", "0.0.0.0")),
                    int(proxy.get("http_port", 7578)), int(proxy.get("socks5_port", 7579)),
                    secret("http_user"), secret("http_password"), domain=domain,
                    domain_by_tag=domain_by_tag or None,
                    ip_by_tag=ip_by_tag,
                    balancer_tag=balancer_tag, balancer_selector=balancer_selector,
                )
                first_stream = proxy_items[0].get("streamSettings", {})
                transport = first_stream.get("network", "unknown") if isinstance(first_stream, dict) else "unknown"
                xhttp = first_stream.get("xhttpSettings", {}) if isinstance(first_stream, dict) else {}
                try:
                    if tcp443_only:
                        log.info("Midnight TCP/443-only activation: config=%s node=%s ip=%s attempt=%d/3",
                                 config_key, first_tag, first_ip, attempt_number)
                        self.xray.apply_tcp443_only(built)
                    else:
                        probe = build_probe_config(built, first_tag)
                        log.info("Probing first outbound only: config=%s node=%s ip=%s attempt=%d/3 transport=%s",
                                 config_key, first_tag, first_ip, attempt_number, transport)
                        self.xray.apply_probe_then_full(probe, built)
                except ProbeVerificationError as exc:
                    if not self.wan_alive():
                        raise RuntimeError("WAN unavailable during first-node proxy verification; candidate not penalized") from exc
                    failure_reason = f"end-to-end verification failed ({type(exc).__name__}: {exc})"
                    failed_first_candidates.append((first_ip, failure_reason))
                    last_error = f"first node {first_tag} {failure_reason} for candidate {attempt_number}/3"
                    log.warning("First-node probe failed: config=%s node=%s ip=%s attempt=%d/3 error=%s",
                                config_key, first_tag, first_ip, attempt_number, exc)
                    continue
                except FullActivationError as exc:
                    # The first-node probe passed, but activation of the complete
                    # multi-node config failed. This is not attributable to the
                    # first-node IP. apply_probe_then_full() restores the config
                    # that was active before this attempt; if an earlier candidate
                    # completed successfully, keep it and commit that known-good
                    # candidate below. Otherwise abort without IP feedback.
                    if successful_first_candidates:
                        log.error(
                            "Full config activation failed after an earlier candidate succeeded; "
                            "preserving the last successful activation: config=%s node=%s ip=%s error=%s",
                            config_key, first_tag, first_ip, exc,
                        )
                        break
                    raise

                successful_first_candidates.append((first_ip, ip_by_tag, transport, xhttp, domain or "", domain_states))
                # Preserve the fast path: if candidate 1 succeeds, no further probes
                # are needed. If candidate 1 fails, test candidates 2 and 3 as well,
                # even when candidate 2 succeeds, so failures are judged as a group.
                if attempt_number == 1:
                    break

            if successful_first_candidates:
                # At least one candidate passed. Only failed candidates are cooled;
                # successful candidates are marked good. The last successful probe is
                # also the runtime currently active (a later failed probe restores it).
                for failed_ip, failure_reason in failed_first_candidates:
                    self.pools.mark_result(family, failed_ip, False)
                    log.warning("Cooling individually failed first-node candidate: config=%s node=%s ip=%s reason=%s",
                                config_key, node_tags[0], failed_ip, failure_reason)
                first_ip, ip_by_tag, transport, xhttp, successful_domain, successful_domain_states = successful_first_candidates[-1]
                for successful_ip, _, _, _, _, _ in successful_first_candidates:
                    self.pools.mark_result(family, successful_ip, True)
                self.state.set_active(family, first_ip, str(self.xray.config_path), config_key,
                                      domain=successful_domain or None,
                                      domain_states=successful_domain_states if domain_groups else None,
                                      node_ips=ip_by_tag)
                log.info("Config activation succeeded after first-node probes: key=%s file=%s node=%s "
                         "successful_ips=%s failed_ips=%s transport=%s xhttp_path=%s domain=%s node_ips=%s",
                         config_key, base_path.name, node_tags[0],
                         [item[0] for item in successful_first_candidates],
                         [item[0] for item in failed_first_candidates], transport,
                         xhttp.get("path") if isinstance(xhttp, dict) else None,
                         successful_domain or None, ip_by_tag)
                return {"ok": True, "family": family, "config": config_key, "ip": first_ip,
                        "ips": ip_by_tag, "domain": successful_domain or None,
                        "domains": successful_domain_states, "verified_node": node_tags[0],
                        "verified_ip": first_ip, "verified_candidates": len(tested_first_ips),
                        "xray": self.xray.status()}

            if len(tested_first_ips) < 3:
                # Fewer than three distinct candidates were tested, so the failures
                # remain individually attributable; retain the existing per-IP cooldown.
                for failed_ip, failure_reason in failed_first_candidates:
                    self.pools.mark_result(family, failed_ip, False)
                    log.warning("Cooling individually failed first-node candidate: config=%s node=%s ip=%s reason=%s",
                                config_key, node_tags[0], failed_ip, failure_reason)
                raise RuntimeError(
                    f"config {config_key} activation stopped: only {len(tested_first_ips)} distinct "
                    f"first-node candidate(s) could be tested; three tests are required to reject a config. "
                    f"Candidate pool may be insufficient. Last error: {last_error}"
                )
            log.error(
                "Config rejected after three distinct first-node candidates failed; no IP cooldown applied: "
                "config=%s node=%s ips=%s failures=%s",
                config_key, node_tags[0], sorted(tested_first_ips), failed_first_candidates,
            )
            raise RuntimeError(
                f"config {config_key} rejected: first node {node_tags[0]} failed on 3 distinct IP candidates "
                f"({', '.join(sorted(tested_first_ips))}); no IPs were cooled because all three probes failed. "
                f"Possible config/Xray fault. Last error: {last_error}"
            )
        finally:
            self._rotation_lock.release()

    def rotate_node(self, config_key: str, node_tag: str) -> dict[str, Any]:
        """Rotate exactly one outbound IP while preserving every other node and domain."""
        self.refresh_configs()
        if config_key not in self.configs:
            raise ValueError(f"unknown config: {config_key}")
        if not self._rotation_lock.acquire(blocking=False):
            raise RuntimeError("rotation already in progress")
        try:
            active = self.state.get()
            if active.get("config_key") != config_key or not active.get("active_ip"):
                raise RuntimeError("active config changed; node rotation skipped")
            family = self.effective_family(config_key)
            base_path = self.configs[config_key][1]
            if not base_path.is_file():
                raise FileNotFoundError(f"Missing {config_key} template: {base_path}")
            base = json.loads(base_path.read_text(encoding="utf-8"))
            self._validate_merged_template(config_key, base)
            proxy_items = proxy_outbounds(base)
            tags = [str(item.get("tag", "")) for item in proxy_items]
            if not tags or any(not tag for tag in tags) or len(set(tags)) != len(tags):
                raise RuntimeError("every proxy outbound must have a unique non-empty tag")
            if node_tag not in tags:
                raise ValueError(f"unknown proxy outbound tag: {node_tag}")

            node_ips = active.get("node_ips", {})
            if not isinstance(node_ips, dict) or not node_ips:
                try:
                    runtime = json.loads(self.xray.config_path.read_text(encoding="utf-8"))
                    node_ips = {str(item.get("tag")): str(item.get("settings", {}).get("address"))
                                for item in proxy_outbounds(runtime)
                                if item.get("tag") and isinstance(item.get("settings"), dict)
                                and item["settings"].get("address")}
                except (OSError, json.JSONDecodeError):
                    node_ips = {}
            if set(node_ips) != set(tags) or len(set(node_ips.values())) != len(tags):
                raise RuntimeError("active runtime does not have distinct per-node IPs; reactivate this config first")

            proxy = self.settings.get("proxy", {})
            auth = self.settings.get("credentials", {})
            required = ("http_user", "http_password")
            if any(not (os.getenv("XMAN_" + key.upper()) or str(auth.get(key, "")).strip())
                   or str(os.getenv("XMAN_" + key.upper()) or auth.get(key, "")).startswith("CHANGE_ME")
                   for key in required):
                raise RuntimeError("Set unique HTTP proxy credentials; CHANGE_ME placeholders are rejected")
            def secret(key: str) -> str:
                return os.getenv("XMAN_" + key.upper()) or str(auth[key])

            groups = self.domain_groups_for(config_key)
            domain_states: dict[str, str] = {}
            domain_by_tag: dict[str, str] = {}
            domain = None
            if groups:
                saved = self.state.get_domain_states(config_key)
                for group in groups:
                    key, prefix, domains = group["key"], group["prefix"], group["domains"]
                    current = saved.get(key)
                    if current not in domains:
                        current = self._choose_from_domains(domains)
                    if current:
                        domain_states[key] = current
                        for tag in tags:
                            if tag.startswith(prefix):
                                domain_by_tag[tag] = current
            else:
                domains = self.domains_for(config_key)
                domain = active.get("active_domain") if active.get("active_domain") in domains else self._choose_domain(config_key)

            exclude = {str(value) for tag, value in node_ips.items() if tag != node_tag}
            exclude.add(str(node_ips[node_tag]))
            candidates = self.pools.list_candidates(family)
            last_error = "no eligible replacement IP"
            for _ in range(5):
                try:
                    candidate = choose_ip(candidates, exclude)
                except LookupError as exc:
                    last_error = str(exc)
                    break
                new_ip = str(candidate["ip"])
                exclude.add(new_ip)
                try:
                    with socket.create_connection((new_ip, 443), timeout=2.5):
                        pass
                except OSError as exc:
                    last_error = f"TCP 443 precheck failed for {node_tag}: {type(exc).__name__}"
                    if not self.wan_alive():
                        last_error = "WAN unavailable; candidate not penalized"
                        break
                    self.pools.mark_result(family, new_ip, False)
                    continue
                self.pools.mark_result(family, new_ip, True)
                updated_nodes = dict(node_ips)
                updated_nodes[node_tag] = new_ip
                balancer_tag, balancer_selector = self._balancer_options(config_key)
                built = build_runtime_config(
                    base, new_ip, str(proxy.get("listen_host", "0.0.0.0")),
                    int(proxy.get("http_port", 7578)), int(proxy.get("socks5_port", 7579)),
                    secret("http_user"), secret("http_password"), domain=domain,
                    domain_by_tag=domain_by_tag or None, ip_by_tag=updated_nodes,
                    balancer_tag=balancer_tag, balancer_selector=balancer_selector,
                )
                try:
                    self.xray.apply(built)
                except ProxyVerificationError as exc:
                    if not self.wan_alive():
                        last_error = "WAN unavailable during proxy verification; candidate not penalized"
                        break
                    last_error = f"proxy verification failed after rotating {node_tag}: {exc}"
                    continue
                primary_ip = str(updated_nodes[tags[0]])
                self.state.set_active(family, primary_ip, str(self.xray.config_path), config_key,
                                      domain=domain, domain_states=domain_states if groups else None,
                                      node_ips=updated_nodes)
                log.info("Rotated one outbound IP: config=%s node=%s old_ip=%s new_ip=%s",
                         config_key, node_tag, node_ips[node_tag], new_ip)
                return {"ok": True, "config": config_key, "node": node_tag,
                        "old_ip": node_ips[node_tag], "ip": new_ip,
                        "ips": updated_nodes, "xray": self.xray.status()}
            raise RuntimeError(last_error)
        finally:
            self._rotation_lock.release()

    def rotate_domain(self, config_key: str, group_key: str | None = None) -> dict[str, Any]:
        """Rotate one domain group (or the legacy config domain) without changing the exit IP."""
        self.reload_settings()
        if config_key not in self.configs:
            raise ValueError(f"unknown config: {config_key}")
        if not self._rotation_lock.acquire(blocking=False):
            raise RuntimeError("rotation already in progress")
        try:
            active = self.state.get()
            if active.get("config_key") != config_key or not active.get("active_ip"):
                raise RuntimeError("active config changed; domain rotation skipped")
            base_path = self.configs[config_key][1]
            if not base_path.is_file():
                raise FileNotFoundError(f"Missing {config_key} template: {base_path}")
            base = json.loads(base_path.read_text(encoding="utf-8"))
            self._validate_merged_template(config_key, base)
            proxy = self.settings.get("proxy", {})
            auth = self.settings.get("credentials", {})
            required = ("http_user", "http_password")
            if any(not (os.getenv("XMAN_" + key.upper()) or str(auth.get(key, "")).strip())
                   or str(os.getenv("XMAN_" + key.upper()) or auth.get(key, "")).startswith("CHANGE_ME")
                   for key in required):
                raise RuntimeError("Set unique HTTP proxy credentials; CHANGE_ME placeholders are rejected")
            def secret(key: str) -> str:
                return os.getenv("XMAN_" + key.upper()) or str(auth[key])

            groups = self.domain_groups_for(config_key)
            domain_states: dict[str, str] = {}
            domain_by_tag: dict[str, str] = {}
            domain = None
            if groups:
                saved = self.state.get_domain_states(config_key)
                known = {group["key"] for group in groups}
                if group_key is not None and group_key not in known:
                    raise ValueError(f"unknown domain group: {group_key}")
                for group in groups:
                    key, prefix, domains = group["key"], group["prefix"], group["domains"]
                    current = saved.get(key)
                    if not current:
                        current = self._choose_from_domains(domains)
                    if key == group_key or group_key is None:
                        if current not in domains:
                            current = self._choose_from_domains(domains)
                        if len(domains) > 1:
                            current = self._choose_from_domains(domains, current)
                    if current:
                        domain_states[key] = current
                        for outbound in base.get("outbounds", []):
                            if isinstance(outbound, dict) and str(outbound.get("tag", "")).startswith(prefix):
                                domain_by_tag[str(outbound["tag"])] = current
                if group_key is not None and group_key not in domain_states:
                    raise RuntimeError(f"no valid domains configured for {group_key}")
            else:
                domains = self.domains_for(config_key)
                if len(domains) < 2:
                    return {"ok": True, "config": config_key, "domain": active.get("active_domain"),
                            "skipped": "fewer than two configured domains"}
                current = active.get("active_domain")
                domain = self._choose_domain(config_key, current)
                if not domain or domain == current:
                    return {"ok": True, "config": config_key, "domain": current,
                            "skipped": "no alternate domain"}

            node_ips = active.get("node_ips", {})
            if not isinstance(node_ips, dict) or not node_ips:
                # Migrate older runtime state from the last committed Xray config.
                try:
                    runtime = json.loads(self.xray.config_path.read_text(encoding="utf-8"))
                    node_ips = {str(item.get("tag")): str(item.get("settings", {}).get("address"))
                                for item in proxy_outbounds(runtime)
                                if item.get("tag") and isinstance(item.get("settings"), dict)
                                and item["settings"].get("address")}
                except (OSError, json.JSONDecodeError):
                    node_ips = {}
            if not node_ips:
                node_ips = {str(item.get("tag")): str(active["active_ip"])
                            for item in proxy_outbounds(base) if item.get("tag")}
            base_tags = {str(item.get("tag")) for item in proxy_outbounds(base)}
            if set(node_ips) != base_tags:
                raise RuntimeError("saved per-node IP map does not match the active config template; reactivate the config before rotating domains")
            unique_ips = list(node_ips.values())
            if len(unique_ips) != len(set(unique_ips)):
                raise RuntimeError("saved runtime contains duplicate node IPs; reactivate the config to allocate distinct IPs")
            first_ip = next(iter(node_ips.values()))
            balancer_tag, balancer_selector = self._balancer_options(config_key)
            built = build_runtime_config(
                base, first_ip, str(proxy.get("listen_host", "0.0.0.0")),
                int(proxy.get("http_port", 7578)), int(proxy.get("socks5_port", 7579)),
                secret("http_user"), secret("http_password"), domain=domain,
                domain_by_tag=domain_by_tag or None, ip_by_tag=node_ips,
                balancer_tag=balancer_tag, balancer_selector=balancer_selector,
            )
            self.xray.apply(built)
            self.state.set_active(str(active["active_family"]), first_ip,
                                  str(self.xray.config_path), config_key, domain=domain,
                                  domain_states=domain_states if groups else None,
                                  node_ips=node_ips)
            log.info("Rotated domain group for %s/%s; all %d node IPs unchanged",
                     config_key, group_key or "all", len(node_ips))
            return {"ok": True, "config": config_key, "group": group_key,
                    "ip": first_ip, "ips": node_ips, "domain": domain,
                    "domains": domain_states, "xray": self.xray.status()}
        finally:
            self._rotation_lock.release()

manager = Manager()


def require_token(authorization: str | None = Header(default=None)) -> None:
    expected = os.getenv("XMAN_API_TOKEN", "").strip()
    supplied = authorization or ""
    if not expected:
        raise HTTPException(status_code=503, detail="XMAN_API_TOKEN is not configured")
    if not supplied.startswith("Bearer ") or not secrets.compare_digest(supplied[7:], expected):
        raise HTTPException(status_code=401, detail="invalid bearer token")


scheduler_wakeup = asyncio.Event()


def seconds_until_taipei_midnight(now: datetime | None = None) -> float:
    current = now or datetime.now(ROTATION_TIMEZONE)
    if current.tzinfo is None:
        current = current.replace(tzinfo=ROTATION_TIMEZONE)
    local = current.astimezone(ROTATION_TIMEZONE)
    target = datetime.combine(local.date() + timedelta(days=1), datetime_time.min,
                              tzinfo=ROTATION_TIMEZONE)
    return max(0.0, (target - local).total_seconds())


async def run_midnight_cfu_once() -> None:
    """Run the daily CFU activation once during the 00:00–08:15 sleep window."""
    local_now = datetime.now(ROTATION_TIMEZONE)
    if local_now.time().replace(tzinfo=None) >= datetime_time(8, 15):
        return

    today = local_now.date().isoformat()
    marker = manager.state.path.parent / "midnight-cfu-activation-date"
    try:
        if marker.read_text(encoding="utf-8").strip() == today:
            return
    except OSError:
        pass

    try:
        result = await asyncio.to_thread(manager.activate_midnight_cfu)
    except Exception:
        # A failed activation must remain eligible for another attempt during
        # the sleep window; do not mark the date as completed.
        log.exception("Daily midnight CFU activation failed; preserving the previous runtime")
        return

    log.info("Daily midnight CFU activation completed: %s", result)
    try:
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(today, encoding="utf-8")
    except OSError:
        log.exception("Could not persist the successful midnight CFU activation date")


def midnight_cfu_return_pending(now: datetime | None = None) -> bool:
    """True only while today's scheduled midnight CFU still needs its G1 return."""
    local_now = now or datetime.now(ROTATION_TIMEZONE)
    if local_now.tzinfo is None:
        local_now = local_now.replace(tzinfo=ROTATION_TIMEZONE)
    local_now = local_now.astimezone(ROTATION_TIMEZONE)
    today = local_now.date().isoformat()
    marker = manager.state.path.parent / "midnight-cfu-activation-date"
    try:
        activated_date = marker.read_text(encoding="utf-8").strip()
    except OSError:
        return False
    return activated_date == today and manager.state.get().get("config_key") == "cfu"


async def run_morning_g1_once(now: datetime | None = None) -> None:
    """At/after 08:15, return from today's scheduled midnight CFU to G1."""
    local_now = now or datetime.now(ROTATION_TIMEZONE)
    if local_now.tzinfo is None:
        local_now = local_now.replace(tzinfo=ROTATION_TIMEZONE)
    local_now = local_now.astimezone(ROTATION_TIMEZONE)
    if local_now.time().replace(tzinfo=None) < datetime_time(8, 15):
        return
    today = local_now.date().isoformat()
    marker = manager.state.path.parent / "morning-g1-resume-date"
    try:
        if marker.read_text(encoding="utf-8").strip() == today:
            return
    except OSError:
        pass
    # Only undo CFU when today's midnight scheduler actually activated it.
    # A manually selected CFU config during daytime must remain untouched.
    if not midnight_cfu_return_pending(local_now):
        return
    if "g1" not in manager.configs:
        log.error("08:15 G1 resume skipped: config_g1.json is unavailable")
        return
    try:
        # Deliberately omit tcp443_only: restore the original probe + full
        # end-to-end proxy verification path.
        result = await asyncio.to_thread(manager.activate_config, "g1")
    except Exception:
        log.exception("08:15 G1 resume failed; keeping the current CFU runtime")
        return
    log.info("08:15 G1 resume completed with normal proxy verification: %s", result)
    try:
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(today, encoding="utf-8")
    except OSError:
        log.exception("Could not persist the successful 08:15 G1 resume date")


async def rotation_scheduler() -> None:
    while True:
        # If the service starts during the sleep window, perform today's
        # midnight activation before attempting to restore/bootstrap Xray.
        await run_midnight_cfu_once()
        await run_morning_g1_once()
        if manager.rotation_window_open() and midnight_cfu_return_pending():
            log.warning("Scheduled midnight CFU is still active after 08:15; deferring bootstrap until G1 resume succeeds")
            await asyncio.sleep(random.uniform(120, 240))
            continue
        # Restore an already-committed Xray config at any hour; bootstrap itself
        # defers any new IP/config activation until the automatic window opens.
        if await asyncio.to_thread(manager.bootstrap):
            break
        if not manager.rotation_window_open():
            delay = min(manager.seconds_until_rotation_window(),
                         seconds_until_taipei_midnight())
            log.info("Automatic IP/domain rotation is paused; waiting for midnight activation or 08:15 resume")
            try:
                await asyncio.wait_for(scheduler_wakeup.wait(), timeout=delay)
            except asyncio.TimeoutError:
                pass
            scheduler_wakeup.clear()
        else:
            await asyncio.sleep(random.uniform(120, 240))

    next_rotation = time.monotonic() + manager.next_rotation_delay()
    scheduled_config = manager.state.get_selected_config()
    next_domain_rotations: dict[str, float] = {}
    next_health = time.monotonic() + random.uniform(8 * 60, 20 * 60)
    health_paused = False
    settings_signature = manager._settings_file_signature

    def reset_domain_schedule(config_key: str | None, now: float) -> dict[str, float]:
        if config_key not in manager.configs:
            return {}
        groups = manager.domain_groups_for(config_key)
        if groups:
            return {group["key"]: now + manager.domain_rotation_delay_for_group(group["key"])
                    for group in groups if len(group["domains"]) > 1}
        return ({"__legacy__": now + manager.next_domain_rotation_delay(config_key)}
                if len(manager.domains_for(config_key)) > 1 else {})

    next_domain_rotations = reset_domain_schedule(scheduled_config, time.monotonic())
    while True:
        # The midnight deadline is also checked in the main loop, so crossing
        # 00:00 activates CFU even when the service has been running all day.
        await run_midnight_cfu_once()
        await run_morning_g1_once()
        if manager.rotation_window_open() and midnight_cfu_return_pending():
            log.warning("Scheduled midnight CFU is still active after 08:15; pausing daytime rotations until G1 resumes")
            await asyncio.sleep(random.uniform(120, 240))
            continue
        # Wait only until the nearest deadline, or until an API action changes scheduling state.
        scheduler_wakeup.clear()
        now = time.monotonic()
        selected = manager.state.get_selected_config()
        if selected not in manager.configs:
            selected = next(iter(manager.configs), None)
        current_settings_signature = manager._current_settings_signature()
        if current_settings_signature != settings_signature:
            manager.reload_settings()
        if selected != scheduled_config or current_settings_signature != settings_signature:
            scheduled_config = selected
            settings_signature = current_settings_signature
            next_domain_rotations = reset_domain_schedule(scheduled_config, now)

        rotation_window_open = manager.rotation_window_open()
        if rotation_window_open and scheduled_config in manager.configs:
            for group_key, due_at in list(next_domain_rotations.items()):
                if now < due_at:
                    continue
                try:
                    if group_key == "__legacy__":
                        await asyncio.to_thread(manager.rotate_domain, scheduled_config)
                        next_domain_rotations[group_key] = time.monotonic() + manager.next_domain_rotation_delay(scheduled_config)
                    else:
                        await asyncio.to_thread(manager.rotate_domain, scheduled_config, group_key)
                        next_domain_rotations[group_key] = time.monotonic() + manager.domain_rotation_delay_for_group(group_key)
                except Exception:
                    log.exception("Scheduled domain rotation failed for %s/%s; retrying after a short backoff",
                                  scheduled_config, group_key)
                    next_domain_rotations[group_key] = time.monotonic() + random.uniform(120, 300)

        now = time.monotonic()
        if not rotation_window_open:
            # Fully pause automatic health checks during the sleep window.
            # Schedule the next check after the window reopens; do not replay
            # a health check that became overdue overnight.
            if not health_paused:
                next_health = (
                    time.monotonic()
                    + manager.seconds_until_rotation_window()
                    + random.uniform(8 * 60, 20 * 60)
                )
                health_paused = True
        else:
            health_paused = False
            if now >= next_health:
                try:
                    await asyncio.to_thread(manager.health_check)
                except Exception:
                    log.exception("Proxy health recovery failed")
                next_health = time.monotonic() + random.uniform(8 * 60, 20 * 60)

        if rotation_window_open and now >= next_rotation:
            selected = manager.state.get_selected_config()
            if selected not in manager.configs:
                selected = next(iter(manager.configs), None)
            if selected is None:
                log.error("No config_*.json files available; scheduled rotation skipped")
                next_rotation = time.monotonic() + random.uniform(120, 300)
            else:
                family = manager.effective_family(selected)
                try:
                    active = manager.state.get()
                    node_ips = active.get("node_ips", {}) if active.get("config_key") == selected else {}
                    if isinstance(node_ips, dict) and node_ips:
                        # Rotate one outbound at a time; every other node keeps its IP.
                        node_tag = random.choice(list(node_ips))
                        await asyncio.to_thread(manager.rotate_node, selected, node_tag)
                    else:
                        # First activation or legacy state: allocate a complete distinct set.
                        await asyncio.to_thread(manager.rotate, family, selected, False)
                    next_rotation = time.monotonic() + manager.next_rotation_delay()
                except Exception:
                    log.exception("Scheduled rotation failed; retrying after a short backoff")
                    next_rotation = time.monotonic() + random.uniform(120, 300)

        if rotation_window_open:
            deadlines = [next_health, next_rotation, *next_domain_rotations.values(),
                         time.monotonic() + seconds_until_taipei_midnight()]
        else:
            # Ignore automatic-task deadlines while sleeping, but wake at
            # midnight for CFU activation and again at 08:15 to resume tasks.
            sleep_until = min(manager.seconds_until_rotation_window(),
                              seconds_until_taipei_midnight())
            deadlines = [time.monotonic() + sleep_until]
        timeout = max(0.0, min(deadlines) - time.monotonic())
        try:
            await asyncio.wait_for(scheduler_wakeup.wait(), timeout=timeout)
        except asyncio.TimeoutError:
            pass

@asynccontextmanager
async def lifespan(_: FastAPI):
    log.info("Xray Manager API starting")
    task = asyncio.create_task(rotation_scheduler())
    yield
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
    manager.xray.stop()


from .web.config_api import router as config_editor_router


app = FastAPI(title="Xray Manager", version="0.2.0",
              description="NAS-hosted Xray runtime and IPv6 pool manager.", lifespan=lifespan)


app.include_router(config_editor_router)


@app.get("/config", include_in_schema=False)
async def config_editor_page() -> FileResponse:
    return FileResponse(Path(__file__).parent / "web" / "config.html")


@app.get("/", include_in_schema=False)
async def dashboard() -> FileResponse:
    return FileResponse(Path(__file__).parent / "web" / "index.html")


@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok", "service": "xray-manager"}


def runtime_proxy_node_ips() -> dict[str, str]:
    """Read the actual tag-to-address mapping from Xray's committed runtime config."""
    path = manager.xray.config_path
    try:
        config = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    found: dict[str, str] = {}
    for outbound in proxy_outbounds(config):
        tag = outbound.get("tag")
        settings = outbound.get("settings")
        if not isinstance(tag, str) or not tag or not isinstance(settings, dict):
            continue
        address = settings.get("address")
        if not isinstance(address, str) or not address.strip():
            nodes = settings.get("vnext")
            if isinstance(nodes, list):
                address = next((node.get("address") for node in nodes
                                if isinstance(node, dict) and isinstance(node.get("address"), str)
                                and node["address"].strip()), None)
        if isinstance(address, str) and address.strip():
            found[tag] = address.strip()
    return found


def runtime_proxy_ips() -> list[str]:
    """Read unique proxy addresses from the actual committed Xray runtime."""
    return list(dict.fromkeys(runtime_proxy_node_ips().values()))


@app.get("/api/v1/status", dependencies=[Depends(require_token)])
async def status() -> dict[str, Any]:
    proxy = manager.settings.get("proxy", {})
    runtime_node_ips = runtime_proxy_node_ips()
    faults = fault_history.list_recent() + manager.pools.domain_fault_events(20)
    faults.sort(key=lambda item: str(item.get("timestamp", "")), reverse=True)
    rotation_active = manager.rotation_window_open()
    rotation_status: dict[str, Any] = {
        "active": rotation_active,
        "timezone": "Asia/Taipei",
        "window_start": "08:15",
        "window_end": "23:59",
    }
    if not rotation_active:
        local_now = datetime.now(ROTATION_TIMEZONE)
        resume_at = local_now.replace(hour=8, minute=15, second=0, microsecond=0)
        rotation_status["resume_at"] = resume_at.isoformat()
    return {"active": manager.state.get(), "runtime_ips": list(dict.fromkeys(runtime_node_ips.values())),
            "runtime_node_ips": runtime_node_ips,
            "automatic_rotation": rotation_status,
            "pools": manager.pools.counts(),
            "permanent_ips": manager.pools.permanent_counts(),
            "faults": faults[:20],
            "xray": manager.xray.status(), "geo": manager.geo.status(),
            "access": {"api_port": 7580,
                       "http_port": int(proxy.get("http_port", 7578)),
                       "socks5_port": int(proxy.get("socks5_port", 7579))}}


@app.get("/api/v1/configs", dependencies=[Depends(require_token)])
async def configs() -> dict[str, Any]:
    result = manager.list_configs()
    scheduler_wakeup.set()
    return result


@app.post("/api/v1/configs/{config_key}/activate", dependencies=[Depends(require_token)])
async def activate_config(config_key: str) -> dict[str, Any]:
    try:
        result = await asyncio.to_thread(manager.activate_config, config_key)
        scheduler_wakeup.set()
        return result
    except (ValueError, LookupError, FileNotFoundError, RuntimeError, OSError) as exc:
        log.warning("Config activation failed: key=%s error=%s", config_key, exc)
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.post("/api/v1/configs/{config_key}/pool/{family}", dependencies=[Depends(require_token)])
async def switch_config_pool(config_key: str, family: str) -> dict[str, Any]:
    try:
        result = await asyncio.to_thread(manager.switch_pool, config_key, family)
        scheduler_wakeup.set()
        return result
    except (ValueError, LookupError, FileNotFoundError, RuntimeError, OSError) as exc:
        log.warning("IP pool switch failed: config=%s family=%s error=%s", config_key, family, exc)
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.post("/api/v1/configs/{config_key}/domains/{group_key}/rotate", dependencies=[Depends(require_token)])
async def rotate_config_domain(config_key: str, group_key: str) -> dict[str, Any]:
    try:
        return await asyncio.to_thread(manager.rotate_domain, config_key, group_key)
    except (ValueError, LookupError, FileNotFoundError, RuntimeError, OSError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.post("/api/v1/configs/{config_key}/nodes/{node_tag}/rotate", dependencies=[Depends(require_token)])
async def rotate_config_node(config_key: str, node_tag: str) -> dict[str, Any]:
    try:
        return await asyncio.to_thread(manager.rotate_node, config_key, node_tag)
    except (ValueError, LookupError, FileNotFoundError, RuntimeError, OSError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.get("/api/v1/pools/{family}", dependencies=[Depends(require_token)])
async def pool(family: str) -> dict[str, Any]:
    try:
        items = manager.pools.list_candidates(family)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return {"family": family, "count": len(items), "pool": items}


@app.post("/api/v1/rotate/{family}", dependencies=[Depends(require_token)])
async def rotate(family: str) -> dict[str, Any]:
    try:
        return await asyncio.to_thread(manager.rotate, family)
    except (ValueError, LookupError, FileNotFoundError, RuntimeError, OSError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
