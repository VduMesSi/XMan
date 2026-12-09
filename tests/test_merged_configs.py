from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from app.core.runtime_state import RuntimeState
from app.core.pool import PoolRepository
from app.main import discover_config_files
from app.core.selector import choose_distinct_ips
from app.main import Manager
from app.proxy.config_builder import build_probe_config, build_runtime_config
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

    def test_probe_config_routes_manager_traffic_only_to_first_proxy_node(self) -> None:
        tags = [f"cfu-{group}-{index}" for group in ("5x", "6x", "7x") for index in (1, 2)]
        base = {
            "outbounds": [outbound(tag, str(index)) for index, tag in enumerate(tags)] + [
                {"tag": "direct", "protocol": "freedom", "settings": {}},
            ],
            "routing": {
                "rules": [
                    {"type": "field", "domain": ["geosite:cn"], "outboundTag": "direct"},
                    {"type": "field", "network": "tcp,udp", "balancerTag": "cfu-balancer"},
                ],
                "balancers": [{"tag": "cfu-balancer", "selector": ["cfu-"]}],
            },
        }
        ip_by_tag = {tag: f"2001:db8::{index + 1}" for index, tag in enumerate(tags)}
        full = build_runtime_config(
            base, ip_by_tag[tags[0]], "0.0.0.0", 7578, 7579, "user", "password",
            ip_by_tag=ip_by_tag, balancer_tag="cfu-balancer", balancer_selector=["cfu-"],
        )
        probe = build_probe_config(full, tags[0])
        proxy_tags = {item["tag"] for item in probe["outbounds"]
                      if item.get("protocol") == "vless"}
        self.assertEqual(proxy_tags, {tags[0]})
        self.assertNotIn("balancers", probe["routing"])
        self.assertEqual(probe["routing"]["rules"][0], {
            "type": "field", "inboundTag": ["xman-http", "xman-socks"],
            "outboundTag": tags[0],
        })
        self.assertEqual(probe["routing"]["rules"][-1]["outboundTag"], tags[0])
        self.assertEqual({item["tag"] for item in full["outbounds"] if item.get("protocol") == "vless"},
                         set(tags))
        self.assertEqual(full["routing"]["balancers"][-1]["tag"], "cfu-balancer")

    def test_probe_builder_rejects_a_non_first_node(self) -> None:
        base = {"outbounds": [outbound("node-a", "a"), outbound("node-b", "b")]}
        with self.assertRaises(ValueError):
            build_probe_config(base, "node-b")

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
        # The template's shared UUID is propagated to all nodes.
        self.assertEqual([item["settings"]["id"] for item in proxies], ["uuid-0"] * 6)
        self.assertEqual([item["settings"]["address"] for item in proxies],
                         ["example.invalid"] * 6)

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

    def test_dashboard_reads_applied_domains_from_active_runtime_for_cfu_and_cf12(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            runtime_path = Path(directory) / "config.json"
            runtime = {"outbounds": [
                outbound("cfu-5x-1", "a"), outbound("cfu-5x-2", "b"),
                outbound("cfu-6x-1", "c"), outbound("cfu-6x-2", "d"),
                outbound("cfu-7x-1", "e"), outbound("cfu-7x-2", "f"),
                outbound("cf12-cf1-1", "g"), outbound("cf12-cf1-2", "h"),
                outbound("cf12-cf1-3", "i"), outbound("cf12-cf2-1", "j"),
                outbound("cf12-cf2-2", "k"), outbound("cf12-cf2-3", "l"),
            ]}
            for item in runtime["outbounds"]:
                tag = item["tag"]
                domain = ("active-five.example" if tag.startswith("cfu-5x-") else
                          "active-six.example" if tag.startswith("cfu-6x-") else
                          "active-seven.example" if tag.startswith("cfu-7x-") else
                          "active-cf1.example" if tag.startswith("cf12-cf1-") else
                          "active-cf2.example")
                item["streamSettings"]["tlsSettings"]["serverName"] = domain
                item["streamSettings"]["xhttpSettings"]["host"] = domain
            runtime_path.write_text(json.dumps(runtime), encoding="utf-8")
            manager = Manager.__new__(Manager)
            manager.state = type("State", (), {"get": lambda self: {"config_key": "cfu"}})()
            manager.xray = type("Xray", (), {"config_path": runtime_path})()
            self.assertEqual(manager._runtime_domain_for_group("cfu", "cfu-5x-"),
                             "active-five.example")
            self.assertEqual(manager._runtime_domain_for_group("cfu", "cfu-6x-"),
                             "active-six.example")
            self.assertEqual(manager._runtime_domain_for_group("cfu", "cfu-7x-"),
                             "active-seven.example")
            manager.state = type("State", (), {"get": lambda self: {"config_key": "cf12"}})()
            self.assertEqual(manager._runtime_domain_for_group("cf12", "cf12-cf1-"),
                             "active-cf1.example")
            self.assertEqual(manager._runtime_domain_for_group("cf12", "cf12-cf2-"),
                             "active-cf2.example")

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
