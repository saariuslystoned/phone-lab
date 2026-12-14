import unittest
from pathlib import Path

from phonelab.displays import (
    Display,
    detect_posture,
    join,
    parse_dumpsys_display,
    parse_surfaceflinger,
    resolve_display,
)

FIX = Path(__file__).parent / "fixtures"
SF = (FIX / "surfaceflinger_display_id_fold_live.txt").read_text()
DD = (FIX / "dumpsys_display_fold_live_excerpt.txt").read_text()


class DisplayParsing(unittest.TestCase):
    def test_surfaceflinger_entries(self):
        sf = parse_surfaceflinger(SF)
        self.assertEqual([e["sf_id"] for e in sf],
                         ["4619827677550801152", "4619827677550801153", "11529215050245041331", "11529215047354549223"])
        self.assertEqual(sf[0]["unique_id"], "local:4619827677550801152")
        self.assertEqual(sf[3]["unique_id"], "virtual:com.android.shell,2000,Cua agent,89")
        self.assertEqual(sf[3]["name"], "Cua agent")

    def test_dumpsys_display_fields(self):
        dd = parse_dumpsys_display(DD)
        inner, outer = dd["local:4619827677550801152"], dd["local:4619827677550801153"]
        self.assertEqual((inner["logical_id"], inner["width"], inner["height"], inner["state"], inner["status_bar_px"]),
                         (0, 2076, 2152, "ON", 160))
        self.assertEqual((outer["logical_id"], outer["state"], outer["status_bar_px"]), (3, "OFF", 159))
        cua = dd["virtual:com.android.shell,2000,Cua agent,89"]
        self.assertEqual((cua["logical_id"], cua["width"], cua["height"], cua["owner"]), (98, 1080, 1920, "com.android.shell"))
        self.assertEqual(dd["virtual:com.android.shell,2000,studio.screen.sharing:0,88"]["logical_id"], 97)

    def test_logical_block_ignores_later_mDisplayId_lines(self):
        noisy = DD + "\n  mDisplayId=0\n  mBaseDisplayInfo=DisplayInfo{\"Bogus\", displayId 0, uniqueId \"local:999\"}\n" * 5
        self.assertNotIn("local:999", parse_dumpsys_display(noisy))

    def test_join_roles_and_order(self):
        displays = join(parse_surfaceflinger(SF), parse_dumpsys_display(DD))
        self.assertEqual([(d.name, d.logical_id, d.role) for d in displays],
                         [("Inner Display", 0, "human"), ("Outer Display", 3, "human"),
                          ("Cua agent", 98, "agent"), ("studio.screen.sharing:0", 97, "ignored")])
        cua = displays[2]
        self.assertEqual((cua.sf_id, cua.kind, cua.status_bar_px), ("11529215047354549223", "virtual", 0))
        self.assertEqual(displays[0].status_bar_px, 160)

    def test_join_unmatched_entry(self):
        sf = parse_surfaceflinger(SF) + [{"sf_id": "42", "kind": "virtual", "name": "Cua agent", "unique_id": "virtual:x,1,Cua agent,1"}]
        extra = [d for d in join(sf, parse_dumpsys_display(DD)) if d.sf_id == "42"][0]
        self.assertIsNone(extra.logical_id)
        self.assertEqual(extra.role, "agent")
        self.assertEqual(extra.panel_role, "agent")

    def test_display_viewport_active_and_panel_roles(self):
        dd = parse_dumpsys_display(DD)
        self.assertIs(dd["local:4619827677550801152"]["active"], True)
        self.assertIs(dd["local:4619827677550801153"]["active"], False)
        self.assertIsNone(dd["virtual:com.android.shell,2000,Cua agent,89"]["active"])

        displays = join(parse_surfaceflinger(SF), dd)
        self.assertEqual(
            [(d.name, d.panel_role, d.active) for d in displays],
            [
                ("Inner Display", "inner", True),
                ("Outer Display", "cover", False),
                ("Cua agent", "agent", None),
                ("studio.screen.sharing:0", "ignored", None),
            ],
        )

    def test_generic_foldable_names_fallback_to_area(self):
        sf = [
            {"sf_id": "10", "kind": "physical", "name": "Common Panel", "unique_id": "local:10"},
            {"sf_id": "11", "kind": "physical", "name": "Common Panel", "unique_id": "local:11"},
        ]
        dd = {
            "local:10": {"name": "Common Panel", "width": 1080, "height": 2364, "state": "OFF",
                         "owner": None, "status_bar_px": 100, "logical_id": 3, "active": False},
            "local:11": {"name": "Common Panel", "width": 2076, "height": 2152, "state": "ON",
                         "owner": None, "status_bar_px": 100, "logical_id": 0, "active": True},
        }
        displays = join(sf, dd)
        by_sf = {d.sf_id: d for d in displays}
        self.assertEqual(by_sf["11"].panel_role, "inner")
        self.assertEqual(by_sf["10"].panel_role, "cover")

    def test_detect_posture_variants(self):
        # Unfolded live fold fixture
        displays = join(parse_surfaceflinger(SF), parse_dumpsys_display(DD))
        posture = detect_posture(displays)
        self.assertTrue(posture["foldable"])
        self.assertEqual(posture["posture"], "unfolded")
        self.assertEqual(posture["active_panel"], "inner")
        self.assertEqual(posture["active_display"].logical_id, 0)

        # Folded: inner OFF, cover ON
        folded = [
            Display("1", "local:1", "Inner Display", "physical", 0, 2076, 2152, "OFF", None, 160, "human", False, "inner"),
            Display("2", "local:2", "Outer Display", "physical", 3, 1080, 2364, "ON", None, 159, "human", True, "cover"),
        ]
        p_folded = detect_posture(folded)
        self.assertEqual((p_folded["foldable"], p_folded["posture"], p_folded["active_panel"]), (True, "folded", "cover"))
        self.assertEqual(p_folded["active_display"].logical_id, 3)

        # Dual: both ON
        dual = [
            Display("1", "local:1", "Inner Display", "physical", 0, 2076, 2152, "ON", None, 160, "human", True, "inner"),
            Display("2", "local:2", "Outer Display", "physical", 3, 1080, 2364, "ON", None, 159, "human", True, "cover"),
        ]
        p_dual = detect_posture(dual)
        self.assertEqual((p_dual["foldable"], p_dual["posture"], p_dual["active_panel"]), (True, "dual", "inner"))

        # Off: both OFF
        off = [
            Display("1", "local:1", "Inner Display", "physical", 0, 2076, 2152, "OFF", None, 160, "human", False, "inner"),
            Display("2", "local:2", "Outer Display", "physical", 3, 1080, 2364, "OFF", None, 159, "human", False, "cover"),
        ]
        p_off = detect_posture(off)
        self.assertEqual((p_off["foldable"], p_off["posture"], p_off["active_panel"], p_off["active_display"]),
                         (True, "off", None, None))

        # Flat non-foldable (constructed without active/panel_role args for backward compat)
        slab = [Display("0", "local:0", "Built-in Screen", "physical", 0, 1080, 2400, "ON", None, 120, "human")]
        p_flat = detect_posture(slab)
        self.assertEqual((p_flat["foldable"], p_flat["posture"], p_flat["active_panel"]), (False, "flat", "primary"))
        self.assertEqual(p_flat["active_display"].sf_id, "0")

    def test_resolve_display_selectors(self):
        displays = join(parse_surfaceflinger(SF), parse_dumpsys_display(DD))
        self.assertEqual(resolve_display(displays, None).logical_id, 0)
        self.assertEqual(resolve_display(displays, "active").logical_id, 0)
        self.assertEqual(resolve_display(displays, "inner").logical_id, 0)
        self.assertEqual(resolve_display(displays, "cover").logical_id, 3)
        self.assertEqual(resolve_display(displays, "outer").logical_id, 3)
        self.assertEqual(resolve_display(displays, "agent").logical_id, 98)
        self.assertEqual(resolve_display(displays, 3).logical_id, 3)
        self.assertEqual(resolve_display(displays, "3").logical_id, 3)
        self.assertEqual(resolve_display(displays, "98").logical_id, 98)
        self.assertEqual(resolve_display(displays, "logical-98").logical_id, 98)
        self.assertEqual(resolve_display(displays, "4619827677550801153").logical_id, 3)

        # Folded device: None/'active' auto-picks cover without failing on OFF inner panel
        folded = [
            Display("1", "local:1", "Inner Display", "physical", 0, 2076, 2152, "OFF", None, 160, "human", False, "inner"),
            Display("2", "local:2", "Outer Display", "physical", 3, 1080, 2364, "ON", None, 159, "human", True, "cover"),
        ]
        self.assertEqual(resolve_display(folded, None).logical_id, 3)
        self.assertEqual(resolve_display(folded, "active").sf_id, "2")

        # All physical panels OFF raises ValueError for None/'active'
        all_off = [
            Display("1", "local:1", "Inner Display", "physical", 0, 2076, 2152, "OFF", None, 160, "human", False, "inner"),
            Display("2", "local:2", "Outer Display", "physical", 3, 1080, 2364, "OFF", None, 159, "human", False, "cover"),
        ]
        with self.assertRaises(ValueError):
            resolve_display(all_off, None)
        with self.assertRaises(ValueError):
            resolve_display(displays, "nonexistent")


if __name__ == "__main__":
    unittest.main()
