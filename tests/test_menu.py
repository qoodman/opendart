import unittest

import dart_web as w


class T(unittest.TestCase):
    def test_every_idea_tab_in_exactly_one_section(self):
        keys = [k for _, ks in w.IDEA_SECTIONS for k in ks]
        self.assertEqual(sorted(keys), sorted(w.IDEA_TABS))

    def test_every_market_screen_in_exactly_one_group(self):
        keys = [k for _, ks in w.MARKET_GROUPS for k in ks]
        self.assertEqual(sorted(keys), sorted(w._MARKET_NAMES))
        self.assertEqual(list(w.MARKET_HUB), keys)

    def test_hub_row_marks_active(self):
        h = w.hub_tabs_row("/bigmoney")
        self.assertIn("지금", h)
        self.assertIn("위험 대비", h)
        self.assertIn('<b class="chip"', h)
        self.assertEqual(w.hub_tabs_row("/nope"), "")


if __name__ == "__main__":
    unittest.main()
