from __future__ import annotations

import threading
import unittest
from pathlib import Path
from unittest.mock import MagicMock

from app.main import Manager


class PoolState:
    def __init__(self, cf="fra"):
        self.pools = {"cf": cf, "g": "jpn"}

    def get_pool_selections(self):
        return dict(self.pools)

    def set_pool_selection(self, group, family):
        self.pools[group] = family


class MidnightCfuActivationTests(unittest.TestCase):
    def make_manager(self):
        manager = Manager.__new__(Manager)
        manager._rotation_lock = threading.RLock()
        manager.state = PoolState(cf="fra")
        manager.configs = {"cfu": ("lax", Path("/tmp/config_cfu.json"))}
        manager.refresh_configs = lambda: None
        manager.rotate = MagicMock(return_value={"ok": True, "ip": "2001:db8::1"})
        return manager

    def test_midnight_uses_the_normal_manual_activation_path(self):
        manager = self.make_manager()
        result = manager.activate_midnight_cfu()

        manager.rotate.assert_called_once_with("lax", "cfu")
        self.assertEqual(manager.state.get_pool_selections()["cf"], "lax")
        self.assertTrue(result["midnight_activation"])
        self.assertEqual(result["config"], "cfu")

    def test_three_distinct_lax_failures_fall_back_to_fra(self):
        manager = self.make_manager()
        manager.rotate.side_effect = [
            RuntimeError("rejected: first node failed on 3 distinct IP candidates"),
            {"ok": True, "ip": "2001:db8::2"},
        ]

        result = manager.activate_midnight_cfu()

        self.assertEqual(manager.rotate.call_args_list[0].args, ("lax", "cfu"))
        self.assertEqual(manager.rotate.call_args_list[1].args, ("fra", "cfu"))
        self.assertEqual(manager.state.get_pool_selections()["cf"], "fra")
        self.assertEqual(result["pool_fallback"], {"from": "lax", "to": "fra"})

    def test_other_failures_restore_previous_pool_without_fallback(self):
        manager = self.make_manager()
        manager.rotate.side_effect = RuntimeError("proxy verification failed")

        with self.assertRaisesRegex(RuntimeError, "proxy verification failed"):
            manager.activate_midnight_cfu()

        manager.rotate.assert_called_once_with("lax", "cfu")
        self.assertEqual(manager.state.get_pool_selections()["cf"], "fra")


if __name__ == "__main__":
    unittest.main()
