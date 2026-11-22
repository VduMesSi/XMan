import json
import tempfile
import unittest
from pathlib import Path

from app.core.pool import PoolRepository
from app.core.selector import choose_ip
from app.proxy.config_builder import build_runtime_config
from app.proxy.pac import PacBuilder
from app.services.geo_manager import GeoManager


class CoreTests(unittest.TestCase):
    def test_legacy_pool_is_read_only_and_feedback_is_separate(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            legacy = root / "legacy"
            state_dir = root / "state"
            family_dir = legacy / "ipv6"
            family_dir.mkdir(parents=True)
            source = family_dir / "pool_state_ipv6.json"
            source.write_text(json.dumps({
                "ips": {"2606:4700::1": {"lat": 50, "ok": 3, "fail": 0, "cool_until": 0}},
                "burned": {}, "meta": {},
            }), encoding="utf-8")
            before = source.read_bytes()
            repo = PoolRepository(legacy, state_dir)
            candidates = repo.list_candidates("ipv6")
            self.assertEqual(len(candidates), 1)
            repo.mark_result("ipv6", "2606:4700::1", False)
            self.assertEqual(source.read_bytes(), before)
            self.assertTrue((state_dir / "pool-feedback.json").is_file())

    def test_config_builder_reuses_proxy_template_and_adds_http_auth_and_noauth_socks(self):
        base = {
            "inbounds": [{"tag": "old-workstation-local", "listen": "127.0.0.1", "port": 10808, "protocol": "socks"}],
            "outbounds": [{
                "tag": "proxy", "protocol": "vless",
                "settings": {"vnext": [{"address": "old.example", "port": 443,
                                        "users": [{"id": "uuid", "encryption": "none"}]}]},
                "streamSettings": {"network": "ws", "security": "tls",
                                   "tlsSettings": {"serverName": "example.com", "fingerprint": "chrome"}},
            }],
        }
        built = build_runtime_config(base, "2606:4700::1234", "192.168.2.222", 7578, 7579,
                                     "httpuser", "httppass")
        node = built["outbounds"][0]["settings"]["vnext"][0]
        self.assertEqual(node["address"], "2606:4700::1234")
        self.assertEqual(built["outbounds"][0]["streamSettings"]["tlsSettings"]["serverName"], "example.com")
        self.assertEqual(built["outbounds"][0]["streamSettings"]["tlsSettings"]["alpn"], ["http/1.1"])
        self.assertEqual({item["tag"] for item in built["inbounds"]}, {"xman-http", "xman-socks"})
        self.assertEqual({item["port"] for item in built["inbounds"]}, {7578, 7579})
        self.assertNotIn(7577, {item["port"] for item in built["inbounds"]})
        self.assertNotIn("old-workstation-local", {item["tag"] for item in built["inbounds"]})
        socks = next(item for item in built["inbounds"] if item["tag"] == "xman-socks")
        self.assertEqual(socks["settings"], {"auth": "noauth", "udp": True})
        http = next(item for item in built["inbounds"] if item["tag"] == "xman-http")
        self.assertEqual(http["settings"]["accounts"], [{"user": "httpuser", "pass": "httppass"}])
        self.assertEqual(built["routing"]["rules"][0]["domain"], ["geosite:cn"])

    def test_geo_release_switch_is_atomic_and_validated(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manager = GeoManager(root)
            release = manager.releases / "release-test"
            release.mkdir(parents=True)
            (release / "geoip.dat").write_bytes(b"x" * 1_000_001)
            (release / "geosite.dat").write_bytes(b"y" * 1_000_001)
            manager.current.symlink_to(release, target_is_directory=True)
            self.assertTrue(manager.status()["ready"])
            self.assertEqual(manager.status()["current"], "release-test")

    def test_selector_uses_candidates(self):
        picked = choose_ip([{"ip": "2606:4700::1", "weight": 1.0}])
        self.assertEqual(picked["ip"], "2606:4700::1")

    def test_pac_has_proxy_and_private_direct_rules(self):
        with tempfile.TemporaryDirectory() as tmp:
            geo = Path(tmp)
            (geo / "geosite-cn.txt").write_text("example.cn\n", encoding="utf-8")
            (geo / "geoip-cn.txt").write_text("1.2.0.0/16\n", encoding="utf-8")
            pac = PacBuilder(geo, "192.168.2.222", 7578).render()
            self.assertIn("PROXY 192.168.2.222:7578", pac)
            self.assertIn("example.cn", pac)
            self.assertIn("192.168.0.0/16", pac)


if __name__ == "__main__":
    unittest.main()
