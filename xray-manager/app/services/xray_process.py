from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import Any


class XrayProcess:
    """Single-process supervisor with config validation and rollback."""

    def __init__(self, binary: str | None = None, runtime_dir: Path | None = None):
        self.binary = binary or os.getenv("XRAY_BIN", "/usr/local/bin/xray")
        self.runtime_dir = Path(runtime_dir or os.getenv("XMAN_RUNTIME_DIR", "/opt/xray-manager/runtime"))
        self.config_path = self.runtime_dir / "config.json"
        self.process: subprocess.Popen | None = None
        self._lock = threading.RLock()

    def _run_test(self, candidate: Path) -> None:
        if not Path(self.binary).is_file():
            raise FileNotFoundError(f"Xray binary not found: {self.binary}")
        result = subprocess.run(
            [self.binary, "run", "-test", "-config", str(candidate)],
            capture_output=True, text=True, timeout=30, check=False,
        )
        if result.returncode:
            raise RuntimeError((result.stderr or result.stdout or "Xray config test failed")[-3000:])

    def _stop(self) -> None:
        proc, self.process = self.process, None
        if proc and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)

    def _start(self) -> None:
        self.process = subprocess.Popen(
            [self.binary, "run", "-config", str(self.config_path)],
            cwd=str(self.runtime_dir),
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        time.sleep(1)
        if self.process.poll() is not None:
            code = self.process.returncode
            self.process = None
            raise RuntimeError(f"Xray exited during startup (code={code})")

    def apply(self, config: dict[str, Any]) -> None:
        with self._lock:
            self.runtime_dir.mkdir(parents=True, exist_ok=True)
            fd, tmp_name = tempfile.mkstemp(prefix="xray-candidate-", suffix=".json", dir=self.runtime_dir)
            os.close(fd)
            candidate = Path(tmp_name)
            backup = self.runtime_dir / "config.previous.json"
            had_previous = self.config_path.is_file()
            try:
                candidate.write_text(json.dumps(config, ensure_ascii=False, indent=2), encoding="utf-8")
                self._run_test(candidate)
                if had_previous:
                    shutil.copy2(self.config_path, backup)
                self._stop()
                os.replace(candidate, self.config_path)
                try:
                    self._start()
                except Exception:
                    self._stop()
                    if had_previous and backup.is_file():
                        shutil.copy2(backup, self.config_path)
                        self._start()
                    else:
                        self.config_path.unlink(missing_ok=True)
                    raise
            finally:
                candidate.unlink(missing_ok=True)

    def status(self) -> dict[str, Any]:
        proc = self.process
        return {
            "configured": self.config_path.is_file(),
            "running": proc is not None and proc.poll() is None,
            "pid": proc.pid if proc is not None and proc.poll() is None else None,
            "binary": self.binary,
        }

    def stop(self) -> None:
        with self._lock:
            self._stop()
