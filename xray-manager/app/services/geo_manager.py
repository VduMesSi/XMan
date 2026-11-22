from __future__ import annotations

import os
from pathlib import Path
from typing import Any


class GeoManager:
    """Inspect locally provisioned GeoIP/GeoSite files; never downloads or updates them."""

    def __init__(self, root: Path | None = None):
        self.root = Path(root or os.getenv("GEO_DIR", "/opt/xray-manager/geo"))
        self.releases = self.root / "releases"
        self.current = self.root / "current"

    def status(self) -> dict[str, Any]:
        target = self.current.resolve() if self.current.exists() else None
        if target is None or not target.is_dir():
            return {"ready": False, "current": None}
        files: dict[str, dict[str, Any]] = {}
        for name in ("geoip.dat", "geosite.dat"):
            path = target / name
            exists = path.is_file()
            files[name] = {
                "exists": exists,
                "size": path.stat().st_size if exists else 0,
            }
        return {
            "ready": all(item["exists"] and item["size"] >= 1_000_000 for item in files.values()),
            "current": target.name,
            "files": files,
        }
