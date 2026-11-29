from __future__ import annotations

import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import call, patch

from app.services.xray_process import ProbeVerificationError, ProxyVerificationError, XrayProcess


class ProbeThenFullTests(unittest.TestCase):
    def _process(self, directory: str) -> XrayProcess:
        process = XrayProcess.__new__(XrayProcess)
        process._lock = threading.RLock()
        process.config_path = Path(directory) / "config.json"
        return process

    def test_success_probes_then_activates_full_config(self):
        with tempfile.TemporaryDirectory() as directory:
            process = self._process(directory)
            process.config_path.write_text('{"old": true}', encoding="utf-8")
            with patch.object(process, "apply") as apply, \
                 patch.object(process, "_restore_snapshot") as restore:
                process.apply_probe_then_full({"probe": True}, {"full": True})
            self.assertEqual(apply.call_args_list, [
                call({"probe": True}), call({"full": True})
            ])
            restore.assert_not_called()

    def test_probe_verification_failure_is_typed_and_restores_original(self):
        with tempfile.TemporaryDirectory() as directory:
            process = self._process(directory)
            original = b'{"old": true}'
            process.config_path.write_bytes(original)
            with patch.object(process, "apply", side_effect=ProxyVerificationError("probe failed")), \
                 patch.object(process, "_restore_snapshot") as restore:
                with self.assertRaises(ProbeVerificationError):
                    process.apply_probe_then_full({"probe": True}, {"full": True})
            restore.assert_called_once_with(original)

    def test_full_config_failure_restores_pre_probe_runtime(self):
        with tempfile.TemporaryDirectory() as directory:
            process = self._process(directory)
            original = b'{"old": true}'
            process.config_path.write_bytes(original)
            with patch.object(process, "apply", side_effect=[None, RuntimeError("full config failed")]) as apply, \
                 patch.object(process, "_restore_snapshot") as restore:
                with self.assertRaisesRegex(RuntimeError, "full config failed"):
                    process.apply_probe_then_full({"probe": True}, {"full": True})
            self.assertEqual(apply.call_count, 2)
            restore.assert_called_once_with(original)


if __name__ == "__main__":
    unittest.main()
