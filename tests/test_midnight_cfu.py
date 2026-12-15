from __future__ import annotations

import asyncio
import tempfile
import threading
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import MagicMock, patch

from app.main import Manager, ROTATION_TIMEZONE, run_morning_g1_once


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
        def activate_config(key, *, tcp443_only=False):
            result = manager.rotate(
                manager.state.get_pool_selections()["cf"], key, tcp443_only=tcp443_only
            )
            result["config"] = key
            return result

        manager.activate_config = MagicMock(side_effect=activate_config)
        return manager

    def test_midnight_uses_tcp443_only_activation_path(self):
        manager = self.make_manager()
        result = manager.activate_midnight_cfu()

        manager.rotate.assert_called_once_with("lax", "cfu", tcp443_only=True)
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
        self.assertTrue(all(call.kwargs["tcp443_only"] for call in manager.rotate.call_args_list))
        self.assertEqual(manager.state.get_pool_selections()["cf"], "fra")
        self.assertEqual(result["pool_fallback"], {"from": "lax", "to": "fra"})

    def test_0815_returns_to_g1_using_original_activation_mode(self):
        class State:
            def __init__(self, directory):
                self.path = Path(directory) / "runtime.json"
            def get(self):
                return {"config_key": "cfu"}
        class ScheduledManager:
            def __init__(self, directory):
                self.state = State(directory)
                self.configs = {"cfu": None, "g1": None}
                self.activate_config = MagicMock(return_value={"ok": True, "config": "g1"})
        with tempfile.TemporaryDirectory() as directory:
            scheduled = ScheduledManager(directory)
            morning = datetime(2026, 12, 15, 8, 15, tzinfo=ROTATION_TIMEZONE)
            (Path(directory) / "midnight-cfu-activation-date").write_text(
                "2026-12-15", encoding="utf-8"
            )
            with patch("app.main.manager", scheduled):
                asyncio.run(run_morning_g1_once(morning))
                asyncio.run(run_morning_g1_once(morning))
            scheduled.activate_config.assert_called_once_with("g1")
            self.assertEqual(
                (Path(directory) / "morning-g1-resume-date").read_text(encoding="utf-8"),
                "2026-12-15",
            )

    def test_0815_does_not_override_a_non_cfu_selection(self):
        class State:
            def __init__(self, directory):
                self.path = Path(directory) / "runtime.json"
            def get(self):
                return {"config_key": "g1"}
        class ScheduledManager:
            def __init__(self, directory):
                self.state = State(directory)
                self.configs = {"cfu": None, "g1": None}
                self.activate_config = MagicMock()
        with tempfile.TemporaryDirectory() as directory:
            scheduled = ScheduledManager(directory)
            morning = datetime(2026, 12, 15, 8, 15, tzinfo=ROTATION_TIMEZONE)
            with patch("app.main.manager", scheduled):
                asyncio.run(run_morning_g1_once(morning))
            scheduled.activate_config.assert_not_called()

    def test_manual_daytime_cfu_is_not_replaced_by_scheduled_g1_resume(self):
        class State:
            def __init__(self, directory):
                self.path = Path(directory) / "runtime.json"
            def get(self):
                return {"config_key": "cfu"}
        class ScheduledManager:
            def __init__(self, directory):
                self.state = State(directory)
                self.configs = {"cfu": None, "g1": None}
                self.activate_config = MagicMock()
        with tempfile.TemporaryDirectory() as directory:
            scheduled = ScheduledManager(directory)
            morning = datetime(2026, 12, 15, 8, 15, tzinfo=ROTATION_TIMEZONE)
            with patch("app.main.manager", scheduled):
                asyncio.run(run_morning_g1_once(morning))
            scheduled.activate_config.assert_not_called()

    def test_other_failures_restore_previous_pool_without_fallback(self):
        manager = self.make_manager()
        manager.rotate.side_effect = RuntimeError("proxy verification failed")

        with self.assertRaisesRegex(RuntimeError, "proxy verification failed"):
            manager.activate_midnight_cfu()

        manager.rotate.assert_called_once_with("lax", "cfu", tcp443_only=True)
        self.assertEqual(manager.state.get_pool_selections()["cf"], "fra")


if __name__ == "__main__":
    unittest.main()
