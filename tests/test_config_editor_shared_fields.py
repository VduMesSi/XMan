from __future__ import annotations

import copy
import unittest

from app.web.config_api import _build


def node(index: int) -> dict:
    return {
        "tag": f"old-{index}",
        "protocol": "vless",
        "settings": {
            "address": f"node-{index}.example",
            "port": 443 + index,
            "id": f"old-uuid-{index}",
            "encryption": "none",
            "flow": "xtls-rprx-vision",
            "publicKey": f"public-key-{index}",
            "shortId": f"{index:02x}",
        },
        "streamSettings": {
            "network": "xhttp",
            "security": "reality",
            "realitySettings": {
                "serverName": f"old-{index}.example",
                "publicKey": f"reality-key-{index}",
                "shortId": f"{index:02x}",
                "fingerprint": "chrome",
            },
            "xhttpSettings": {
                "path": f"/old-{index}",
                "host": f"old-host-{index}.example",
                "mode": "auto",
                "extra": {"scMaxEachPostBytes": 1000 + index},
            },
        },
    }


class ConfigEditorSharedFieldsTests(unittest.TestCase):
    def payload(self) -> dict:
        nodes = [node(index) for index in range(1, 7)]
        template = copy.deepcopy(nodes[0])
        template["settings"].update({
            "id": "new-shared-uuid",
            "encryption": "none",
            "flow": "new-shared-flow",
        })
        template["streamSettings"]["network"] = "xhttp"
        template["streamSettings"]["security"] = "reality"
        template["streamSettings"]["realitySettings"]["serverName"] = "new-sni.example"
        template["streamSettings"]["xhttpSettings"] = {
            "path": "/new-shared-path",
            "host": "new-host.example",
            "mode": "packet-up",
            "extra": {"scMaxEachPostBytes": 987654},
        }
        return {
            "key": "cf-test",
            "log": {},
            "dns": {},
            "inbounds": [],
            "routing": {},
            "proxy_template": template,
            "proxy_nodes": nodes,
            "other_outbounds": [],
            "other_root": {},
        }

    def test_shared_fields_are_applied_to_all_six_nodes(self) -> None:
        built = _build(self.payload())
        proxies = built["outbounds"]
        self.assertEqual(len(proxies), 6)
        for proxy in proxies:
            self.assertEqual(proxy["settings"]["id"], "new-shared-uuid")
            self.assertEqual(proxy["settings"]["encryption"], "none")
            self.assertEqual(proxy["settings"]["flow"], "new-shared-flow")
            stream = proxy["streamSettings"]
            self.assertEqual(stream["network"], "xhttp")
            self.assertEqual(stream["security"], "reality")
            self.assertEqual(stream["realitySettings"]["serverName"], "new-sni.example")
            self.assertEqual(stream["xhttpSettings"], {
                "path": "/new-shared-path",
                "host": "new-host.example",
                "mode": "packet-up",
                "extra": {"scMaxEachPostBytes": 987654},
            })

    def test_ws_path_and_host_follow_server_name_on_all_six_nodes(self) -> None:
        payload = self.payload()
        template = payload["proxy_template"]
        stream = template["streamSettings"]
        stream["network"] = "ws"
        stream["tlsSettings"] = {"serverName": "ws-sni.example"}
        stream.pop("realitySettings", None)
        stream.pop("xhttpSettings", None)
        stream["wsSettings"] = {"path": "/assist/go", "host": "old-ws-host.example"}
        built = _build(payload)
        for proxy in built["outbounds"]:
            ws = proxy["streamSettings"]["wsSettings"]
            self.assertEqual(ws["path"], "/assist/go")
            self.assertEqual(ws["host"], "ws-sni.example")
            self.assertEqual(proxy["streamSettings"]["tlsSettings"]["serverName"], "ws-sni.example")

    def test_ws_settings_are_created_when_missing_on_other_nodes(self) -> None:
        payload = self.payload()
        template = payload["proxy_template"]
        template["streamSettings"]["wsSettings"] = {
            "path": "/assist/go", "host": "ws-sni.example"
        }
        for node_item in payload["proxy_nodes"]:
            node_item["streamSettings"].pop("wsSettings", None)
        built = _build(payload)
        for proxy in built["outbounds"]:
            self.assertEqual(proxy["streamSettings"]["wsSettings"], {
                "path": "/assist/go", "host": "new-sni.example"
            })

    def test_node_specific_connection_and_reality_fields_are_preserved(self) -> None:
        payload = self.payload()
        built = _build(payload)
        for index, proxy in enumerate(built["outbounds"], 1):
            self.assertEqual(proxy["settings"]["address"], f"node-{index}.example")
            self.assertEqual(proxy["settings"]["port"], 443 + index)
            reality = proxy["streamSettings"]["realitySettings"]
            self.assertEqual(reality["publicKey"], f"reality-key-{index}")
            self.assertEqual(reality["shortId"], f"{index:02x}")
            self.assertEqual(reality["fingerprint"], "chrome")

    def test_shared_fields_are_not_applied_to_first_node_twice_or_retagged_wrongly(self) -> None:
        built = _build(self.payload())
        self.assertEqual([item["tag"] for item in built["outbounds"]], [
            "proxy-1", "proxy-2", "proxy-3", "proxy-4", "proxy-5", "proxy-6"
        ])
        self.assertEqual(built["outbounds"][0]["settings"]["address"], "node-1.example")


if __name__ == "__main__":
    unittest.main()
