# Sleep Restriction Therapy CLI

This CLI reads Apple Health sleep data from an export zip, `export.xml`, or an extracted
Apple Health export folder. It streams the XML directly, so you do not need to unzip the
large export first.

The tool follows the local `sleep-restriction-therapy-algo.txt` rules:

- initial prescription = average time asleep, with a 5-hour minimum
- fixed wake time
- bedtime = wake time minus prescribed time in bed
- weekly titration:
  - sleep efficiency >= 90%: increase time in bed by 15 minutes
  - sleep efficiency < 80%: decrease time in bed by 15 minutes, never below 5 hours
  - sleep efficiency from 80% to 90%: hold

Apple Watch exports commonly contain sleep stages but no explicit `InBed` record. For
those exports, the CLI uses Apple Watch sleep stages for time asleep. For weekly
decisions, it assumes you got into bed at the prescribed bedtime and uses the Apple
Watch main sleep episode end as the automated out-of-bed proxy.

## Usage

Show the last 14 nights in the newest `.zip` in this folder:

```bash
./srt.py summary
```

Show the last 7 nights from a specific export:

```bash
./srt.py summary export-5-4.zip --days 7
```

Create the initial prescription and write `.srt-state.json`:

```bash
./srt.py init export-5-4.zip --wake-time 06:30 --days 14
```

Apply the weekly titration rule using the state file:

```bash
./srt.py week export-5-4.zip
```

The weekly output shows the therapy calculation explicitly:

```text
average time asleep / actual time in bed = sleep efficiency
```

By default, actual time in bed means prescribed bedtime through Apple Watch sleep
episode end. You can override the denominator with `--tib-source prescribed` to use
the full prescribed window, or `--tib-source detected` to use the Apple Watch sleep
span from first detected sleep-stage time through last detected sleep-stage time.

Keep running `week` once per new weekly export. On the 4th weekly upload after
initialization, the CLI prints a reassessment notice and records it in
`.srt-state.json`.

Preview without writing state:

```bash
./srt.py week export-5-4.zip --dry-run
```

If multiple sleep sources overlap, filter to one source:

```bash
./srt.py summary export-5-4.zip --source "Apple Watch"
```

Use `--json` on any command for machine-readable output.

## Safety

Sleep restriction can cause daytime sleepiness. Do not drive or do hazardous work when
sleepy, and discuss this plan with a clinician if you have safety-sensitive work,
bipolar disorder risk, seizure disorder, or other relevant medical concerns.
