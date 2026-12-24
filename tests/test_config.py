"""设置持久化的容错测试。"""

import json
import tempfile
import unittest
from pathlib import Path

from purify.config import AppSettings, SettingsStore, _normalise


class SettingsTests(unittest.TestCase):
    def test_round_trip(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = SettingsStore(Path(tmp) / "settings.json")
            original = AppSettings(scale=1.25, x=-1200, y=40, auto_hide_fullscreen=False)
            self.assertTrue(store.save(original))
            self.assertEqual(store.load(), original)

    def test_missing_or_corrupt_file_falls_back(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = SettingsStore(Path(tmp) / "missing.json")
            self.assertEqual(store.load(), AppSettings())
            store.path.write_text("{not json", encoding="utf-8")
            self.assertEqual(store.load(), AppSettings())

    def test_normalise_rejects_bad_values(self):
        self.assertEqual(_normalise({"scale": "huge", "x": True, "y": 2}), AppSettings())
        self.assertEqual(_normalise([1, 2, 3]), AppSettings())
        self.assertEqual(_normalise({"scale": 9}).scale, 1.0)
        self.assertEqual(_normalise({"x": 10, "y": 20}), AppSettings(x=10, y=20))

    def test_save_uses_valid_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "nested" / "settings.json"
            store = SettingsStore(path)
            self.assertTrue(store.save(AppSettings(scale=0.75)))
            data = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(data["scale"], 0.75)


if __name__ == "__main__":
    unittest.main()
