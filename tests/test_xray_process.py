import json
import tempfile
import unittest
from pathlib import Path

from app.services.xray_process import XrayProcess


class XrayVerificationEndpointTests(unittest.TestCase):
    def make_process(self, directory, inbound):
        process = XrayProcess(runtime_dir=Path(directory))
        process.config_path.write_text(json.dumps({"inbounds": [inbound]}), encoding="utf-8")
        return process

    def test_uses_configured_http_port_and_host(self):
        with tempfile.TemporaryDirectory() as directory:
            process = self.make_process(directory, {
                "tag": "xman-http", "protocol": "http",
                "listen": "192.0.2.10", "port": 18080,
            })
            process._configure_verify_endpoint()
            self.assertEqual(process.verify_host, "192.0.2.10")
            self.assertEqual(process.verify_port, 18080)

    def test_wildcard_ipv4_uses_loopback(self):
        with tempfile.TemporaryDirectory() as directory:
            process = self.make_process(directory, {
                "tag": "xman-http", "protocol": "http",
                "listen": "0.0.0.0", "port": 7578,
            })
            process._configure_verify_endpoint()
            self.assertEqual(process.verify_host, "127.0.0.1")

    def test_wildcard_ipv6_uses_loopback(self):
        with tempfile.TemporaryDirectory() as directory:
            process = self.make_process(directory, {
                "tag": "xman-http", "protocol": "http",
                "listen": "::", "port": 17578,
            })
            process._configure_verify_endpoint()
            self.assertEqual(process.verify_host, "::1")
            self.assertEqual(process.verify_port, 17578)

    def test_missing_http_inbound_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            process = self.make_process(directory, {"tag": "socks", "protocol": "socks", "port": 1080})
            with self.assertRaises(RuntimeError):
                process._configure_verify_endpoint()

    def test_invalid_port_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            process = self.make_process(directory, {
                "tag": "xman-http", "protocol": "http", "listen": "127.0.0.1", "port": 70000,
            })
            with self.assertRaises(RuntimeError):
                process._configure_verify_endpoint()


if __name__ == "__main__":
    unittest.main()
