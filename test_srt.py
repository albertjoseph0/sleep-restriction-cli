import unittest
from datetime import date, datetime, time, timezone

from srt import (
    AWAKE_VALUE,
    ASLEEP_PREFIX,
    PeriodStats,
    SleepEpisode,
    SleepSample,
    build_parser,
    decision_reason,
    group_episodes,
    recommendation,
    reassessment_due,
    split_main_sleep_and_naps,
    stats_for_period,
    titration_metrics,
)


def dt(hour: int, minute: int = 0, day: int = 1) -> datetime:
    return datetime(2026, 5, day, hour, minute, tzinfo=timezone.utc)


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

    def test_decision_reason_explains_threshold(self) -> None:
        self.assertIn("at least 90%", decision_reason(94.9, "increase by 15 minutes"))
        self.assertIn("below 80%", decision_reason(79.9, "decrease by 15 minutes"))
        self.assertIn("between 80% and 90%", decision_reason(85.0, "hold"))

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

    def test_titration_can_use_prescribed_tib(self) -> None:
        samples = [
            SleepSample(dt(0), dt(6), ASLEEP_PREFIX + "Core", "watch"),
        ]
        episodes = group_episodes(samples, max_gap_minutes=120)
        main, naps = split_main_sleep_and_naps(episodes, min_main_tst_minutes=120)
        stats = stats_for_period(main, naps, 1, main[0].sleep_date)

        metrics = titration_metrics(stats, "prescribed", 420)

        self.assertEqual(metrics.avg_tib_minutes, 420)
        self.assertAlmostEqual(metrics.efficiency, 360 / 420 * 100)
        self.assertEqual(metrics.method, "your current prescribed time in bed")

    def test_week_defaults_to_actual_tib_source(self) -> None:
        parser = build_parser()
        args = parser.parse_args(["week", "export.zip", "--current-tib", "6:30"])

        self.assertEqual(args.tib_source, "actual")

    def test_actual_titration_uses_prescribed_bedtime_to_watch_end(self) -> None:
        samples = [
            SleepSample(dt(0, 15), dt(6, 15), ASLEEP_PREFIX + "Core", "watch"),
        ]
        episodes = group_episodes(samples, max_gap_minutes=120)
        main, naps = split_main_sleep_and_naps(episodes, min_main_tst_minutes=120)
        stats = stats_for_period(main, naps, 1, main[0].sleep_date)

        metrics = titration_metrics(stats, "actual", 390, time(6, 30))

        self.assertEqual(metrics.avg_tib_minutes, 375)
        self.assertEqual(metrics.avg_tst_minutes, 360)
        self.assertAlmostEqual(metrics.efficiency, 360 / 375 * 100)
        self.assertEqual(metrics.method, "prescribed bedtime to Apple Watch sleep episode end")

    def test_actual_titration_clips_sleep_before_prescribed_bedtime(self) -> None:
        start = datetime(2026, 4, 30, 23, 50, tzinfo=timezone.utc)
        end = dt(6, 15)
        row = SleepEpisode(
            start,
            end,
            [SleepSample(start, end, ASLEEP_PREFIX + "Core", "watch")],
        )
        stats = PeriodStats(date(2026, 5, 1), date(2026, 5, 1), 1, [row], [], [])

        metrics = titration_metrics(stats, "actual", 390, time(6, 30))

        self.assertEqual(metrics.avg_tib_minutes, 375)
        self.assertEqual(metrics.avg_tst_minutes, 375)
        self.assertAlmostEqual(metrics.efficiency, 100.0)

    def test_detected_titration_still_uses_watch_span(self) -> None:
        samples = [
            SleepSample(dt(0, 15), dt(6, 15), ASLEEP_PREFIX + "Core", "watch"),
        ]
        episodes = group_episodes(samples, max_gap_minutes=120)
        main, naps = split_main_sleep_and_naps(episodes, min_main_tst_minutes=120)
        stats = stats_for_period(main, naps, 1, main[0].sleep_date)

        metrics = titration_metrics(stats, "detected", 390, time(6, 30))

        self.assertEqual(metrics.avg_tib_minutes, 360)
        self.assertAlmostEqual(metrics.efficiency, 100.0)

    def test_actual_titration_skips_non_positive_rows(self) -> None:
        invalid = SleepEpisode(
            dt(4, 30),
            dt(5),
            [SleepSample(dt(4, 30), dt(5), ASLEEP_PREFIX + "Core", "watch")],
        )
        valid = SleepEpisode(
            dt(5, 45, day=2),
            dt(6, 15, day=2),
            [SleepSample(dt(5, 45, day=2), dt(6, 15, day=2), ASLEEP_PREFIX + "Core", "watch")],
        )
        stats = PeriodStats(date(2026, 5, 1), date(2026, 5, 2), 2, [invalid, valid], [], [])

        metrics = titration_metrics(stats, "actual", 60, time(6, 30))

        self.assertEqual(metrics.skipped_nights, 1)
        self.assertEqual(metrics.avg_tib_minutes, 45)
        self.assertEqual(metrics.avg_tst_minutes, 30)


if __name__ == "__main__":
    unittest.main()
