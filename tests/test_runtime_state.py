import json
import tempfile
import unittest
from pathlib import Path

from app.core.runtime_state import RuntimeState


class RuntimeStateTests(unittest.TestCase):
    def test_invalid_saved_selection_is_ignored(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "runtime.json"
            path.write_text(json.dumps({"selected_config": "not-a-config"}), encoding="utf-8")
            state = RuntimeState(Path(directory))
            self.assertIsNone(state.get_selected_config())

    def test_valid_saved_selection_is_restored(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "runtime.json"
            path.write_text(json.dumps({"selected_config": "g2"}), encoding="utf-8")
            state = RuntimeState(Path(directory))
            self.assertEqual(state.get_selected_config(), "g2")

    def test_set_selected_config_rejects_unknown_value(self):
        with tempfile.TemporaryDirectory() as directory:
            state = RuntimeState(Path(directory))
            with self.assertRaises(ValueError):
                state.set_selected_config("unknown")

    def test_set_selected_config_persists_valid_value(self):
        with tempfile.TemporaryDirectory() as directory:
            state = RuntimeState(Path(directory))
            state.set_selected_config("cf2")
            restored = RuntimeState(Path(directory))
            self.assertEqual(restored.get_selected_config(), "cf2")


if __name__ == "__main__":
    unittest.main()
