"""Maximum available night candidate uses exact outage boundaries."""
import sys
from pathlib import Path
import unittest
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "apps/heating_ai"))
from heating_stability import full_night_variant


class FullNightVariantTests(unittest.TestCase):
    def test_preserve_outside_and_subtract_outages(self):
        self.assertEqual(full_night_variant(((100, 200), (1200, 1800), (5000, 6000)),
                         1000, 5000, [{"start": 1900, "end": 2500},
                                      {"start": 2400, "end": 3000}]),
                         ((100, 200), (1000, 1900), (3000, 6000)))

    def test_no_available_window(self):
        self.assertEqual(full_night_variant((), 1000, 5000,
                         [{"start": 0, "end": 6000}]), ())

    def test_full_available_window(self):
        self.assertEqual(full_night_variant(((1200, 1800), (3000, 4000)),
                         1000, 5000, []), ((1000, 5000),))


if __name__ == "__main__":
    unittest.main()
