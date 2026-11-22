import json
import socket
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app.core.pool import PoolRepository
from app.main import Manager
from app.services.xray_process import ProxyVerificationError, XrayProcess, XrayRollbackError


class WanFamilyTests(unittest.TestCase):
    @patch("app.main.socket.socket")
    def test_wan_probe_uses_ipv6_by_default(self, socket_factory):
        connection = socket_factory.return_value.__enter__.return_value
        self.assertTrue(Manager.wan_alive())
        self.assertEqual(socket_factory.call_args_list[0].args[0], socket.AF_INET6)
        self.assertEqual(connection.connect.call_args.args[0][0], "2606:4700:4700::1111")

    @patch("app.main.socket.socket")
    def test_wan_probe_supports_explicit_ipv4(self, socket_factory):
        self.assertTrue(Manager.wan_alive(socket.AF_INET))
        self.assertEqual(socket_factory.call_args_list[0].args[0], socket.AF_INET)


class PoolValidationTests(unittest.TestCase):
    def test_missing_required_field_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            family = root / "ipv6"
            family.mkdir()
            (family / "pool_state_ipv6.json").write_text(
                json.dumps({"ips": {}, "burned": {}}), encoding="utf-8"
            )
            repo = PoolRepository(root, root / "state")
            with self.assertRaisesRegex(ValueError, "invalid pool state format"):
                repo.list_candidates("ipv6")

    def test_malformed_json_is_reported_as_value_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            family = root / "ipv6"
            family.mkdir()
            (family / "pool_state_ipv6.json").write_text("{broken", encoding="utf-8")
            repo = PoolRepository(root, root / "state")
            with self.assertRaisesRegex(ValueError, "invalid pool state JSON"):
                repo.list_candidates("ipv6")


class XrayRollbackTests(unittest.TestCase):
    def _process_with_previous_config(self, root):
        runtime = root / "runtime"
        runtime.mkdir()
        process = XrayProcess(binary="/bin/true", runtime_dir=runtime)
        process.config_path.write_text('{"previous": true}', encoding="utf-8")
        return process

    def test_previous_config_is_restored_and_verified(self):
        with tempfile.TemporaryDirectory() as tmp:
            process = self._process_with_previous_config(Path(tmp))
            with (
                patch.object(process, "_run_test"),
                patch.object(process, "_stop"),
                patch.object(process, "_start"),
                patch.object(process, "_verify_proxy", side_effect=[False, True]) as verify,
            ):
                with self.assertRaises(ProxyVerificationError):
                    process.apply({"candidate": True})
            self.assertEqual(json.loads(process.config_path.read_text()), {"previous": True})
            self.assertEqual(verify.call_count, 2)

    def test_rollback_verification_failure_is_distinguished(self):
        with tempfile.TemporaryDirectory() as tmp:
            process = self._process_with_previous_config(Path(tmp))
            with (
                patch.object(process, "_run_test"),
                patch.object(process, "_stop"),
                patch.object(process, "_start"),
                patch.object(process, "_verify_proxy", return_value=False),
            ):
                with self.assertRaises(XrayRollbackError):
                    process.apply({"candidate": True})


if __name__ == "__main__":
    unittest.main()
