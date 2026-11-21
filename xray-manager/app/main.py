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
from fastapi.responses import FileResponse, PlainTextResponse

from .core.pool import PoolRepository
from .core.runtime_state import RuntimeState
from .core.selector import choose_ip
from .proxy.pac import PacBuilder
from .proxy.config_builder import build_runtime_config
from .services.xray_process import LocalProxyError, ProxyVerificationError, XrayProcess
from .services.geo_manager import GeoManager

logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"))
log = logging.getLogger("xray-manager")


class Manager:
    def __init__(self) -> None:
        self.settings = self._load_settings()
        self.pools = PoolRepository()
        self.state = RuntimeState()
        self.xray = XrayProcess()
        self.geo = GeoManager()
        self.base_config_paths = {
            "ipv60": Path(os.getenv("XRAY_BASE_CONFIG_IPV60", "/opt/xray-manager/config/base-outbound-ipv60.json")),
            "ipv6": Path(os.getenv("XRAY_BASE_CONFIG_IPV6", "/opt/xray-manager/config/base-outbound-ipv6.json")),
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
    def wan_alive() -> bool:
        # A WAN failure must never be reported as an exit-IP quality failure.
        for host in ("1.1.1.1", "223.5.5.5"):
            try:
                with socket.create_connection((host, 443), timeout=2):
                    return True
            except OSError:
                continue
        return False

    def bootstrap(self) -> bool:
        active = self.state.get()
        family = active.get("active_family") or os.getenv("XMAN_DEFAULT_FAMILY", "ipv60")
        try:
            if self.xray.start_existing():
                log.info("Restored last-known-good Xray config")
                return True
        except Exception:
            log.exception("Could not restore previous Xray config")
        if not self.wan_alive():
            log.warning("WAN unavailable during bootstrap; preserving prior state without blaming an IP")
            return False
        try:
            self.rotate(family)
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
            log.exception("Xray local PAC inbound is unavailable")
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

        active = self.state.get()
        family = active.get("active_family") or os.getenv("XMAN_DEFAULT_FAMILY", "ipv60")
        self.rotate(family)
        return True

    @staticmethod
    def next_rotation_delay() -> float:
        # Preserve the audited Windows manager's 1–6 hour long-tail cadence.
        return min(max(random.lognormvariate(math.log(2.5 * 3600), 0.5),
                       3600), 6 * 3600)

    def update_geo(self) -> dict[str, Any]:
        result = self.geo.update()
        if self.xray.config_path.is_file():
            try:
                self.xray.reload_existing()
            except Exception:
                previous = result.get("previous")
                if previous:
                    try:
                        self.geo.activate(previous)
                        self.xray.start_existing()
                    except Exception:
                        log.exception("Geo rollback or Xray restore failed")
                raise
        return result

    def rotate(self, family: str) -> dict[str, Any]:
        if family not in ("ipv60", "ipv6"):
            raise ValueError("family must be ipv60 or ipv6")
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
                base_path = self.base_config_paths[family]
                if not base_path.is_file():
                    raise FileNotFoundError(f"Missing {family} VLESS/VMess template: {base_path}")
                base = json.loads(base_path.read_text(encoding="utf-8"))
                proxy = self.settings.get("proxy", {})
                auth = self.settings.get("credentials", {})
                required = ("http_user", "http_password", "socks_user", "socks_password")
                if any(not (os.getenv("XMAN_" + key.upper()) or str(auth.get(key, "")).strip())
                       or str(os.getenv("XMAN_" + key.upper()) or auth.get(key, "")).startswith("CHANGE_ME")
                       for key in required):
                    raise RuntimeError("Set unique HTTP and SOCKS5 credentials; CHANGE_ME placeholders are rejected")
                def secret(key: str) -> str:
                    return os.getenv("XMAN_" + key.upper()) or str(auth[key])
                built = build_runtime_config(
                    base, ip, str(proxy.get("listen_host", "0.0.0.0")),
                    int(proxy.get("http_port", 7890)), int(proxy.get("socks5_port", 7891)),
                    int(proxy.get("pac_http_port", 7892)),
                    secret("http_user"), secret("http_password"),
                    secret("socks_user"), secret("socks_password"),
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
                self.state.set_active(family, ip, str(self.xray.config_path))
                self.pools.mark_result(family, ip, True)
                return {"ok": True, "family": family, "ip": ip, "xray": self.xray.status()}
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
            state = manager.state.get()
            family = state.get("active_family") or os.getenv("XMAN_DEFAULT_FAMILY", "ipv60")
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
            "access": {"http_port": int(proxy.get("http_port", 7890)),
                       "socks5_port": int(proxy.get("socks5_port", 7891)),
                       "pac_http_port": int(proxy.get("pac_http_port", 7892)), "pac_path": "/pac"}}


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
        return manager.rotate(family)
    except (ValueError, LookupError, FileNotFoundError, RuntimeError, OSError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.post("/api/v1/geo/update", dependencies=[Depends(require_token)])
async def update_geo() -> dict[str, Any]:
    try:
        return await asyncio.to_thread(manager.update_geo)
    except Exception as exc:
        log.exception("Geo asset update failed")
        raise HTTPException(status_code=502, detail=f"Geo update failed: {type(exc).__name__}") from exc


@app.get("/pac", response_class=PlainTextResponse)
async def pac() -> str:
    proxy = manager.settings.get("proxy", {})
    return PacBuilder(Path(os.getenv("GEO_DIR", "/opt/xray-manager/geo")),
                      os.getenv("NAS_LAN_HOST", "192.168.2.222"),
                      int(proxy.get("pac_http_port", 7892))).render()
