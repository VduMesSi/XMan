import tempfile
import unittest
from pathlib import Path

from app.main import discover_config_files


class ConfigDiscoveryTests(unittest.TestCase):
    def test_discovers_dynamic_names_and_maps_pool_families(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name in ("config_CF1.json", "config_cf_backup.json", "config_G2.json", "config_g_test_02.JSON"):
                (root / name).write_text("{}", encoding="utf-8")
            configs = discover_config_files(root)
            self.assertEqual(list(configs), ["cf1", "cf_backup", "g2", "g_test_02"])
            self.assertEqual(configs["cf_backup"][0], "ipv60")
            self.assertEqual(configs["g_test_02"][0], "ipv6")
            self.assertEqual(configs["cf1"][1].name, "config_CF1.json")

    def test_ignores_unrecognized_and_invalid_names(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name in ("config_other.json", "config_cf bad.json", "config_g1.txt", "not-config_cf2.json"):
                (root / name).write_text("{}", encoding="utf-8")
            self.assertEqual(discover_config_files(root), {})

    def test_duplicate_names_case_insensitive_are_not_duplicated(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "config_CF1.json").write_text("{}", encoding="utf-8")
            (root / "config_cf1.json").write_text("{}", encoding="utf-8")
            configs = discover_config_files(root)
            self.assertEqual(len(configs), 1)

    def test_missing_directory_returns_empty(self):
        with tempfile.TemporaryDirectory() as directory:
            missing = Path(directory) / "not-created"
            self.assertEqual(discover_config_files(missing), {})


if __name__ == "__main__":
    unittest.main()
