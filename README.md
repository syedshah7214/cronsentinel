<div align="center">

# 🕒 CronSentinel

**Find cron jobs that collide, overlap or break on daylight-saving days — and get a calmer schedule.**

`crontab + CRON_TZ` · `Kubernetes CronJob YAML` · `DST via zoneinfo` · `thundering-herd detection` · `greedy re-timing` · `CLI + API + dashboard`

![Dashboard](docs/screenshots/dashboard.png)

</div>

## The problem

Everyone writes `0 0 * * *`. A year later, 15 jobs start at midnight, the database and the batch host spike every
night, a job that takes 22 minutes runs every 20 and piles up, the ETL scheduled at 02:30 New York time silently
skips one day in March, and nobody notices that `0 0 30 2 *` never ran at all.

CronSentinel expands every schedule over a full week (and a year for DST and "never" checks) and reports:

| Finding | Meaning |
|---|---|
| `HERD` | many jobs start in the same minute (the thundering herd) |
| `OVERLAP` | a run is still going when the next run of the same job starts (no `flock` / `concurrencyPolicy: Forbid`) |
| `DST_SKIP` | the local time does not exist on a spring-forward day, so the run is skipped |
| `DST_DOUBLE` | the local time happens twice on a fall-back day (scheduler-dependent double run) |
| `NEVER` | the schedule never fires within a year |
| `EVERY_MINUTE` | 1,440 runs a day |

Then a **greedy optimiser** moves every job that fires at one fixed minute (in UTC, not pinned) to another minute
of the *same hour*, minimising peak concurrency first and same-minute starts second.

## Results on the bundled samples

| Sample | Jobs | Peak running | Starts in one minute | Highlights |
|---|---:|---|---|---|
| `company-crontab.txt` | 18 | **16 → 7** | **14 → 4** | 2 overlapping jobs, `30 Feb` never runs, 1,440 health pings a day |
| `k8s-cronjobs.yaml` | 8 | **6 → 3** | **5 → 1** | 02:30 New York ETL skipped on 2027-03-14, London job may double on 2027-10-31, 75-min job every hour |

## Quick start

```bash
cd backend
python -m venv .venv && source .venv/bin/activate      # Windows: .venv\Scripts\activate
pip install -r requirements-dev.txt
uvicorn cronsentinel.api:app --port 8402              # dashboard: http://localhost:8402
```

### CLI

```bash
python -m cronsentinel check cronsentinel/samples/company-crontab.txt
kubectl get cronjobs -A -o yaml | python -m cronsentinel check - --fail-on high
python -m cronsentinel check crontab.txt --format json --start 2026-12-07
```

Exit codes: `0` ok · `1` findings at/above `--fail-on` · `2` invalid input.

Metadata the analyser understands:

```cron
CRON_TZ=Europe/Berlin
# name=db-backup duration=40m pin
0 2 * * * /opt/backup.sh
```

```yaml
metadata:
  annotations:
    cronsentinel.io/duration: "50m"
    cronsentinel.io/pin: "true"
spec:
  schedule: "30 2 * * *"
  timeZone: America/New_York
  concurrencyPolicy: Forbid
```

### API

| Method | Path | |
|---|---|---|
| GET | `/api/samples` | bundled examples |
| POST | `/api/check` | `{text, start?: "YYYY-MM-DD"}` → findings, heatmaps, plan |

## How it works

- **Parser** — 5-field cron with lists, ranges, steps, month/day names, `@daily`-style macros and the Vixie-cron rule that day-of-month and day-of-week are OR-ed when both are restricted.
- **Expansion** — runs are generated per local day and converted to UTC with `zoneinfo`; non-existent local times are dropped.
- **Load profile** — a difference array over 10,080 minutes gives concurrency per minute in O(runs).
- **DST** — offset changes over the next year are found per zone; a job is flagged when its hour falls into the missing or repeated hour.

## Quality

pytest (parser edge cases, OR-rule, never-firing, DST transitions, both samples, CLI exit codes, API limits) — 96 % coverage. ruff, pip-audit, Dependabot.

## Honest limits

- Durations are what you annotate (default 5 min); CronSentinel does not measure real run times.
- The optimiser only shifts minutes inside the same hour and leaves non-UTC and pinned jobs alone.
- Samples are illustrative, not from a real company.

## Author

**Masum Ali** — Cloud & DevOps · [github.com/syedshah7214](https://github.com/syedshah7214) · MIT License
