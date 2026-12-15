from __future__ import annotations

import json
import base64
import os
import shutil
import socket
import ssl
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import Any


class ProxyVerificationError(RuntimeError):
    pass


class ProbeVerificationError(ProxyVerificationError):
    """The first-node-only probe failed; the original runtime was restored."""
    pass


class XrayRollbackError(RuntimeError):
    """Raised when the previous Xray config cannot be restored and verified."""


class FullActivationError(RuntimeError):
    """The first-node probe passed, but the complete config could not be activated."""


class LocalProxyError(RuntimeError):
    pass


class XrayProcess:
    """Single-process supervisor with config validation, proxy verification and rollback."""

    def __init__(self, binary: str | None = None, runtime_dir: Path | None = None,
                 verify_user: str | None = None, verify_password: str | None = None):
        self.binary = binary or os.getenv("XRAY_BIN", "/usr/local/bin/xray")
        self.runtime_dir = Path(runtime_dir or os.getenv("XMAN_RUNTIME_DIR", "/opt/xray-manager/runtime"))
        self.config_path = self.runtime_dir / "config.json"
        self.log_path = self.runtime_dir / "xray.log"
        # Verification endpoint is derived from the committed Xray config so it
        # cannot drift from proxy.listen_host/http_port in settings.yaml.
        self.verify_host = "127.0.0.1"
        self.verify_port = 7578
        self.verify_user = verify_user if verify_user is not None else os.getenv("XMAN_VERIFY_USER", "")
        self.verify_password = verify_password if verify_password is not None else os.getenv("XMAN_VERIFY_PASSWORD", "")
        self.process: subprocess.Popen | None = None
        self._log_handle = None
        self._lock = threading.RLock()

    def _run_test(self, candidate: Path) -> None:
        if not Path(self.binary).is_file():
            raise FileNotFoundError(f"Xray binary not found: {self.binary}")
        result = subprocess.run(
            [self.binary, "run", "-test", "-format", "json", "-config", str(candidate)],
            capture_output=True, text=True, timeout=12, check=False,
        )
        if result.returncode:
            raise RuntimeError((result.stderr or result.stdout or "Xray config test failed")[-3000:])

    def _stop(self) -> None:
        proc, self.process = self.process, None
        if proc and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=2)
        if self._log_handle is not None:
            try:
                self._log_handle.flush()
                self._log_handle.close()
            finally:
                self._log_handle = None

    def _start(self) -> None:
        self._configure_verify_endpoint()
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        if self.log_path.is_file() and self.log_path.stat().st_size > 10 * 1024 * 1024:
            rotated = self.log_path.with_suffix(".log.1")
            rotated.unlink(missing_ok=True)
            os.replace(self.log_path, rotated)
        self._log_handle = self.log_path.open("ab", buffering=0)
        try:
            self.process = subprocess.Popen(
                [self.binary, "run", "-format", "json", "-config", str(self.config_path)],
                cwd=str(self.runtime_dir),
                stdout=self._log_handle, stderr=subprocess.STDOUT,
            )
        except Exception:
            self._log_handle.close()
            self._log_handle = None
            raise
        deadline = time.monotonic() + 12.0
        while time.monotonic() < deadline:
            if self.process.poll() is not None:
                code = self.process.returncode
                self.process = None
                raise RuntimeError(
                    f"Xray exited during startup (code={code}); inspect {self.log_path}"
                )
            try:
                with socket.create_connection((self.verify_host, self.verify_port), timeout=0.3):
                    return
            except OSError:
                time.sleep(0.1)
        proc = self.process
        pid = proc.pid if proc is not None and proc.poll() is None else None
        raise LocalProxyError(
            f"Xray process did not open HTTP inbound "
            f"{self.verify_host}:{self.verify_port} within 12 seconds "
            f"(pid={pid}); inspect {self.log_path}"
        )

    def _configure_verify_endpoint(self) -> None:
        """Read the actual HTTP inbound endpoint from the active Xray config."""
        try:
            config = json.loads(self.config_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise RuntimeError(f"cannot read Xray config for proxy verification: {exc}") from exc
        inbounds = config.get("inbounds", [])
        inbound = next(
            (item for item in inbounds if isinstance(item, dict) and item.get("tag") == "xman-http"),
            None,
        )
        if inbound is None:
            inbound = next(
                (item for item in inbounds if isinstance(item, dict) and item.get("protocol") == "http"),
                None,
            )
        if inbound is None:
            raise RuntimeError("Xray config has no HTTP proxy inbound to verify")
        host = inbound.get("listen", "127.0.0.1")
        port = inbound.get("port")
        if not isinstance(host, str) or not host or not isinstance(port, int) or not 1 <= port <= 65535:
            raise RuntimeError("Xray HTTP proxy inbound has an invalid listen address or port")
        # Wildcard bind addresses are not connectable destinations.
        self.verify_host = {"0.0.0.0": "127.0.0.1", "::": "::1"}.get(host, host)
        self.verify_port = port

    def _verify_proxy(self, host: str | None = None, port: int | None = None) -> bool:
        """Verify real proxied TLS/HTTP through the authenticated HTTP inbound."""
        verify_host = host or self.verify_host
        verify_port = port or self.verify_port
        try:
            with socket.create_connection((verify_host, verify_port), timeout=2):
                pass
        except OSError as exc:
            raise LocalProxyError("Xray HTTP proxy inbound is not listening locally") from exc
        for host in ("www.gstatic.com", "www.google.com"):
            try:
                with socket.create_connection((verify_host, verify_port), timeout=2.5) as raw:
                    raw.settimeout(2.5)
                    auth_header = ""
                    if self.verify_user or self.verify_password:
                        token = base64.b64encode((self.verify_user + ":" + self.verify_password).encode("utf-8")).decode("ascii")
                        auth_header = "Proxy-Authorization: Basic " + token + "\r\n"
                    request = (
                        f"CONNECT {host}:443 HTTP/1.1\r\n"
                        f"Host: {host}:443\r\n{auth_header}"
                        f"Proxy-Connection: Keep-Alive\r\n\r\n"
                    )
                    raw.sendall(request.encode("ascii"))
                    response = bytearray()
                    response_deadline = time.monotonic() + 2.5
                    while b"\r\n\r\n" not in response and len(response) < 8192:
                        remaining = response_deadline - time.monotonic()
                        if remaining <= 0:
                            raise TimeoutError("proxy CONNECT response timed out")
                        raw.settimeout(remaining)
                        chunk = raw.recv(1024)
                        if not chunk:
                            break
                        response.extend(chunk)
                    first_line = bytes(response).split(b"\r\n", 1)[0]
                    if b" 407 " in first_line:
                        raise LocalProxyError("Xray HTTP proxy rejected the configured verification credentials")
                    if b" 200 " not in first_line:
                        continue
                    raw.settimeout(2.5)
                    with ssl.create_default_context().wrap_socket(raw, server_hostname=host) as tls:
                        tls.sendall(
                            f"GET /generate_204 HTTP/1.1\r\nHost: {host}\r\nConnection: close\r\n\r\n".encode("ascii")
                        )
                        status_line = tls.recv(256).split(b"\r\n", 1)[0]
                        if b" 200 " in status_line or b" 204 " in status_line:
                            return True
            except (OSError, ssl.SSLError, TimeoutError):
                continue
        return False

    def _verify_candidate_in_parallel(self, candidate: Path, *, verify_proxy: bool = True) -> None:
        """Run a candidate beside the live Xray using an isolated temporary HTTP inbound.

        The active process and its listening ports are never touched during this
        preflight. Only the XMan HTTP inbound is retained so user-defined
        inbounds cannot collide with the currently active process.
        """
        self.runtime_dir.mkdir(parents=True, exist_ok=True)
        config = json.loads(candidate.read_text(encoding="utf-8"))
        inbounds = config.get("inbounds", [])
        http_inbound = next(
            (item for item in inbounds
             if isinstance(item, dict) and item.get("tag") == "xman-http"),
            None,
        )
        if http_inbound is None:
            http_inbound = next(
                (item for item in inbounds
                 if isinstance(item, dict) and item.get("protocol") == "http"),
                None,
            )
        if http_inbound is None:
            raise RuntimeError("candidate config has no HTTP proxy inbound for preflight")

        # Reserve an unused loopback port, then let the temporary Xray own it.
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as reservation:
            reservation.bind(("127.0.0.1", 0))
            temporary_port = int(reservation.getsockname()[1])

        http_inbound = dict(http_inbound)
        http_inbound["listen"] = "127.0.0.1"
        http_inbound["port"] = temporary_port
        config["inbounds"] = [http_inbound]
        # The management API may refer to a separate inbound which is
        # intentionally excluded from this isolated proxy-only preflight.
        config.pop("api", None)

        fd, config_name = tempfile.mkstemp(
            prefix="xray-preflight-", suffix=".json", dir=self.runtime_dir
        )
        os.close(fd)
        temporary_config = Path(config_name)
        log_fd, log_name = tempfile.mkstemp(
            prefix="xray-preflight-", suffix=".log", dir=self.runtime_dir
        )
        os.close(log_fd)
        temporary_log = Path(log_name)
        log_config = config.get("log")
        if isinstance(log_config, dict):
            log_config = dict(log_config)
            for field in ("access", "error"):
                current_path = log_config.get(field)
                if isinstance(current_path, str) and current_path not in ("", "none"):
                    log_config[field] = str(temporary_log.with_suffix(f".{field}.log"))
            config["log"] = log_config
        process = None
        log_handle = None
        verified = False
        try:
            temporary_config.write_text(
                json.dumps(config, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            self._run_test(temporary_config)
            log_handle = temporary_log.open("ab", buffering=0)
            process = subprocess.Popen(
                [self.binary, "run", "-format", "json", "-config", str(temporary_config)],
                cwd=str(self.runtime_dir),
                stdout=log_handle,
                stderr=subprocess.STDOUT,
            )
            deadline = time.monotonic() + 12.0
            while time.monotonic() < deadline:
                if process.poll() is not None:
                    raise LocalProxyError(
                        f"candidate Xray exited during isolated preflight "
                        f"(code={process.returncode}); inspect {temporary_log}"
                    )
                try:
                    with socket.create_connection(("127.0.0.1", temporary_port), timeout=0.25):
                        break
                except OSError:
                    time.sleep(0.1)
            else:
                raise LocalProxyError(
                    f"candidate Xray did not open temporary HTTP inbound "
                    f"127.0.0.1:{temporary_port} within 12 seconds; inspect {temporary_log}"
                )

            if verify_proxy and not self._verify_proxy("127.0.0.1", temporary_port):
                raise ProxyVerificationError(
                    f"candidate end-to-end proxy verification failed; inspect {temporary_log}"
                )
            # In TCP/443-only mode, syntax, process startup and local inbound
            # are still verified; no outbound proxy request is sent.
            verified = True
        finally:
            if process is not None and process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=2)
            if log_handle is not None:
                log_handle.flush()
                log_handle.close()
            temporary_config.unlink(missing_ok=True)
            if verified:
                temporary_log.unlink(missing_ok=True)

    def start_existing(self) -> bool:
        """Restore the last committed runtime config after a container restart."""
        with self._lock:
            if not self.config_path.is_file():
                return False
            self._run_test(self.config_path)
            if self.process is not None and self.process.poll() is None:
                return self._verify_proxy()
            try:
                self._start()
                if not self._verify_proxy():
                    self._stop()
                    return False
                return True
            except Exception:
                self._stop()
                raise

    def restart_existing(self) -> bool:
        """Force-restart the saved config after a local listener/process fault."""
        with self._lock:
            if not self.config_path.is_file():
                return False
            self._run_test(self.config_path)
            self._stop()
            try:
                self._start()
                if not self._verify_proxy():
                    raise RuntimeError("Xray proxy verification failed after restart")
                return True
            except Exception:
                self._stop()
                raise

    def _write_config(self, content: bytes) -> None:
        """Atomically replace the committed runtime config."""
        self.runtime_dir.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix="xray-commit-", suffix=".json", dir=self.runtime_dir)
        os.close(fd)
        temporary = Path(tmp_name)
        try:
            temporary.write_bytes(content)
            os.replace(temporary, self.config_path)
        finally:
            temporary.unlink(missing_ok=True)

    def _run_test_from_bytes(self, content: bytes) -> None:
        self.runtime_dir.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix="xray-test-", suffix=".json", dir=self.runtime_dir)
        os.close(fd)
        temporary = Path(tmp_name)
        try:
            temporary.write_bytes(content)
            self._run_test(temporary)
        finally:
            temporary.unlink(missing_ok=True)

    def _prepare_candidate(self, config: dict[str, Any]) -> Path:
        self.runtime_dir.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix="xray-candidate-", suffix=".json", dir=self.runtime_dir)
        os.close(fd)
        candidate = Path(tmp_name)
        try:
            candidate.write_text(json.dumps(config, ensure_ascii=False, indent=2), encoding="utf-8")
            self._run_test(candidate)
            return candidate
        except Exception:
            candidate.unlink(missing_ok=True)
            raise

    def _activate_candidate(self, candidate: Path, *, verify_proxy: bool = True) -> None:
        """Replace the runtime; optionally skip outbound proxy end-to-end verification."""
        self._stop()
        os.replace(candidate, self.config_path)
        self._start()
        if verify_proxy and not self._verify_proxy():
            raise ProxyVerificationError("Xray started but proxy end-to-end verification failed")

    def _restore_snapshot(self, previous: bytes | None, *, verify_proxy: bool = True) -> None:
        """Restore the previous runtime; optionally skip proxy end-to-end verification."""
        self._stop()
        if previous is None:
            self.config_path.unlink(missing_ok=True)
            return
        try:
            self._run_test_from_bytes(previous)
            self._write_config(previous)
            self._start()
            if verify_proxy and not self._verify_proxy():
                raise ProxyVerificationError("previous Xray config failed end-to-end verification")
        except Exception as exc:
            proc = self.process
            pid = proc.pid if proc is not None else None
            exit_code = proc.poll() if proc is not None else None
            try:
                with socket.create_connection((self.verify_host, self.verify_port), timeout=0.2):
                    listener = "reachable"
            except OSError:
                listener = "unreachable"
            self._stop()
            raise XrayRollbackError(
                f"could not restore original runtime config "
                f"(pid={pid}, exit_code={exit_code}, "
                f"listener={self.verify_host}:{self.verify_port} {listener}, "
                f"log={self.log_path}): {exc}"
            ) from exc

    def apply(self, config: dict[str, Any]) -> None:
        """Apply one config as a transaction with exactly one rollback attempt."""
        with self._lock:
            previous = self.config_path.read_bytes() if self.config_path.is_file() else None
            candidate = self._prepare_candidate(config)
            try:
                self._activate_candidate(candidate)
            except Exception as activation_error:
                self._stop()
                try:
                    self._restore_snapshot(previous)
                except XrayRollbackError as rollback_error:
                    raise XrayRollbackError(
                        f"config activation failed ({activation_error}); "
                        f"single rollback attempt failed ({rollback_error})"
                    ) from rollback_error
                raise
            finally:
                candidate.unlink(missing_ok=True)

    def apply_tcp443_only(self, config: dict[str, Any]) -> None:
        """Activate without outbound proxy checks after external TCP/443 selection."""
        with self._lock:
            previous = self.config_path.read_bytes() if self.config_path.is_file() else None
            candidate = self._prepare_candidate(config)
            try:
                # Keep current runtime alive while the full candidate is syntax
                # tested, started in isolation, and its local inbound is checked.
                self._verify_candidate_in_parallel(candidate, verify_proxy=False)
                try:
                    self._activate_candidate(candidate, verify_proxy=False)
                except Exception as activation_error:
                    self._stop()
                    try:
                        self._restore_snapshot(previous, verify_proxy=False)
                    except XrayRollbackError as rollback_error:
                        raise XrayRollbackError(
                            f"TCP/443-only cutover failed ({activation_error}); "
                            f"single rollback attempt failed ({rollback_error})"
                        ) from rollback_error
                    raise RuntimeError(
                        f"TCP/443-only cutover failed; previous runtime restored: {activation_error}"
                    ) from activation_error
            finally:
                candidate.unlink(missing_ok=True)

    def apply_probe_then_full(self, probe: dict[str, Any], full: dict[str, Any]) -> None:
        """Preflight probe and full configs beside the live process, then cut over once."""
        with self._lock:
            previous = self.config_path.read_bytes() if self.config_path.is_file() else None
            probe_candidate = self._prepare_candidate(probe)
            try:
                full_candidate = self._prepare_candidate(full)
            except Exception:
                probe_candidate.unlink(missing_ok=True)
                raise

            try:
                # Both candidate processes use a temporary loopback HTTP port.
                # The current runtime stays alive and keeps serving connections.
                try:
                    self._verify_candidate_in_parallel(probe_candidate)
                except ProxyVerificationError as exc:
                    raise ProbeVerificationError(str(exc)) from exc

                try:
                    self._verify_candidate_in_parallel(full_candidate)
                except ProxyVerificationError as exc:
                    raise FullActivationError(
                        f"first-node probe passed but full config preflight failed: {exc}"
                    ) from exc

                # Only after both preflights pass do we interrupt the old
                # process and replace it with the already-tested full config.
                try:
                    self._activate_candidate(full_candidate)
                except Exception as activation_error:
                    self._stop()
                    try:
                        self._restore_snapshot(previous)
                    except XrayRollbackError as rollback_error:
                        raise XrayRollbackError(
                            f"preflight passed but final activation failed ({activation_error}); "
                            f"single rollback attempt failed ({rollback_error})"
                        ) from rollback_error
                    raise FullActivationError(
                        f"preflight passed but final config cutover failed: {activation_error}"
                    ) from activation_error
            finally:
                probe_candidate.unlink(missing_ok=True)
                full_candidate.unlink(missing_ok=True)

    def verify(self) -> bool:
        with self._lock:
            return self.process is not None and self.process.poll() is None and self._verify_proxy()

    def status(self) -> dict[str, Any]:
        proc = self.process
        return {
            "configured": self.config_path.is_file(),
            "running": proc is not None and proc.poll() is None,
            "pid": proc.pid if proc is not None and proc.poll() is None else None,
            "binary": self.binary,
            "log_file": str(self.log_path),
        }

    def stop(self) -> None:
        with self._lock:
            self._stop()
