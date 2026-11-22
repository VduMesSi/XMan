from __future__ import annotations

import asyncio
import json
import logging
import math
import random
import os
import secrets
import socket
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import yaml
from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.responses import FileResponse

from .core.pool import PoolRepository
from .core.runtime_state import RuntimeState
from .core.selector import choose_ip
from .proxy.config_builder import build_runtime_config
from .services.xray_process import LocalProxyError, ProxyVerificationError, XrayProcess
from .services.geo_manager import GeoManager

logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"))
log = logging.getLogger("xray-manager")

CONFIG_OPTIONS = {
    "cf1": ("ipv60", "config_CF1.json"),
    "cf2": ("ipv60", "config_CF2.json"),
    "g1": ("ipv6", "config_G1.json"),
    "g2": ("ipv6", "config_G2.json"),
}
DEFAULT_CONFIG = "cf1"


class Manager:
    def __init__(self) -> None:
        self.settings = self._load_settings()
        self.pools = PoolRepository()
        self.state = RuntimeState()
        credentials = self.settings.get("credentials", {})
        self.xray = XrayProcess(
            verify_user=os.getenv("XMAN_HTTP_USER") or str(credentials.get("http_user", "")),
            verify_password=os.getenv("XMAN_HTTP_PASSWORD") or str(credentials.get("http_password", "")),
        )
        self.geo = GeoManager()
        config_dir = Path(os.getenv("XMAN_SETTINGS", "/opt/xray-manager/config/settings.yaml")).parent
        self.config_paths = {
            "cf1": Path(os.getenv("XRAY_BASE_CONFIG_IPV60", str(config_dir / "config_CF1.json"))),
            "cf2": config_dir / "config_CF2.json",
            "g1": Path(os.getenv("XRAY_BASE_CONFIG_IPV6", str(config_dir / "config_G1.json"))),
            "g2": config_dir / "config_G2.json",
        }
        self._rotation_lock = threading.Lock()
        self.health_fail = 0

    @staticmethod
    def _load_settings() -> dict[str, Any]:
        path = Path(os.getenv("XMAN_SETTINGS", "/opt/xray-manager/config/settings.yaml"))
        if not path.exists():
            path = Path("/opt/xray-manager/config/settings.example.yaml")
        data = yaml.safe_load(path.read_text(encoding="utf-8")) if path.exists() else {}
        return data if isinstance(data, dict) else {}

    @staticmethod
    def wan_alive(address_family: int = socket.AF_INET6) -> bool:
        """Probe WAN reachability using the same IP family as the managed exit."""
        probes = {
            socket.AF_INET: ("1.1.1.1", "223.5.5.5"),
            socket.AF_INET6: ("2606:4700:4700::1111", "2001:4860:4860::8888"),
        }
        hosts = probes.get(address_family)
        if hosts is None:
            raise ValueError("address_family must be socket.AF_INET or socket.AF_INET6")
        for host in hosts:
            address = (host, 443, 0, 0) if address_family == socket.AF_INET6 else (host, 443)
            try:
                with socket.socket(address_family, socket.SOCK_STREAM) as conn:
                    conn.settimeout(2)
                    conn.connect(address)
                    return True
            except OSError:
                continue
        return False

    def bootstrap(self) -> bool:
        selected = self.state.get_selected_config() or DEFAULT_CONFIG
        family = CONFIG_OPTIONS[selected][0]
        try:
            if self.xray.start_existing():
                if not self.state.get_selected_config():
                    self.state.set_selected_config(selected)
                log.info("Restored last-known-good Xray config (%s)", selected)
                return True
        except Exception:
            log.exception("Could not restore previous Xray config")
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
            active = self.state.get()
            family, ip = active.get("active_family"), active.get("active_ip")
            if family in ("ipv60", "ipv6") and ip:
                # Two remote proxy failures with WAN reachable: report the active exit.
                self.pools.mark_result(family, ip, False)
        else:
            # A dead process is not itself evidence that the current exit IP is bad.
            try:
                if self.xray.start_existing():
                    return True
            except Exception:
                log.exception("Could not restart the last-known-good Xray config")

        selected = self.state.get_selected_config() or DEFAULT_CONFIG
        self.rotate(CONFIG_OPTIONS[selected][0], selected)
        return True

    @staticmethod
    def next_rotation_delay() -> float:
        # Preserve the audited Windows manager's 1–6 hour long-tail cadence.
        return min(max(random.lognormvariate(math.log(2.5 * 3600), 0.5),
                       3600), 6 * 3600)

    def list_configs(self) -> dict[str, Any]:
        selected = self.state.get_selected_config() or DEFAULT_CONFIG
        active = self.state.get()
        return {
            "selected": selected,
            "configs": [
                {"key": key, "family": family, "filename": filename,
                 "available": self.config_paths[key].is_file(),
                 "selected": key == selected,
                 "active": key == active.get("config_key")}
                for key, (family, filename) in CONFIG_OPTIONS.items()
            ],
        }

    def activate_config(self, config_key: str) -> dict[str, Any]:
        if config_key not in CONFIG_OPTIONS:
            raise ValueError("config must be one of cf1, cf2, g1, g2")
        family = CONFIG_OPTIONS[config_key][0]
        result = self.rotate(family, config_key)
        result["config"] = config_key
        return result

    def rotate(self, family: str, config_key: str | None = None) -> dict[str, Any]:
        if family not in ("ipv60", "ipv6"):
            raise ValueError("family must be ipv60 or ipv6")
        if config_key is None:
            selected = self.state.get_selected_config() or DEFAULT_CONFIG
            config_key = selected if CONFIG_OPTIONS[selected][0] == family else ("cf1" if family == "ipv60" else "g1")
        if config_key not in CONFIG_OPTIONS or CONFIG_OPTIONS[config_key][0] != family:
            raise ValueError("config does not match the requested IP pool family")
        if not self.geo.status()["ready"]:
            raise RuntimeError("GeoIP/GeoSite data is not ready; update Geo assets before activating Xray")
        if not self._rotation_lock.acquire(blocking=False):
            raise RuntimeError("rotation already in progress")
        try:
            candidates = self.pools.list_candidates(family)
            active = self.state.get()
            attempted: set[str] = {active["active_ip"]} if active.get("active_family") == family and active.get("active_ip") else set()
            last_error = "no eligible candidate"
            for _ in range(5):
                try:
                    candidate = choose_ip(candidates, attempted)
                except LookupError:
                    break
                ip = candidate["ip"]
                attempted.add(ip)
                try:
                    with socket.create_connection((ip, 443), timeout=2.5):
                        pass
                except OSError as exc:
                    last_error = f"TCP 443 precheck failed: {type(exc).__name__}"
                    if not self.wan_alive():
                        last_error = "WAN unavailable; candidate not penalized"
                        break
                    self.pools.mark_result(family, ip, False)
                    continue
                base_path = self.config_paths[config_key]
                if not base_path.is_file():
                    raise FileNotFoundError(f"Missing {config_key} VLESS/VMess template: {base_path}")
                base = json.loads(base_path.read_text(encoding="utf-8"))
                proxy = self.settings.get("proxy", {})
                auth = self.settings.get("credentials", {})
                required = ("http_user", "http_password")
                if any(not (os.getenv("XMAN_" + key.upper()) or str(auth.get(key, "")).strip())
                       or str(os.getenv("XMAN_" + key.upper()) or auth.get(key, "")).startswith("CHANGE_ME")
                       for key in required):
                    raise RuntimeError("Set unique HTTP proxy credentials; CHANGE_ME placeholders are rejected")
                def secret(key: str) -> str:
                    return os.getenv("XMAN_" + key.upper()) or str(auth[key])
                built = build_runtime_config(
                    base, ip, str(proxy.get("listen_host", "0.0.0.0")),
                    int(proxy.get("http_port", 7578)), int(proxy.get("socks5_port", 7579)),
                    secret("http_user"), secret("http_password"),
                )
                try:
                    self.xray.apply(built)
                except ProxyVerificationError:
                    if not self.wan_alive():
                        last_error = "WAN unavailable during proxy verification; candidate not penalized"
                        break
                    self.pools.mark_result(family, ip, False)
                    last_error = "proxy end-to-end verification failed"
                    continue
                self.state.set_active(family, ip, str(self.xray.config_path), config_key)
                self.pools.mark_result(family, ip, True)
                return {"ok": True, "family": family, "config": config_key, "ip": ip, "xray": self.xray.status()}
            raise RuntimeError(last_error)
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


async def rotation_scheduler() -> None:
    while True:
        if await asyncio.to_thread(manager.bootstrap):
            break
        await asyncio.sleep(random.uniform(120, 240))

    next_rotation = time.monotonic() + manager.next_rotation_delay()
    next_health = time.monotonic() + random.uniform(8 * 60, 20 * 60)
    while True:
        await asyncio.sleep(20)
        now = time.monotonic()
        if now >= next_health:
            try:
                await asyncio.to_thread(manager.health_check)
            except Exception:
                log.exception("Proxy health recovery failed")
            next_health = time.monotonic() + random.uniform(8 * 60, 20 * 60)
        if now >= next_rotation:
            selected = manager.state.get_selected_config() or DEFAULT_CONFIG
            family = CONFIG_OPTIONS[selected][0]
            try:
                await asyncio.to_thread(manager.rotate, family)
                next_rotation = time.monotonic() + manager.next_rotation_delay()
            except Exception:
                log.exception("Scheduled rotation failed; retrying after a short backoff")
                next_rotation = time.monotonic() + random.uniform(120, 300)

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


app = FastAPI(title="Xray Manager", version="0.2.0",
              description="NAS-hosted Xray runtime and IPv6 pool manager.", lifespan=lifespan)


@app.get("/", include_in_schema=False)
async def dashboard() -> FileResponse:
    return FileResponse(Path(__file__).parent / "web" / "index.html")


@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok", "service": "xray-manager"}


@app.get("/api/v1/status", dependencies=[Depends(require_token)])
async def status() -> dict[str, Any]:
    proxy = manager.settings.get("proxy", {})
    return {"active": manager.state.get(), "pools": manager.pools.counts(),
            "xray": manager.xray.status(), "geo": manager.geo.status(),
            "access": {"api_port": 7580,
                       "http_port": int(proxy.get("http_port", 7578)),
                       "socks5_port": int(proxy.get("socks5_port", 7579))}}


@app.get("/api/v1/configs", dependencies=[Depends(require_token)])
async def configs() -> dict[str, Any]:
    return manager.list_configs()


@app.post("/api/v1/configs/{config_key}/activate", dependencies=[Depends(require_token)])
async def activate_config(config_key: str) -> dict[str, Any]:
    try:
        return await asyncio.to_thread(manager.activate_config, config_key)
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
