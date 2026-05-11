import unittest
from datetime import datetime, timezone

from srt import (
    AWAKE_VALUE,
    ASLEEP_PREFIX,
    SleepSample,
    group_episodes,
    recommendation,
    reassessment_due,
    split_main_sleep_and_naps,
)


def dt(hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 5, 1, hour, minute, tzinfo=timezone.utc)


class SleepRestrictionTests(unittest.TestCase):
    def test_recommendation_thresholds(self) -> None:
        self.assertEqual(recommendation(360, 90.0, 15, 15, 300)[0], 375)
        self.assertEqual(recommendation(360, 85.0, 15, 15, 300)[0], 360)
        self.assertEqual(recommendation(360, 79.9, 15, 15, 300)[0], 345)
        self.assertEqual(recommendation(300, 70.0, 15, 15, 300)[0], 300)

    def test_reassessment_due_after_fourth_weekly_upload(self) -> None:
        self.assertFalse(reassessment_due(3))
        self.assertTrue(reassessment_due(4))
        self.assertTrue(reassessment_due(5))

    def test_grouping_and_main_sleep_selection(self) -> None:
        samples = [
            SleepSample(dt(1), dt(3), ASLEEP_PREFIX + "Core", "watch"),
            SleepSample(dt(3), dt(3, 10), AWAKE_VALUE, "watch"),
            SleepSample(dt(3, 10), dt(7), ASLEEP_PREFIX + "REM", "watch"),
            SleepSample(dt(14), dt(14, 30), ASLEEP_PREFIX + "Core", "watch"),
        ]

        episodes = group_episodes(samples, max_gap_minutes=120)
        main, naps = split_main_sleep_and_naps(episodes, min_main_tst_minutes=120)

        self.assertEqual(len(main), 1)
        self.assertEqual(round(main[0].tst_minutes), 350)
        self.assertEqual(round(main[0].tib_minutes), 360)
        self.assertEqual(len(naps), 1)


if __name__ == "__main__":
    unittest.main()
