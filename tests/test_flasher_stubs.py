import base64
import json
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from esptool.loader import StubFlasher
from esptool.util import FatalError

from src.bootstrap import _bundled_stubs


class FlasherStubTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(__file__).resolve().parents[1] / "src/assets/esp-flasher-stub"
        self.upstream = Path(StubFlasher.STUB_DIR)
        self.original = StubFlasher._get_json_path
        self.enter_patch("STUB_SUBDIRS", ["2", "1"])
        self.enter_patch("STUB_VERSION_EXPLICIT", False)

    def enter_patch(self, name, value):
        change = patch.object(StubFlasher, name, value)
        change.start()
        self.addCleanup(change.stop)

    @staticmethod
    def target(name):
        return SimpleNamespace(CHIP_NAME=name, STUB_CLASS=SimpleNamespace(
            stub_json_name=lambda _: name
        ))

    def test_all_official_v2_images_and_plugins_load(self):
        names = {p.name for p in self.root.glob("*.json")}
        self.assertEqual(len(names), 15)
        self.assertEqual(names, {p.name for p in (self.upstream / "2").glob("*.json")})
        with _bundled_stubs():
            for name in sorted(names):
                with self.subTest(name=name):
                    raw = json.loads((self.root / name).read_bytes())
                    stub = StubFlasher(self.target(name))
                    self.assertEqual(stub.text, base64.b64decode(raw["text"]))
                    self.assertEqual(stub.entry, raw["entry"])
                    for plugin, data in raw.get("plugins", {}).items():
                        loaded = StubFlasher(self.target(name), [plugin])
                        self.assertIn((data["text_start"], base64.b64decode(data["text"])),
                                      loaded.plugin_segments)
        self.assertIs(StubFlasher._get_json_path, self.original)

    def test_explicit_versions_and_legacy_fallback(self):
        with _bundled_stubs():
            StubFlasher.set_stub_subdir("1")
            legacy = json.loads((self.upstream / "1/esp32.json").read_bytes())
            self.assertEqual(StubFlasher(self.target("esp32.json")).text,
                             base64.b64decode(legacy["text"]))
            self.assertTrue(StubFlasher(self.target("esp32h21.json"), ["spi"]).plugin_segments)
            StubFlasher.set_stub_subdir("2")
            self.assertTrue(StubFlasher(self.target("esp32h2.json"), ["spi"]).plugin_segments)

    def test_invalid_image_is_rejected_before_loading(self):
        with _bundled_stubs(), patch.object(Path, "read_bytes", return_value=b"corrupt"):
            with self.assertRaisesRegex(FatalError, "checksum"):
                StubFlasher(self.target("esp32.json"))
