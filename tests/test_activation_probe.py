from __future__ import annotations

import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from app.main import Manager
from app.services.xray_process import FullActivationError, ProbeVerificationError


def node(tag: str) -> dict:
    return {
        "tag": tag,
        "protocol": "vless",
        "settings": {"address": "origin.example", "port": 443, "id": tag, "encryption": "none"},
        "streamSettings": {
            "network": "ws", "security": "tls",
            "tlsSettings": {"serverName": "node.example"},
            "wsSettings": {"path": "/ws", "host": "node.example"},
        },
    }


class FakePools:
    def __init__(self, count=10):
        self.candidates = [
            {"ip": f"2001:db8::{index}", "weight": 1.0}
            for index in range(1, count + 1)
        ]
        self.results = []

    def list_candidates(self, family):
        return list(self.candidates)

    def mark_result(self, family, ip, success):
        self.results.append((ip, success))


class FakeState:
    def __init__(self):
        self.active = {"active_family": "jpn", "config_key": "g1", "node_ips": {}}
        self.saved = None

    def get(self):
        return dict(self.active)

    def get_pool_selections(self):
        return {"cf": "lax", "g": "jpn"}

    def set_active(self, *args, **kwargs):
        self.saved = (args, kwargs)


class FakeXray:
    def __init__(self, failure_count=0):
        self.failure_count = failure_count
        self.full_failure_calls = set()
        self.calls = []
        self.tcp443_calls = []
        self.config_path = Path("/tmp/xray-probe-test-config.json")

    def apply_tcp443_only(self, full):
        self.tcp443_calls.append(full)

    def apply_probe_then_full(self, probe, full):
        self.calls.append((probe, full))
        if len(self.calls) in self.full_failure_calls:
            raise FullActivationError("full multi-node proxy verification failed")
        if len(self.calls) <= self.failure_count:
            raise ProbeVerificationError("first outbound proxy verification failed")

    def status(self):
        return {"running": True}


class FirstNodeActivationTests(unittest.TestCase):
    def make_manager(self, directory, candidate_count=10, failure_count=0):
        template = {
            "outbounds": [node("node-a"), node("node-b")],
            "routing": {"rules": [{"type": "field", "network": "tcp,udp", "outboundTag": "node-a"}]},
        }
        path = Path(directory) / "config_G1.json"
        path.write_text(json.dumps(template), encoding="utf-8")
        manager = Manager.__new__(Manager)
        manager.settings = {
            "proxy": {"listen_host": "0.0.0.0", "http_port": 7578, "socks5_port": 7579},
            "credentials": {"http_user": "user", "http_password": "password"},
            "g1": {"domains": []},
        }
        manager.configs = {"g1": ("jpn", path)}
        manager.geo = type("Geo", (), {"status": lambda self: {"ready": True}})()
        manager.pools = FakePools(candidate_count)
        manager.state = FakeState()
        manager.xray = FakeXray(failure_count)
        manager._rotation_lock = threading.RLock()
        manager.wan_alive = lambda *args, **kwargs: True
        return manager

    def test_tcp443_only_mode_uses_tcp_precheck_and_skips_proxy_probe(self):
        with tempfile.TemporaryDirectory() as directory:
            manager = self.make_manager(directory, candidate_count=10, failure_count=0)
            with patch("app.main.socket.create_connection", return_value=MagicMock()):
                result = manager.rotate("jpn", "g1", tcp443_only=True)
            self.assertTrue(result["ok"])
            self.assertEqual(len(manager.xray.tcp443_calls), 1)
            self.assertEqual(manager.xray.calls, [])
            nodes = [item for item in manager.xray.tcp443_calls[0]["outbounds"]
                     if item.get("protocol") == "vless"]
            self.assertEqual([item["tag"] for item in nodes], ["node-a", "node-b"])

    def test_only_first_node_is_probed_and_three_distinct_ips_reject_config(self):
        with tempfile.TemporaryDirectory() as directory:
            manager = self.make_manager(directory, candidate_count=10, failure_count=3)
            with patch("app.main.socket.create_connection", return_value=MagicMock()):
                with self.assertRaisesRegex(RuntimeError, "3 distinct IP candidates"):
                    manager.rotate("ipv6", "g1")
            self.assertEqual(len(manager.xray.calls), 3)
            probed_ips = []
            for probe, full in manager.xray.calls:
                probe_nodes = [item for item in probe["outbounds"] if item.get("protocol") == "vless"]
                full_nodes = [item for item in full["outbounds"] if item.get("protocol") == "vless"]
                self.assertEqual([item["tag"] for item in probe_nodes], ["node-a"])
                self.assertEqual([item["tag"] for item in full_nodes], ["node-a", "node-b"])
                probed_ips.append(probe_nodes[0]["settings"]["address"])
            self.assertEqual(len(set(probed_ips)), 3)
            # Three failures in one config activation are treated as a shared
            # config/Xray fault; none of the candidate IPs is cooled.
            self.assertEqual(manager.pools.results, [])
            self.assertIsNone(manager.state.saved)

    def test_insufficient_candidates_do_not_mark_config_invalid(self):
        with tempfile.TemporaryDirectory() as directory:
            manager = self.make_manager(directory, candidate_count=2, failure_count=1)
            with patch("app.main.socket.create_connection", return_value=MagicMock()):
                with self.assertRaisesRegex(RuntimeError, "three tests are required") as raised:
                    manager.rotate("ipv6", "g1")
            self.assertEqual(len(manager.xray.calls), 1)
            self.assertIn("Candidate pool may be insufficient", str(raised.exception))
            self.assertEqual(len(manager.pools.results), 1)

    def test_one_failed_candidate_is_cooled_when_a_later_candidate_succeeds(self):
        with tempfile.TemporaryDirectory() as directory:
            manager = self.make_manager(directory, candidate_count=10, failure_count=1)
            with patch("app.main.socket.create_connection", return_value=MagicMock()):
                result = manager.rotate("ipv6", "g1")
            self.assertTrue(result["ok"])
            # Candidate 1 failed, so candidates 2 and 3 must both be tested.
            # Both later candidates succeed; only candidate 1 is cooled.
            self.assertEqual(len(manager.xray.calls), 3)
            probed_ips = [
                [item for item in call[0]["outbounds"] if item.get("protocol") == "vless"][0]["settings"]["address"]
                for call in manager.xray.calls
            ]
            self.assertEqual(len(set(probed_ips)), 3)
            self.assertEqual(manager.pools.results, [
                (probed_ips[0], False), (probed_ips[1], True), (probed_ips[2], True)
            ])
            self.assertEqual(result["verified_candidates"], 3)
            self.assertEqual(result["ip"], probed_ips[2])

    def test_full_activation_failure_after_success_preserves_last_successful_candidate(self):
        with tempfile.TemporaryDirectory() as directory:
            manager = self.make_manager(directory, candidate_count=10, failure_count=1)
            manager.xray.full_failure_calls = {3}
            with patch("app.main.socket.create_connection", return_value=MagicMock()):
                result = manager.rotate("ipv6", "g1")
            probed_ips = [
                [item for item in call[0]["outbounds"] if item.get("protocol") == "vless"][0]["settings"]["address"]
                for call in manager.xray.calls
            ]
            self.assertEqual(len(manager.xray.calls), 3)
            self.assertEqual(manager.pools.results, [(probed_ips[0], False), (probed_ips[1], True)])
            self.assertEqual(result["ip"], probed_ips[1])
            self.assertEqual(result["ips"]["node-a"], probed_ips[1])
            self.assertEqual(manager.state.saved[0][1], probed_ips[1])

    def test_full_activation_failure_without_prior_success_does_not_cool_candidate(self):
        with tempfile.TemporaryDirectory() as directory:
            manager = self.make_manager(directory, candidate_count=10)
            manager.xray.full_failure_calls = {1}
            with patch("app.main.socket.create_connection", return_value=MagicMock()):
                with self.assertRaisesRegex(FullActivationError, "full multi-node"):
                    manager.rotate("ipv6", "g1")
            self.assertEqual(manager.pools.results, [])
            self.assertIsNone(manager.state.saved)

    def test_one_successful_first_node_probe_activates_complete_multi_node_config(self):
        with tempfile.TemporaryDirectory() as directory:
            manager = self.make_manager(directory, candidate_count=10, failure_count=0)
            with patch("app.main.socket.create_connection", return_value=MagicMock()):
                result = manager.rotate("ipv6", "g1")
            self.assertTrue(result["ok"])
            self.assertEqual(result["verified_node"], "node-a")
            self.assertEqual(result["verified_candidates"], 1)
            self.assertEqual(len(manager.xray.calls), 1)
            probe, full = manager.xray.calls[0]
            self.assertEqual([item["tag"] for item in probe["outbounds"] if item.get("protocol") == "vless"],
                             ["node-a"])
            self.assertEqual([item["tag"] for item in full["outbounds"] if item.get("protocol") == "vless"],
                             ["node-a", "node-b"])
            self.assertTrue(manager.pools.results[0][1])
            self.assertIsNotNone(manager.state.saved)


if __name__ == "__main__":
    unittest.main()
