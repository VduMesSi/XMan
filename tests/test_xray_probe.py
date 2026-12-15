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
                return b"HTTP/1.1 407 Proxy Authentication Required\r\n\r\n"

        process = XrayProcess.__new__(XrayProcess)
        process.verify_host = "127.0.0.1"
        process.verify_port = 7578
        process.verify_user = "user"
        process.verify_password = "password"
        with patch("app.services.xray_process.socket.create_connection",
                   side_effect=[LocalSocket(), ProxySocket()]):
            with self.assertRaises(LocalProxyError):
                process._verify_proxy()

    def test_tcp443_only_activation_skips_proxy_e2e_and_uses_local_preflight(self):
        with tempfile.TemporaryDirectory() as directory:
            process = self._process(directory)
            candidate = Path(directory) / "candidate.json"
            with patch.object(process, "_prepare_candidate", return_value=candidate), \
                 patch.object(process, "_verify_candidate_in_parallel") as preflight, \
                 patch.object(process, "_activate_candidate") as activate:
                process.apply_tcp443_only({"full": True})
            preflight.assert_called_once_with(candidate, verify_proxy=False)
            activate.assert_called_once_with(candidate, verify_proxy=False)

    def test_tcp443_only_preflight_failure_keeps_live_config_and_skips_cutover(self):
        with tempfile.TemporaryDirectory() as directory:
            process = self._process(directory)
            original = b'{"old": true}'
            process.config_path.write_bytes(original)
            candidate = Path(directory) / "candidate.json"
            with patch.object(process, "_prepare_candidate", return_value=candidate), \
                 patch.object(process, "_verify_candidate_in_parallel",
                              side_effect=LocalProxyError("candidate local inbound failed")), \
                 patch.object(process, "_activate_candidate") as activate, \
                 patch.object(process, "_restore_snapshot") as restore:
                with self.assertRaisesRegex(LocalProxyError, "candidate local inbound failed"):
                    process.apply_tcp443_only({"full": True})
            self.assertEqual(process.config_path.read_bytes(), original)
            activate.assert_not_called()
            restore.assert_not_called()

    def test_candidates_are_preflighted_before_the_live_process_is_replaced(self):
        with tempfile.TemporaryDirectory() as directory:
            process = self._process(directory)
            process.config_path.write_text('{"old": true}', encoding="utf-8")
            probe_candidate = Path(directory) / "probe.json"
            full_candidate = Path(directory) / "full.json"
            events = []
            with patch.object(process, "_prepare_candidate",
                              side_effect=[probe_candidate, full_candidate]), \
                 patch.object(process, "_verify_candidate_in_parallel",
                              side_effect=lambda path: events.append(("preflight", path))), \
                 patch.object(process, "_activate_candidate",
                              side_effect=lambda path: events.append(("activate", path))), \
                 patch.object(process, "_restore_snapshot") as restore:
                process.apply_probe_then_full({"probe": True}, {"full": True})

            self.assertEqual(events, [
                ("preflight", probe_candidate),
                ("preflight", full_candidate),
                ("activate", full_candidate),
            ])
            restore.assert_not_called()

    def test_probe_failure_keeps_the_live_runtime_and_does_not_roll_back(self):
        with tempfile.TemporaryDirectory() as directory:
            process = self._process(directory)
            original = b'{"old": true}'
            process.config_path.write_bytes(original)
            candidates = [Path(directory) / "probe.json", Path(directory) / "full.json"]
            with patch.object(process, "_prepare_candidate", side_effect=candidates), \
                 patch.object(process, "_verify_candidate_in_parallel",
                              side_effect=ProxyVerificationError("probe failed")), \
                 patch.object(process, "_activate_candidate") as activate, \
                 patch.object(process, "_stop") as stop, \
                 patch.object(process, "_restore_snapshot") as restore:
                with self.assertRaises(ProbeVerificationError):
                    process.apply_probe_then_full({"probe": True}, {"full": True})

            self.assertEqual(process.config_path.read_bytes(), original)
            activate.assert_not_called()
            stop.assert_not_called()
            restore.assert_not_called()

    def test_full_preflight_failure_keeps_the_live_runtime(self):
        with tempfile.TemporaryDirectory() as directory:
            process = self._process(directory)
            original = b'{"old": true}'
            process.config_path.write_bytes(original)
            candidates = [Path(directory) / "probe.json", Path(directory) / "full.json"]
            with patch.object(process, "_prepare_candidate", side_effect=candidates), \
                 patch.object(process, "_verify_candidate_in_parallel",
                              side_effect=[None, ProxyVerificationError("full failed")]), \
                 patch.object(process, "_activate_candidate") as activate, \
                 patch.object(process, "_restore_snapshot") as restore:
                with self.assertRaises(FullActivationError):
                    process.apply_probe_then_full({"probe": True}, {"full": True})

            self.assertEqual(process.config_path.read_bytes(), original)
            activate.assert_not_called()
            restore.assert_not_called()

    def test_local_listener_failure_is_not_misclassified_as_bad_candidate_ip(self):
        with tempfile.TemporaryDirectory() as directory:
            process = self._process(directory)
            original = b'{"old": true}'
            process.config_path.write_bytes(original)
            candidates = [Path(directory) / "probe.json", Path(directory) / "full.json"]
            with patch.object(process, "_prepare_candidate", side_effect=candidates), \
                 patch.object(process, "_verify_candidate_in_parallel",
                              side_effect=LocalProxyError("temporary inbound did not start")), \
                 patch.object(process, "_activate_candidate") as activate, \
                 patch.object(process, "_restore_snapshot") as restore:
                with self.assertRaises(LocalProxyError):
                    process.apply_probe_then_full({"probe": True}, {"full": True})

            activate.assert_not_called()
            restore.assert_not_called()

    def test_final_cutover_failure_attempts_one_restore(self):
        with tempfile.TemporaryDirectory() as directory:
            process = self._process(directory)
            original = b'{"old": true}'
            process.config_path.write_bytes(original)
            candidates = [Path(directory) / "probe.json", Path(directory) / "full.json"]
            with patch.object(process, "_prepare_candidate", side_effect=candidates), \
                 patch.object(process, "_verify_candidate_in_parallel") as preflight, \
                 patch.object(process, "_activate_candidate",
                              side_effect=RuntimeError("cutover failed")), \
                 patch.object(process, "_stop") as stop, \
                 patch.object(process, "_restore_snapshot") as restore:
                with self.assertRaisesRegex(FullActivationError, "final config cutover failed"):
                    process.apply_probe_then_full({"probe": True}, {"full": True})

            self.assertEqual(preflight.call_args_list, [call(candidates[0]), call(candidates[1])])
            stop.assert_called_once_with()
            restore.assert_called_once_with(original)


if __name__ == "__main__":
    unittest.main()
