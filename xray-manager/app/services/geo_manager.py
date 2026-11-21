from __future__ import annotations

import hashlib
import os
import shutil
import tempfile
import time
import urllib.request
from pathlib import Path
from typing import Any


class GeoManager:
    """Download and verify a matched GeoIP/GeoSite pair, then atomically switch current."""

    BASE_URL = "https://cdn.jsdelivr.net/gh/Loyalsoldier/v2ray-rules-dat@release/"

    def __init__(self, root: Path | None = None):
        self.root = Path(root or os.getenv("GEO_DIR", "/opt/xray-manager/geo"))
        self.releases = self.root / "releases"
        self.current = self.root / "current"

    @staticmethod
    def _download(url: str, timeout: int = 60) -> bytes:
        request = urllib.request.Request(url, headers={"User-Agent": "Xray-Manager/0.2"})
        with urllib.request.urlopen(request, timeout=timeout) as response:
            data = response.read()
        if not data:
            raise RuntimeError(f"empty download: {url}")
        return data

    def update(self) -> dict[str, Any]:
        self.releases.mkdir(parents=True, exist_ok=True)
        staging = Path(tempfile.mkdtemp(prefix=".staging-", dir=self.releases))
        previous = self.current.resolve().name if self.current.exists() else None
        hashes: dict[str, str] = {}
        try:
            for filename in ("geoip.dat", "geosite.dat"):
                data = self._download(self.BASE_URL + filename)
                checksum_text = self._download(self.BASE_URL + filename + ".sha256sum", timeout=30).decode("ascii", "strict")
                expected = checksum_text.strip().split()[0].lower()
                actual = hashlib.sha256(data).hexdigest()
                if len(data) < 1_000_000 or len(expected) != 64 or actual != expected:
                    raise RuntimeError(f"{filename}: size or SHA256 verification failed")
                (staging / filename).write_bytes(data)
                hashes[filename] = actual

            release_name = time.strftime("release-%Y%m%d-%H%M%S") + "-" + hashes["geoip.dat"][:8]
            release = self.releases / release_name
            os.replace(staging, release)

            # Replace a symlink, not the two data files independently: Xray sees
            # either the old matched pair or the new matched pair, never a mixture.
            link_tmp = self.root / ".current.tmp"
            try:
                link_tmp.unlink(missing_ok=True)
                link_tmp.symlink_to(Path("releases") / release_name, target_is_directory=True)
                os.replace(link_tmp, self.current)
            finally:
                link_tmp.unlink(missing_ok=True)

            old_releases = sorted(
                (p for p in self.releases.iterdir() if p.is_dir() and p.name.startswith("release-")),
                key=lambda p: p.stat().st_mtime, reverse=True,
            )
            for obsolete in old_releases[2:]:
                if obsolete != release:
                    shutil.rmtree(obsolete, ignore_errors=True)
            return {"ok": True, "release": release_name, "previous": previous, "sha256": hashes}
        finally:
            if staging.exists():
                shutil.rmtree(staging, ignore_errors=True)

    def activate(self, release_name: str) -> None:
        release = (self.releases / release_name).resolve()
        if release.parent != self.releases.resolve() or not all((release / name).is_file()
                for name in ("geoip.dat", "geosite.dat")):
            raise ValueError("invalid or incomplete Geo release")
        link_tmp = self.root / ".current.tmp"
        try:
            link_tmp.unlink(missing_ok=True)
            link_tmp.symlink_to(Path("releases") / release_name, target_is_directory=True)
            os.replace(link_tmp, self.current)
        finally:
            link_tmp.unlink(missing_ok=True)

    def status(self) -> dict[str, Any]:
        target = self.current.resolve() if self.current.exists() else None
        if target is None or not target.is_dir():
            return {"ready": False, "current": None}
        files = {}
        for name in ("geoip.dat", "geosite.dat"):
            path = target / name
            files[name] = {"exists": path.is_file(), "size": path.stat().st_size if path.is_file() else 0}
        return {"ready": all(item["exists"] and item["size"] >= 1_000_000 for item in files.values()),
                "current": target.name, "files": files}
