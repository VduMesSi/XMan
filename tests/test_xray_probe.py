from __future__ import annotations

import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import call, patch

from app.services.xray_process import (
    FullActivationError,
    LocalProxyError,
    ProbeVerificationError,
    ProxyVerificationError,
    XrayProcess,
)


class ProbeThenFullTests(unittest.TestCase):
    def _process(self, directory: str) -> XrayProcess:
        process = XrayProcess.__new__(XrayProcess)
        process._lock = threading.RLock()
        process.runtime_dir = Path(directory)
        process.config_path = Path(directory) / "config.json"
        return process

    def test_http_407_is_a_local_auth_error_not_a_probe_failure(self):
        class LocalSocket:
            def __enter__(self): return self
            def __exit__(self, *args): return False

        class ProxySocket(LocalSocket):
            def settimeout(self, timeout): pass
            def sendall(self, data): pass
            def recv(self, size):
                return b"HTTP/1.1 407 Proxy Authentication Required\\r\\n\\r\\n"

        process = XrayProcess.__new__(XrayProcess)
        process.verify_host = "127.0.0.1"
        process.verify_port = 7578
        process.verify_user = "user"
        process.verify_password = "password"
        with patch("app.services.xray_process.socket.create_connection",
                   side_effect=[LocalSocket(), ProxySocket()]):
            with self.assertRaises(LocalProxyError):
                process._verify_proxy()

    def test_success_activates_probe_then_full_without_rollback(self):
        with tempfile.TemporaryDirectory() as directory:
            process = self._process(directory)
            process.config_path.write_text('{"old": true}', encoding="utf-8")
            probe_candidate = Path(directory) / "probe.json"
            full_candidate = Path(directory) / "full.json"
            with patch.object(process, "_prepare_candidate",
                              side_effect=[probe_candidate, full_candidate]) as prepare, \
                 patch.object(process, "_activate_candidate") as activate, \
                 patch.object(process, "_restore_snapshot") as restore:
                process.apply_probe_then_full({"probe": True}, {"full": True})
            self.assertEqual(prepare.call_args_list, [
                call({"probe": True}), call({"full": True})
            ])
            self.assertEqual(activate.call_args_list, [
                call(probe_candidate), call(full_candidate)
            ])
            restore.assert_not_called()

    def test_probe_end_to_end_failure_is_typed_and_rolls_back_once(self):
        with tempfile.TemporaryDirectory() as directory:
            process = self._process(directory)
            original = b'{"old": true}'
            process.config_path.write_bytes(original)
            candidates = [Path(directory) / "probe.json", Path(directory) / "full.json"]
            with patch.object(process, "_prepare_candidate", side_effect=candidates), \
                 patch.object(process, "_activate_candidate",
                              side_effect=ProxyVerificationError("probe failed")), \
                 patch.object(process, "_stop"), \
                 patch.object(process, "_restore_snapshot") as restore:
                with self.assertRaises(ProbeVerificationError):
                    process.apply_probe_then_full({"probe": True}, {"full": True})
            restore.assert_called_once_with(original)

    def test_local_listener_failure_is_not_misclassified_as_bad_candidate_ip(self):
        with tempfile.TemporaryDirectory() as directory:
            process = self._process(directory)
            original = b'{"old": true}'
            process.config_path.write_bytes(original)
            candidates = [Path(directory) / "probe.json", Path(directory) / "full.json"]
            with patch.object(process, "_prepare_candidate", side_effect=candidates), \
                 patch.object(process, "_activate_candidate",
                              side_effect=LocalProxyError("HTTP inbound did not start")), \
                 patch.object(process, "_stop"), \
                 patch.object(process, "_restore_snapshot") as restore:
                with self.assertRaises(LocalProxyError):
                    process.apply_probe_then_full({"probe": True}, {"full": True})
            restore.assert_called_once_with(original)

    def test_full_activation_failure_rolls_back_original_once(self):
        with tempfile.TemporaryDirectory() as directory:
            process = self._process(directory)
            original = b'{"old": true}'
            process.config_path.write_bytes(original)
            candidates = [Path(directory) / "probe.json", Path(directory) / "full.json"]
            with patch.object(process, "_prepare_candidate", side_effect=candidates), \
                 patch.object(process, "_activate_candidate",
                              side_effect=[None, RuntimeError("full config failed")]), \
                 patch.object(process, "_stop"), \
                 patch.object(process, "_restore_snapshot") as restore:
                with self.assertRaisesRegex(FullActivationError, "full config failed"):
                    process.apply_probe_then_full({"probe": True}, {"full": True})
            restore.assert_called_once_with(original)


if __name__ == "__main__":
    unittest.main()
