"""Unit tests for phonelab.uiautomator XML parsing, fallback, zero-width stripping, and cleanup."""
from __future__ import annotations

import unittest

from phonelab.adb import AdbError
from phonelab.marks import select
from phonelab.uiautomator import (
    UiautomatorDumper,
    UiautomatorError,
    dump_uiautomator_tree,
    parse_bounds,
    parse_uiautomator_xml,
)

SAMPLE_XML = """<?xml version='1.0' encoding='UTF-8' standalone='yes' ?>
<hierarchy rotation="0">
  <node index="0" text="" resource-id="" class="android.widget.FrameLayout" package="com.example.app" content-desc="" checkable="false" checked="false" clickable="false" enabled="true" focusable="false" focused="false" scrollable="false" long-clickable="false" password="false" selected="false" bounds="[0,0][1080,1920]">
    <node index="0" text="Launch\u200b App\ufeff" resource-id="com.example.app:id/launch_btn" class="android.widget.Button" package="com.example.app" content-desc="Start\u200c\u200d" checkable="false" checked="false" clickable="true" enabled="true" focusable="true" focused="true" scrollable="false" long-clickable="true" editable="false" bounds="[40,200][1040,320]" />
    <node index="1" text="" resource-id="com.example.app:id/input" class="android.widget.EditText" package="com.example.app" content-desc="Name field" checkable="false" checked="false" clickable="true" enabled="true" focusable="true" focused="false" scrollable="false" long-clickable="false" editable="true" bounds="[40,360,1040,460]" />
  </node>
</hierarchy>
"""

MALFORMED_DUAL_QUOTE_XML = """
WARNING: some header noise
<hierarchy rotation="0">
  <node index="0" text="" class="android.widget.FrameLayout" package="com.example.app" bounds='[0,0][1080,1920]'>
    <node index="0" text="Click "OK" & Continue >" resource-id='com.example.app:id/ok_btn' class='android.widget.Button' package="com.example.app" content-desc='Accept "Terms"' clickable='true' enabled='true' focusable='true' editable='false' checkable='false' long-clickable='false' bounds='[100,800][500,900]' />
  </node>
"""


class FakeAdb:
    def __init__(self, xml_text: str = SAMPLE_XML, *, fail_cat: bool = False, dump_out: str = "UI hierchary dumped to: /data/local/tmp/phonelab_a11y.xml\n"):
        self.xml_text = xml_text
        self.fail_cat = fail_cat
        self.dump_out = dump_out
        self.calls: list[tuple[str, ...]] = []
        self.serial = "SECRET_SERIAL_99"

    def redact(self, text: str) -> str:
        return text.replace(self.serial, "<serial>")

    def shell(self, *args: str, timeout: float = 15) -> str:
        self.calls.append(tuple(args))
        if args[0] == "uiautomator":
            return self.dump_out
        if args[0] == "cat":
            if self.fail_cat:
                raise AdbError(f"cat failed on {self.serial}")
            return self.xml_text
        if args[0] == "rm":
            return ""
        return ""


class UiautomatorTests(unittest.TestCase):
    def test_parse_bounds_variants(self):
        self.assertEqual(parse_bounds("[0,60][1080,1920]"), [0, 60, 1080, 1920])
        self.assertEqual(parse_bounds("[10,20,300,400]"), [10, 20, 300, 400])
        self.assertEqual(parse_bounds("[-10,0][50,100]"), [-10, 0, 50, 100])
        self.assertIsNone(parse_bounds("invalid"))

    def test_et_parse_and_zero_width_stripping_and_refs(self):
        tree = parse_uiautomator_xml(SAMPLE_XML, logical_id=2)
        self.assertTrue(tree["ok"])
        self.assertEqual(tree["source"], "uiautomator")
        self.assertEqual(tree["display_id"], 2)
        self.assertEqual(len(tree["nodes"]), 3)

        btn = tree["nodes"][1]
        self.assertEqual(btn["text"], "Launch App")
        self.assertEqual(btn["desc"], "Start")
        self.assertEqual(btn["id"], "com.example.app:id/launch_btn")
        self.assertTrue(btn["clickable"])
        self.assertTrue(btn["long_clickable"])
        self.assertFalse(btn["editable"])
        self.assertEqual(btn["bounds"], [40, 200, 1040, 320])
        self.assertEqual(btn["parent"], 0)
        self.assertTrue(btn["ref"])

        edit = tree["nodes"][2]
        self.assertTrue(edit["editable"])
        self.assertEqual(edit["bounds"], [40, 360, 1040, 460])
        self.assertEqual(tree["refs"]["count"], 2)

        marks = select(tree)
        self.assertEqual([m["label"] for m in marks], ["Launch App", "Name field"])

    def test_dual_quote_regex_fallback_on_malformed_xml(self):
        tree = parse_uiautomator_xml(MALFORMED_DUAL_QUOTE_XML, logical_id=0)
        self.assertTrue(tree["ok"])
        self.assertEqual(tree["source"], "uiautomator")
        self.assertEqual(len(tree["nodes"]), 2)
        btn = tree["nodes"][1]
        self.assertEqual(btn["parent"], 0)
        self.assertEqual(btn["depth"], 1)
        self.assertEqual(btn["text"], 'Click "OK" & Continue >')
        self.assertEqual(btn["desc"], 'Accept "Terms"')
        self.assertEqual(btn["id"], "com.example.app:id/ok_btn")
        self.assertEqual(btn["bounds"], [100, 800, 500, 900])
        self.assertTrue(btn["clickable"])
        self.assertTrue(btn["ref"])

    def test_dump_uiautomator_tree_always_cleans_device_temp_file(self):
        adb = FakeAdb()
        tree = dump_uiautomator_tree(adb, logical_id=0, device_path="/data/local/tmp/test_a11y.xml")
        self.assertTrue(tree["ok"])
        self.assertEqual(adb.calls, [
            ("uiautomator", "dump", "/data/local/tmp/test_a11y.xml"),
            ("cat", "/data/local/tmp/test_a11y.xml"),
            ("rm", "-f", "/data/local/tmp/test_a11y.xml"),
        ])

        adb_fail = FakeAdb(fail_cat=True)
        with self.assertRaises(UiautomatorError) as ctx:
            dump_uiautomator_tree(adb_fail, device_path="/data/local/tmp/test_a11y.xml")
        self.assertNotIn("SECRET_SERIAL_99", str(ctx.exception))
        self.assertIn(("rm", "-f", "/data/local/tmp/test_a11y.xml"), adb_fail.calls)

    def test_uiautomator_dumper_adapter(self):
        dumper = UiautomatorDumper(FakeAdb(fail_cat=True))
        self.assertTrue(dumper.start()["ok"])
        reply = dumper.tree(0)
        self.assertFalse(reply["ok"])
        self.assertNotIn("SECRET_SERIAL_99", reply["error"])
        dumper.stop()


if __name__ == "__main__":
    unittest.main()
