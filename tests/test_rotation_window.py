from __future__ import annotations

import unittest
from datetime import datetime
from zoneinfo import ZoneInfo

from app.main import Manager


TAIPEI = ZoneInfo("Asia/Taipei")


class AutomaticRotationWindowTests(unittest.TestCase):
    def test_window_opens_at_0815_taipei(self):
        before = datetime(2026, 12, 6, 8, 14, 59, tzinfo=TAIPEI)
        opening = datetime(2026, 12, 6, 8, 15, 0, tzinfo=TAIPEI)
        self.assertFalse(Manager.rotation_window_open(before))
        self.assertTrue(Manager.rotation_window_open(opening))

    def test_window_remains_open_through_2359(self):
        last_second = datetime(2026, 12, 6, 23, 59, 59, tzinfo=TAIPEI)
        midnight = datetime(2026, 12, 7, 0, 0, 0, tzinfo=TAIPEI)
        self.assertTrue(Manager.rotation_window_open(last_second))
        self.assertFalse(Manager.rotation_window_open(midnight))

    def test_next_window_start_is_today_before_0815(self):
        now = datetime(2026, 12, 6, 2, 0, 0, tzinfo=TAIPEI)
        expected = (6 * 60 + 15) * 60
        self.assertEqual(Manager.seconds_until_rotation_window(now), expected)

    def test_next_window_start_rolls_to_tomorrow_after_window(self):
        now = datetime(2026, 12, 6, 18, 0, 0, tzinfo=TAIPEI)
        expected = (14 * 60 + 15) * 60
        self.assertEqual(Manager.seconds_until_rotation_window(now), expected)


if __name__ == "__main__":
    unittest.main()
