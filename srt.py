#!/usr/bin/env python3
"""Sleep restriction therapy CLI for Apple Health exports."""

from __future__ import annotations

import argparse
import json
import sys
import zipfile
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import BinaryIO, Iterable, Iterator
from xml.etree import ElementTree


SLEEP_TYPE = "HKCategoryTypeIdentifierSleepAnalysis"
ASLEEP_PREFIX = "HKCategoryValueSleepAnalysisAsleep"
AWAKE_VALUE = "HKCategoryValueSleepAnalysisAwake"
IN_BED_VALUE = "HKCategoryValueSleepAnalysisInBed"

DEFAULT_STATE = ".srt-state.json"
DEFAULT_MIN_TIB_MINUTES = 5 * 60
DEFAULT_REASSESS_WEEK = 4
REASSESSMENT_MESSAGE = (
    "Week 4 reached. Reassess whether sleep duration, daytime functioning, "
    "and sleep satisfaction are adequate before continuing weekly titration."
)


@dataclass(frozen=True)
class SleepSample:
    start: datetime
    end: datetime
    value: str
    source: str

    @property
    def duration_minutes(self) -> float:
        return (self.end - self.start).total_seconds() / 60.0

    @property
    def is_asleep(self) -> bool:
        return self.value.startswith(ASLEEP_PREFIX)

    @property
    def is_awake(self) -> bool:
        return self.value == AWAKE_VALUE

    @property
    def is_in_bed(self) -> bool:
        return self.value == IN_BED_VALUE


@dataclass
class SleepEpisode:
    start: datetime
    end: datetime
    samples: list[SleepSample] = field(default_factory=list)

    @property
    def sleep_date(self) -> date:
        return self.end.date()

    @property
    def span_minutes(self) -> float:
        return (self.end - self.start).total_seconds() / 60.0

    @property
    def tst_minutes(self) -> float:
        return union_duration_minutes(
            (sample.start, sample.end) for sample in self.samples if sample.is_asleep
        )

    def tst_minutes_between(self, start: datetime, end: datetime) -> float:
        return clipped_union_duration_minutes(
            ((sample.start, sample.end) for sample in self.samples if sample.is_asleep),
            start,
            end,
        )

    @property
    def awake_minutes(self) -> float:
        return union_duration_minutes(
            (sample.start, sample.end) for sample in self.samples if sample.is_awake
        )

    @property
    def in_bed_minutes(self) -> float:
        return union_duration_minutes(
            (sample.start, sample.end) for sample in self.samples if sample.is_in_bed
        )

    @property
    def tib_minutes(self) -> float:
        # Modern Apple Watch exports often have stage samples without an InBed
        # record. The episode span is the closest diary-style time-in-bed proxy.
        return self.span_minutes

    @property
    def efficiency(self) -> float:
        if self.tib_minutes <= 0:
            return 0.0
        return self.tst_minutes / self.tib_minutes * 100.0

    @property
    def source_names(self) -> list[str]:
        return sorted({sample.source for sample in self.samples if sample.source})


@dataclass(frozen=True)
class PeriodStats:
    start_date: date
    end_date: date
    days_requested: int
    rows: list[SleepEpisode]
    missing_dates: list[date]
    naps: list[SleepEpisode]

    @property
    def observed_nights(self) -> int:
        return len(self.rows)

    @property
    def avg_tst_minutes(self) -> float:
        return mean_minutes(row.tst_minutes for row in self.rows)

    @property
    def avg_tib_minutes(self) -> float:
        return mean_minutes(row.tib_minutes for row in self.rows)

    @property
    def efficiency(self) -> float:
        if self.avg_tib_minutes <= 0:
            return 0.0
        return self.avg_tst_minutes / self.avg_tib_minutes * 100.0


@dataclass(frozen=True)
class TitrationMetrics:
    avg_tst_minutes: float
    avg_tib_minutes: float
    efficiency: float
    method: str
    skipped_nights: int = 0


def parse_apple_date(raw: str) -> datetime:
    return datetime.strptime(raw, "%Y-%m-%d %H:%M:%S %z")


def parse_clock(raw: str) -> time:
    try:
        hour, minute = raw.split(":", 1)
        return time(int(hour), int(minute))
    except ValueError as exc:
        raise argparse.ArgumentTypeError("expected HH:MM") from exc


def parse_minutes(raw: str) -> int:
    text = raw.strip().lower()
    if text.endswith("m"):
        return int(text[:-1])
    if ":" in text:
        hours, minutes = text.split(":", 1)
        return int(hours) * 60 + int(minutes)
    if text.endswith("h"):
        return round(float(text[:-1]) * 60)
    return round(float(text) * 60)


def format_hm(minutes: float) -> str:
    total = int(round(minutes))
    hours, mins = divmod(total, 60)
    return f"{hours}h {mins:02d}m"


def format_clock(value: time) -> str:
    return value.strftime("%I:%M %p").lstrip("0")


def format_dt_clock(value: datetime) -> str:
    return value.strftime("%I:%M %p").lstrip("0")


def bedtime_for(wake: time, tib_minutes: int) -> time:
    anchor = datetime.combine(date(2000, 1, 2), wake)
    return (anchor - timedelta(minutes=tib_minutes)).time()


def bedtime_datetime_for(sleep_date: date, wake: time, tib_minutes: int, tzinfo) -> datetime:
    wake_dt = datetime.combine(sleep_date, wake).replace(tzinfo=tzinfo)
    return wake_dt - timedelta(minutes=tib_minutes)


def date_range(start: date, end: date) -> list[date]:
    count = (end - start).days + 1
    return [start + timedelta(days=i) for i in range(count)]


def mean_minutes(values: Iterable[float]) -> float:
    items = list(values)
    if not items:
        return 0.0
    return sum(items) / len(items)


def union_duration_minutes(intervals: Iterable[tuple[datetime, datetime]]) -> float:
    merged: list[list[datetime]] = []
    for start, end in sorted(intervals, key=lambda item: item[0]):
        if end <= start:
            continue
        if not merged or start > merged[-1][1]:
            merged.append([start, end])
        elif end > merged[-1][1]:
            merged[-1][1] = end
    return sum((end - start).total_seconds() / 60.0 for start, end in merged)


def clipped_union_duration_minutes(
    intervals: Iterable[tuple[datetime, datetime]],
    start_bound: datetime,
    end_bound: datetime,
) -> float:
    clipped = []
    for start, end in intervals:
        clipped_start = max(start, start_bound)
        clipped_end = min(end, end_bound)
        if clipped_end > clipped_start:
            clipped.append((clipped_start, clipped_end))
    return union_duration_minutes(clipped)


@contextmanager
def open_export_xml(path: Path) -> Iterator[BinaryIO]:
    if path.is_dir():
        candidates = [
            path / "apple_health_export" / "export.xml",
            path / "export.xml",
        ]
        for candidate in candidates:
            if candidate.exists():
                with candidate.open("rb") as handle:
                    yield handle
                return
        raise FileNotFoundError(f"could not find export.xml in {path}")

    if path.suffix.lower() == ".zip":
        with zipfile.ZipFile(path) as archive:
            names = archive.namelist()
            export_name = next(
                (name for name in names if name.endswith("/export.xml") or name == "export.xml"),
                None,
            )
            if not export_name:
                raise FileNotFoundError(f"could not find export.xml in {path}")
            with archive.open(export_name) as handle:
                yield handle
        return

    with path.open("rb") as handle:
        yield handle


def latest_export_in(cwd: Path) -> Path:
    candidates = sorted(
        [path for path in cwd.iterdir() if path.suffix.lower() == ".zip"],
        key=lambda path: path.stat().st_mtime,
        reverse=True,
    )
    if not candidates:
        raise FileNotFoundError("no .zip Apple Health export found in the current folder")
    return candidates[0]


def parse_sleep_samples(path: Path, source_filter: str | None = None) -> list[SleepSample]:
    samples: list[SleepSample] = []
    with open_export_xml(path) as handle:
        context = ElementTree.iterparse(handle, events=("end",))
        for _, elem in context:
            tag = elem.tag.rsplit("}", 1)[-1]
            if tag != "Record":
                elem.clear()
                continue

            attrs = elem.attrib
            if attrs.get("type") == SLEEP_TYPE:
                source = attrs.get("sourceName", "")
                if source_filter and source_filter.lower() not in source.lower():
                    elem.clear()
                    continue

                value = attrs.get("value", "")
                start_raw = attrs.get("startDate")
                end_raw = attrs.get("endDate")
                if value and start_raw and end_raw:
                    start = parse_apple_date(start_raw)
                    end = parse_apple_date(end_raw)
                    if end > start:
                        samples.append(SleepSample(start, end, value, source))

            elem.clear()
    return samples


def group_episodes(samples: list[SleepSample], max_gap_minutes: int) -> list[SleepEpisode]:
    episodes: list[SleepEpisode] = []
    max_gap = timedelta(minutes=max_gap_minutes)
    for sample in sorted(samples, key=lambda item: (item.start, item.end)):
        if not episodes or sample.start - episodes[-1].end > max_gap:
            episodes.append(SleepEpisode(sample.start, sample.end, [sample]))
            continue

        episode = episodes[-1]
        episode.samples.append(sample)
        if sample.end > episode.end:
            episode.end = sample.end
        if sample.start < episode.start:
            episode.start = sample.start
    return episodes


def split_main_sleep_and_naps(
    episodes: list[SleepEpisode],
    min_main_tst_minutes: int,
) -> tuple[list[SleepEpisode], list[SleepEpisode]]:
    by_date: dict[date, list[SleepEpisode]] = {}
    naps: list[SleepEpisode] = []
    for episode in episodes:
        if episode.tst_minutes <= 0:
            continue
        by_date.setdefault(episode.sleep_date, []).append(episode)

    main: list[SleepEpisode] = []
    for sleep_day, day_episodes in sorted(by_date.items()):
        eligible = [
            episode for episode in day_episodes if episode.tst_minutes >= min_main_tst_minutes
        ]
        pool = eligible or day_episodes
        selected = max(pool, key=lambda episode: episode.tst_minutes)
        main.append(selected)
        naps.extend(episode for episode in day_episodes if episode is not selected)
    return main, sorted(naps, key=lambda episode: episode.start)


def stats_for_period(
    main: list[SleepEpisode],
    naps: list[SleepEpisode],
    days: int,
    end_date: date | None,
) -> PeriodStats:
    if not main:
        raise ValueError("no sleep episodes found")

    last_date = end_date or max(row.sleep_date for row in main)
    start_date = last_date - timedelta(days=days - 1)
    wanted = set(date_range(start_date, last_date))
    rows = [row for row in main if row.sleep_date in wanted]
    observed = {row.sleep_date for row in rows}
    missing = [day for day in date_range(start_date, last_date) if day not in observed]
    period_naps = [nap for nap in naps if nap.sleep_date in wanted]
    return PeriodStats(start_date, last_date, days, rows, missing, period_naps)


def recommendation(
    current_tib_minutes: int,
    efficiency: float,
    increase_minutes: int,
    decrease_minutes: int,
    min_tib_minutes: int,
) -> tuple[int, str]:
    if efficiency >= 90.0:
        return current_tib_minutes + increase_minutes, f"increase by {increase_minutes} minutes"
    if efficiency < 80.0:
        new_tib = max(current_tib_minutes - decrease_minutes, min_tib_minutes)
        if new_tib == current_tib_minutes:
            return new_tib, "hold at the 5-hour safety floor"
        return new_tib, f"decrease by {current_tib_minutes - new_tib} minutes"
    return current_tib_minutes, "hold"


def titration_metrics(
    stats: PeriodStats,
    tib_source: str,
    prescribed_tib_minutes: int,
    wake: time | None = None,
) -> TitrationMetrics:
    avg_tst = stats.avg_tst_minutes
    skipped_nights = 0

    if tib_source == "prescribed":
        avg_tib = float(prescribed_tib_minutes)
        method = "your current prescribed time in bed"
    elif tib_source == "detected":
        avg_tib = stats.avg_tib_minutes
        method = "Apple Watch detected sleep span"
    elif tib_source == "actual":
        if wake is None:
            raise ValueError("actual TIB source requires a wake time")

        tib_values: list[float] = []
        tst_values: list[float] = []
        for row in stats.rows:
            bedtime = bedtime_datetime_for(
                row.sleep_date,
                wake,
                prescribed_tib_minutes,
                row.end.tzinfo,
            )
            tib_minutes = (row.end - bedtime).total_seconds() / 60.0
            if tib_minutes <= 0:
                skipped_nights += 1
                continue
            tib_values.append(tib_minutes)
            tst_values.append(row.tst_minutes_between(bedtime, row.end))

        if not tib_values:
            raise ValueError("no valid actual time-in-bed rows found")

        avg_tib = mean_minutes(tib_values)
        avg_tst = mean_minutes(tst_values)
        method = "prescribed bedtime to Apple Watch sleep episode end"
    else:
        raise ValueError(f"unknown TIB source: {tib_source}")

    efficiency = avg_tst / avg_tib * 100.0 if avg_tib > 0 else 0.0
    return TitrationMetrics(avg_tst, avg_tib, efficiency, method, skipped_nights)


def reassessment_due(week: int, reassess_week: int = DEFAULT_REASSESS_WEEK) -> bool:
    return week >= reassess_week


def decision_reason(efficiency: float, action: str) -> str:
    if efficiency >= 90.0:
        return f"{efficiency:.1f}% is at least 90%, so the app will {action}."
    if efficiency < 80.0:
        return f"{efficiency:.1f}% is below 80%, so the app will {action}."
    return f"{efficiency:.1f}% is between 80% and 90%, so the app will {action}."


def print_episode_table(rows: list[SleepEpisode]) -> None:
    if not rows:
        print("No nightly sleep rows in this period.")
        return

    print("Nightly main sleep")
    print("date        watch start  watch end  asleep   watch span  efficiency")
    for row in rows:
        print(
            f"{row.sleep_date.isoformat()}  "
            f"{format_dt_clock(row.start):>11}  "
            f"{format_dt_clock(row.end):>9}  "
            f"{format_hm(row.tst_minutes):>7}  "
            f"{format_hm(row.tib_minutes):>10}  "
            f"{row.efficiency:9.1f}%"
        )


def print_period_stats(stats: PeriodStats) -> None:
    print_episode_table(stats.rows)
    print()
    print("Apple Watch span: first detected sleep-stage time through last detected sleep-stage time.")
    print(
        f"Period: {stats.start_date.isoformat()} through {stats.end_date.isoformat()} "
        f"({stats.observed_nights}/{stats.days_requested} nights observed)"
    )
    print(f"Average time asleep: {format_hm(stats.avg_tst_minutes)}")
    print(f"Average Apple Watch sleep span: {format_hm(stats.avg_tib_minutes)}")
    print(f"Apple Watch sleep efficiency estimate: {stats.efficiency:.1f}%")
    if stats.missing_dates:
        missing = ", ".join(day.isoformat() for day in stats.missing_dates)
        print(f"Missing sleep dates: {missing}")
    if stats.naps:
        nap_minutes = sum(nap.tst_minutes for nap in stats.naps)
        print(f"Possible naps excluded from main sleep: {len(stats.naps)} ({format_hm(nap_minutes)})")


def print_watch_reference(stats: PeriodStats) -> None:
    print("Apple Watch details for checking only")
    print_episode_table(stats.rows)
    print()
    print("Apple Watch span means first detected sleep-stage time through last detected sleep-stage time.")
    print("This span is not used as time in bed for the therapy decision.")
    print(f"Average Apple Watch sleep span: {format_hm(stats.avg_tib_minutes)}")
    print(f"Apple Watch sleep efficiency estimate: {stats.efficiency:.1f}%")
    if stats.missing_dates:
        missing = ", ".join(day.isoformat() for day in stats.missing_dates)
        print(f"Missing sleep dates: {missing}")
    if stats.naps:
        nap_minutes = sum(nap.tst_minutes for nap in stats.naps)
        print(f"Possible naps excluded from main sleep: {len(stats.naps)} ({format_hm(nap_minutes)})")


def period_to_json(stats: PeriodStats) -> dict[str, object]:
    return {
        "start_date": stats.start_date.isoformat(),
        "end_date": stats.end_date.isoformat(),
        "days_requested": stats.days_requested,
        "observed_nights": stats.observed_nights,
        "average_tst_minutes": round(stats.avg_tst_minutes, 1),
        "average_tib_minutes": round(stats.avg_tib_minutes, 1),
        "sleep_efficiency": round(stats.efficiency, 1),
        "missing_dates": [day.isoformat() for day in stats.missing_dates],
        "naps_excluded": len(stats.naps),
        "nights": [
            {
                "date": row.sleep_date.isoformat(),
                "start": row.start.isoformat(),
                "end": row.end.isoformat(),
                "tst_minutes": round(row.tst_minutes, 1),
                "tib_minutes": round(row.tib_minutes, 1),
                "sleep_efficiency": round(row.efficiency, 1),
                "sources": row.source_names,
            }
            for row in stats.rows
        ],
    }


def load_state(path: Path) -> dict[str, object]:
    with path.open("r", encoding="utf-8") as handle:
        return json.load(handle)


def save_state(path: Path, state: dict[str, object]) -> None:
    with path.open("w", encoding="utf-8") as handle:
        json.dump(state, handle, indent=2)
        handle.write("\n")


def state_schedule(
    wake: time,
    tib_minutes: int,
    week: int,
    action: str,
    stats: PeriodStats,
    avg_tib_minutes: float | None = None,
    avg_tst_minutes: float | None = None,
    efficiency: float | None = None,
    tib_source: str | None = None,
    skipped_nights: int = 0,
) -> dict[str, object]:
    bedtime = bedtime_for(wake, tib_minutes)
    avg_tst = stats.avg_tst_minutes if avg_tst_minutes is None else avg_tst_minutes
    avg_tib = stats.avg_tib_minutes if avg_tib_minutes is None else avg_tib_minutes
    sleep_efficiency = stats.efficiency if efficiency is None else efficiency
    entry: dict[str, object] = {
        "week": week,
        "action": action,
        "period_start": stats.start_date.isoformat(),
        "period_end": stats.end_date.isoformat(),
        "observed_nights": stats.observed_nights,
        "average_tst_minutes": round(avg_tst, 1),
        "average_tib_minutes": round(avg_tib, 1),
        "sleep_efficiency": round(sleep_efficiency, 1),
        "prescribed_tib_minutes": tib_minutes,
        "bedtime": bedtime.strftime("%H:%M"),
        "wake_time": wake.strftime("%H:%M"),
        "created_at": datetime.now().astimezone().isoformat(timespec="seconds"),
    }
    if tib_source:
        entry["tib_source"] = tib_source
        entry["detected_average_tib_minutes"] = round(stats.avg_tib_minutes, 1)
        entry["detected_sleep_efficiency"] = round(stats.efficiency, 1)
    if skipped_nights:
        entry["titration_skipped_nights"] = skipped_nights
    return entry


def print_schedule(wake: time, tib_minutes: int) -> None:
    bedtime = bedtime_for(wake, tib_minutes)
    print(f"Prescribed time in bed: {format_hm(tib_minutes)}")
    print(f"Recommended schedule: {format_clock(bedtime)} - {format_clock(wake)}")


def format_schedule(wake: time, tib_minutes: int) -> str:
    bedtime = bedtime_for(wake, tib_minutes)
    return f"{format_clock(bedtime)} - {format_clock(wake)}"


def format_titration_method(tib_source: str, wake: time, tib_minutes: int, method: str) -> str:
    if tib_source == "actual":
        return f"{format_clock(bedtime_for(wake, tib_minutes))} to Apple Watch sleep episode end"
    if tib_source == "prescribed":
        return f"{format_schedule(wake, tib_minutes)}, {method}"
    return method


def build_stats_from_args(args: argparse.Namespace) -> tuple[Path, PeriodStats]:
    export_path = Path(args.export) if args.export else latest_export_in(Path.cwd())
    samples = parse_sleep_samples(export_path, args.source)
    episodes = group_episodes(samples, args.episode_gap_minutes)
    main, naps = split_main_sleep_and_naps(episodes, args.min_main_tst_minutes)
    stats = stats_for_period(main, naps, args.days, args.end_date)
    return export_path, stats


def cmd_summary(args: argparse.Namespace) -> int:
    export_path, stats = build_stats_from_args(args)
    if args.json:
        print(json.dumps({"export": str(export_path), **period_to_json(stats)}, indent=2))
        return 0

    print(f"Export: {export_path}")
    print_period_stats(stats)
    return 0


def cmd_init(args: argparse.Namespace) -> int:
    export_path, stats = build_stats_from_args(args)
    initial_tib = max(int(round(stats.avg_tst_minutes)), args.min_tib_minutes)

    state = {
        "version": 1,
        "wake_time": args.wake_time.strftime("%H:%M"),
        "current_tib_minutes": initial_tib,
        "week": 0,
        "export": str(export_path),
        "history": [
            state_schedule(args.wake_time, initial_tib, 0, "initialize", stats),
        ],
    }

    if args.json:
        print(json.dumps({"export": str(export_path), "state": state, **period_to_json(stats)}, indent=2))
    else:
        print(f"Export: {export_path}")
        print_period_stats(stats)
        print()
        print("Initial sleep restriction prescription")
        print_schedule(args.wake_time, initial_tib)
        print(f"State file: {args.state}")
        print("Safety: do not drive or do hazardous work if sleepy; avoid naps unless safety requires it.")

    if not args.dry_run:
        save_state(args.state, state)
    return 0


def cmd_week(args: argparse.Namespace) -> int:
    export_path, stats = build_stats_from_args(args)

    if args.current_tib is not None:
        current_tib = args.current_tib
        wake = args.wake_time or time(6, 30)
        state: dict[str, object] = {
            "version": 1,
            "wake_time": wake.strftime("%H:%M"),
            "current_tib_minutes": current_tib,
            "week": 0,
            "history": [],
        }
    else:
        state = load_state(args.state)
        current_tib = int(state["current_tib_minutes"])
        wake = args.wake_time or parse_clock(str(state["wake_time"]))

    metrics = titration_metrics(
        stats,
        args.tib_source,
        current_tib,
        wake,
    )
    new_tib, action = recommendation(
        current_tib,
        metrics.efficiency,
        args.increase_minutes,
        args.decrease_minutes,
        args.min_tib_minutes,
    )
    week = int(state.get("week", 0)) + 1
    entry = state_schedule(
        wake,
        new_tib,
        week,
        action,
        stats,
        avg_tib_minutes=metrics.avg_tib_minutes,
        avg_tst_minutes=metrics.avg_tst_minutes,
        efficiency=metrics.efficiency,
        tib_source=args.tib_source,
        skipped_nights=metrics.skipped_nights,
    )
    entry["previous_tib_minutes"] = current_tib
    entry["reassessment_due"] = reassessment_due(week, args.reassess_week)
    if entry["reassessment_due"]:
        entry["reassessment_message"] = REASSESSMENT_MESSAGE

    state["wake_time"] = wake.strftime("%H:%M")
    state["current_tib_minutes"] = new_tib
    state["week"] = week
    state["export"] = str(export_path)
    history = list(state.get("history", []))
    history.append(entry)
    state["history"] = history

    if args.json:
        print(
            json.dumps(
                {
                    "export": str(export_path),
                    "action": action,
                    "previous_tib_minutes": current_tib,
                    "new_tib_minutes": new_tib,
                    "tib_source": args.tib_source,
                    "titration_average_tst_minutes": round(metrics.avg_tst_minutes, 1),
                    "titration_average_tib_minutes": round(metrics.avg_tib_minutes, 1),
                    "titration_sleep_efficiency": round(metrics.efficiency, 1),
                    "titration_skipped_nights": metrics.skipped_nights,
                    "detected_average_tib_minutes": round(stats.avg_tib_minutes, 1),
                    "detected_sleep_efficiency": round(stats.efficiency, 1),
                    "reassessment_due": entry["reassessment_due"],
                    "reassessment_message": entry.get("reassessment_message"),
                    "state": state,
                    **period_to_json(stats),
                },
                indent=2,
            )
        )
    else:
        print(f"Export: {export_path}")
        print(
            f"Period checked: {stats.start_date.isoformat()} through {stats.end_date.isoformat()} "
            f"({stats.observed_nights}/{stats.days_requested} nights observed)"
        )
        print()
        print("Weekly sleep restriction decision")
        print(f"Average time Apple Watch marked as asleep: {format_hm(metrics.avg_tst_minutes)}")
        print(
            "Time in bed used for the decision: "
            f"{format_hm(metrics.avg_tib_minutes)} "
            f"({format_titration_method(args.tib_source, wake, current_tib, metrics.method)})"
        )
        print(
            "Sleep efficiency calculation: "
            f"{format_hm(metrics.avg_tst_minutes)} asleep / "
            f"{format_hm(metrics.avg_tib_minutes)} in bed = "
            f"{metrics.efficiency:.1f}%"
        )
        print(f"Decision: {decision_reason(metrics.efficiency, action)}")
        if metrics.skipped_nights:
            print(f"Skipped invalid actual time-in-bed nights: {metrics.skipped_nights}")
        print(f"Previous prescribed time in bed: {format_hm(current_tib)}")
        print_schedule(wake, new_tib)
        if entry["reassessment_due"]:
            print(f"Reassessment: {REASSESSMENT_MESSAGE}")
        print()
        print_watch_reference(stats)
        print(f"State file: {args.state}")
        print("Safety: do not drive or do hazardous work if sleepy; avoid naps unless safety requires it.")

    if not args.dry_run:
        save_state(args.state, state)
    return 0


def add_common(parser: argparse.ArgumentParser, default_days: int) -> None:
    parser.add_argument(
        "export",
        nargs="?",
        help="Apple Health export zip, export.xml, or extracted export folder. Defaults to newest .zip here.",
    )
    parser.add_argument("--days", type=int, default=default_days, help=f"number of sleep dates to use (default: {default_days})")
    parser.add_argument("--end-date", type=date.fromisoformat, help="last sleep date to include, YYYY-MM-DD")
    parser.add_argument("--source", help="only include sleep records whose sourceName contains this text")
    parser.add_argument("--episode-gap-minutes", type=int, default=120, help="gap allowed inside one sleep episode")
    parser.add_argument("--min-main-tst-minutes", type=int, default=120, help="minimum TST for a main sleep candidate")
    parser.add_argument("--json", action="store_true", help="print machine-readable JSON")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Sleep restriction therapy calculations from Apple Health sleep exports.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    summary = subparsers.add_parser("summary", help="summarize nightly sleep from an export")
    add_common(summary, default_days=14)
    summary.set_defaults(func=cmd_summary)

    init = subparsers.add_parser("init", help="create the initial sleep restriction prescription")
    add_common(init, default_days=14)
    init.add_argument("--wake-time", type=parse_clock, required=True, help="fixed daily wake time, HH:MM")
    init.add_argument("--state", type=Path, default=Path(DEFAULT_STATE), help=f"state JSON to write (default: {DEFAULT_STATE})")
    init.add_argument("--min-tib-minutes", type=int, default=DEFAULT_MIN_TIB_MINUTES, help="minimum prescribed TIB safety floor")
    init.add_argument("--dry-run", action="store_true", help="do not write the state file")
    init.set_defaults(func=cmd_init)

    week = subparsers.add_parser("week", help="apply the weekly titration rule")
    add_common(week, default_days=7)
    week.add_argument("--state", type=Path, default=Path(DEFAULT_STATE), help=f"state JSON to read/write (default: {DEFAULT_STATE})")
    week.add_argument("--wake-time", type=parse_clock, help="override fixed daily wake time, HH:MM")
    week.add_argument("--current-tib", type=parse_minutes, help="current prescription if not using a state file, e.g. 6:15 or 6.25")
    week.add_argument(
        "--tib-source",
        choices=("actual", "prescribed", "detected"),
        default="actual",
        help="TIB denominator for weekly titration; actual uses prescribed bedtime through Apple Watch sleep episode end",
    )
    week.add_argument("--increase-minutes", type=int, default=15, help="increase when SE is at least 90%%")
    week.add_argument("--decrease-minutes", type=int, default=15, help="decrease when SE is below 80%%")
    week.add_argument("--min-tib-minutes", type=int, default=DEFAULT_MIN_TIB_MINUTES, help="minimum prescribed TIB safety floor")
    week.add_argument("--reassess-week", type=int, default=DEFAULT_REASSESS_WEEK, help="weekly upload number that triggers reassessment notice")
    week.add_argument("--dry-run", action="store_true", help="do not write the state file")
    week.set_defaults(func=cmd_week)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except (FileNotFoundError, KeyError, ValueError, zipfile.BadZipFile) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
