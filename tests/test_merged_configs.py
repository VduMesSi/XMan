from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from app.core.runtime_state import RuntimeState
from app.core.selector import choose_distinct_ips
from app.main import Manager
from app.proxy.config_builder import build_runtime_config
from app.web.config_api import _build


def outbound(tag: str, node_id: str) -> dict:
    return {
        "tag": tag,
        "protocol": "vless",
        "settings": {
            "address": "example.invalid",
            "port": 443,
            "id": node_id,
            "encryption": "none",
        },
        "streamSettings": {
            "network": "xhttp",
            "security": "tls",
            "tlsSettings": {"serverName": "old.example"},
            "xhttpSettings": {"path": "/x", "host": "old.example", "mode": "auto"},
        },
    }


class MergedConfigTests(unittest.TestCase):
    def test_builder_applies_group_domains_and_round_robin(self) -> None:
        tags = [
            "cfu-5x-1", "cfu-5x-2",
            "cfu-6x-1", "cfu-6x-2",
            "cfu-7x-1", "cfu-7x-2",
        ]
        base = {
            "outbounds": [outbound(tag, str(index)) for index, tag in enumerate(tags)],
            "routing": {
                "rules": [
                    {"type": "field", "domain": ["geosite:cn"], "outboundTag": "direct"},
                    {"type": "field", "network": "tcp,udp", "outboundTag": "proxy-1"},
                ]
            },
        }
        domain_map = {
            "cfu-5x-1": "five.example", "cfu-5x-2": "five.example",
            "cfu-6x-1": "six.example", "cfu-6x-2": "six.example",
            "cfu-7x-1": "seven.example", "cfu-7x-2": "seven.example",
        }
        ip_by_tag = {tag: f"2001:db8::{index + 1}" for index, tag in enumerate(tags)}
        built = build_runtime_config(
            base, "2001:db8::1", "0.0.0.0", 7578, 7579, "user", "password",
            domain_by_tag=domain_map, ip_by_tag=ip_by_tag,
            balancer_tag="cfu-balancer",
            balancer_selector=["cfu-"],
        )
        proxies = [item for item in built["outbounds"] if item["tag"].startswith("cfu-")]
        self.assertEqual(len(proxies), 6)
        for item in proxies:
            expected = domain_map[item["tag"]]
            self.assertEqual(item["settings"]["address"], ip_by_tag[item["tag"]])
            self.assertEqual(item["streamSettings"]["tlsSettings"]["serverName"], expected)
            self.assertEqual(item["streamSettings"]["xhttpSettings"]["host"], expected)
        self.assertEqual(built["routing"]["balancers"][-1], {
            "tag": "cfu-balancer",
            "selector": ["cfu-"],
            "strategy": {"type": "roundRobin"},
        })
        proxy_rule = built["routing"]["rules"][-1]
        self.assertEqual(proxy_rule.get("balancerTag"), "cfu-balancer")
        self.assertNotIn("outboundTag", proxy_rule)

    def test_selector_returns_unique_weighted_ips_and_fails_closed(self) -> None:
        candidates = [{"ip": f"2001:db8::{index}", "weight": 1.0} for index in range(1, 8)]
        selected = choose_distinct_ips(candidates, 6)
        self.assertEqual(len(selected), 6)
        self.assertEqual(len({item["ip"] for item in selected}), 6)
        with self.assertRaises(LookupError):
            choose_distinct_ips(candidates[:5], 6)

    def test_builder_rejects_incomplete_or_duplicate_node_ip_map(self) -> None:
        base = {"outbounds": [outbound("node-a", "a"), outbound("node-b", "b")]}
        args = (base, "2001:db8::1", "127.0.0.1", 7578, 7579, "user", "password")
        with self.assertRaises(ValueError):
            build_runtime_config(*args, ip_by_tag={"node-a": "2001:db8::1"})
        with self.assertRaises(ValueError):
            build_runtime_config(*args, ip_by_tag={
                "node-a": "2001:db8::1", "node-b": "2001:db8::1"})

    def test_builder_keeps_single_ip_legacy_compatibility(self) -> None:
        base = {"outbounds": [outbound("proxy-1", "uuid")], "routing": {"rules": []}}
        built = build_runtime_config(base, "2001:db8::99", "127.0.0.1", 7578, 7579,
                                     "user", "password")
        self.assertEqual(built["outbounds"][0]["settings"]["address"], "2001:db8::99")

    def test_config_editor_preserves_six_distinct_node_parameters(self) -> None:
        nodes = [outbound(f"old-{index}", f"uuid-{index}") for index in range(6)]
        payload = {
            "key": "cfu",
            "log": {},
            "dns": {},
            "inbounds": [],
            "routing": {},
            "proxy_template": nodes[0],
            "proxy_nodes": nodes,
            "other_outbounds": [{"tag": "direct", "protocol": "freedom", "settings": {}}],
            "other_root": {},
        }
        built = _build(payload)
        proxies = [item for item in built["outbounds"] if item["protocol"] == "vless"]
        self.assertEqual([item["tag"] for item in proxies], [
            "cfu-5x-1", "cfu-5x-2", "cfu-6x-1",
            "cfu-6x-2", "cfu-7x-1", "cfu-7x-2",
        ])
        self.assertEqual([item["settings"]["id"] for item in proxies],
                         [f"uuid-{index}" for index in range(6)])

    def test_cf12_and_cfu_domain_groups_are_independent(self) -> None:
        manager = Manager.__new__(Manager)
        manager.settings = {
            "cf1": {"domains": ["one.example"]},
            "cf2": {"domains": ["two.example"]},
            "cf5x": {"domains": ["five.example"]},
            "cf6x": {"domains": ["six.example"]},
            "cf7x": {"domains": ["seven.example"]},
        }
        cf12 = manager.domain_groups_for("cf12")
        cfu = manager.domain_groups_for("cfu")
        self.assertEqual([group["key"] for group in cf12], ["cf1", "cf2"])
        self.assertEqual([group["prefix"] for group in cf12], ["cf12-cf1-", "cf12-cf2-"])
        self.assertEqual([group["key"] for group in cfu], ["cf5x", "cf6x", "cf7x"])
        self.assertEqual([group["prefix"] for group in cfu],
                         ["cfu-5x-", "cfu-6x-", "cfu-7x-"])

    def test_domain_only_state_update_does_not_reset_ip_uptime(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            state = RuntimeState(Path(directory))
            node_ips = {f"cfu-node-{index}": f"2001:db8::{index}" for index in range(1, 7)}
            state.set_active("ipv60", "2001:db8::1", "/tmp/xray.json", "cfu",
                             domain_states={"cf5x": "five.example", "cf6x": "six.example"},
                             node_ips=node_ips)
            first = state.get()
            state.set_active("ipv60", "2001:db8::1", "/tmp/xray.json", "cfu",
                             domain_states={"cf5x": "new-five.example", "cf6x": "six.example"},
                             node_ips=node_ips)
            second = state.get()
            self.assertEqual(first["ip_updated_at"], second["ip_updated_at"])
            self.assertEqual(state.get_domain_states("cfu")["cf5x"], "new-five.example")
            self.assertEqual(state.get_domain_states("cfu")["cf6x"], "six.example")
            self.assertEqual(second["node_ips"], node_ips)
            self.assertEqual(len(set(second["node_ips"].values())), 6)
            changed_nodes = dict(node_ips)
            changed_nodes["cfu-node-3"] = "2001:db8::30"
            state.set_active("ipv60", "2001:db8::1", "/tmp/xray.json", "cfu",
                             domain_states={"cf5x": "new-five.example", "cf6x": "six.example"},
                             node_ips=changed_nodes)
            third = state.get()
            self.assertEqual(third["node_ip_updated_at"]["cfu-node-1"],
                             second["node_ip_updated_at"]["cfu-node-1"])
            self.assertNotEqual(third["node_ip_updated_at"]["cfu-node-3"],
                                second["node_ip_updated_at"]["cfu-node-3"])


if __name__ == "__main__":
    unittest.main()
