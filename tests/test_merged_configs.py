from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from app.core.runtime_state import RuntimeState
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
        built = build_runtime_config(
            base, "2001:db8::1", "0.0.0.0", 7578, 7579, "user", "password",
            domain_by_tag=domain_map,
            balancer_tag="cfu-balancer",
            balancer_selector=["cfu-"],
        )
        proxies = [item for item in built["outbounds"] if item["tag"].startswith("cfu-")]
        self.assertEqual(len(proxies), 6)
        for item in proxies:
            expected = domain_map[item["tag"]]
            self.assertEqual(item["settings"]["address"], "2001:db8::1")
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
            state.set_active("ipv60", "2001:db8::1", "/tmp/xray.json", "cfu",
                             domain_states={"cf5x": "five.example", "cf6x": "six.example"})
            first = state.get()
            state.set_active("ipv60", "2001:db8::1", "/tmp/xray.json", "cfu",
                             domain_states={"cf5x": "new-five.example", "cf6x": "six.example"})
            second = state.get()
            self.assertEqual(first["ip_updated_at"], second["ip_updated_at"])
            self.assertEqual(state.get_domain_states("cfu")["cf5x"], "new-five.example")
            self.assertEqual(state.get_domain_states("cfu")["cf6x"], "six.example")


if __name__ == "__main__":
    unittest.main()
