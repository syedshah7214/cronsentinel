"""Find cron problems before they page someone — and propose a calmer schedule.

Input: a crontab (with optional `# duration=15m` and `# pin` comments, `CRON_TZ=`)
or Kubernetes CronJob YAML (spec.schedule, spec.timeZone, spec.concurrencyPolicy and
the annotation `cronsentinel.io/duration`).

Findings
  HERD          many jobs start in the same minute (the classic "everything at 00:00")
  OVERLAP       a run is still going when the next run of the same job starts
  DST_SKIP      the job's local time does not exist on a spring-forward day (it silently skips)
  DST_DOUBLE    the job's local time happens twice on a fall-back day (it runs twice)
  NEVER         the schedule never fires within a year (e.g. 30 February)
  EVERY_MINUTE  runs 1,440 times a day
Optimiser
  Re-times jobs that fire at a single fixed minute (not pinned) to another minute of the
  same hour, greedily minimising peak concurrency, then start collisions.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml

from .cron import Cron, CronError

WEEK = 7 * 1440
MAX_JOBS = 300
DUR_RE = re.compile(r"duration\s*[=:]\s*(\d+)\s*(s|m|h)?", re.I)
NAME_RE = re.compile(r"name\s*[=:]\s*([\w.-]+)", re.I)


@dataclass
class Job:
    name: str
    schedule: str
    cron: Cron
    duration_min: int = 5
    tz: str = "UTC"
    pinned: bool = False
    concurrency_policy: str = "Allow"
    command: str = ""
    source_line: int = 0
    runs: list[datetime] = field(default_factory=list)


def _duration(text: str, default: int = 5) -> int:
    m = DUR_RE.search(text or "")
    if not m:
        return default
    n, unit = int(m.group(1)), (m.group(2) or "m").lower()
    minutes = n / 60 if unit == "s" else n * 60 if unit == "h" else n
    return max(1, min(int(round(minutes)), 24 * 60))


def _check_tz(tz: str) -> str:
    try:
        ZoneInfo(tz)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise CronError(f"unknown time zone '{tz}'") from exc
    return tz


def parse_crontab(text: str) -> list[Job]:
    jobs: list[Job] = []
    tz = "UTC"
    pending_comment = ""
    for n, raw in enumerate(text.splitlines(), start=1):
        line = raw.strip()
        if not line:
            pending_comment = ""
            continue
        if line.startswith("#"):
            pending_comment += " " + line[1:]
            continue
        if m := re.match(r"^(CRON_TZ|TZ)\s*=\s*(\S+)$", line):
            tz = _check_tz(m.group(2))
            continue
        if re.match(r"^[A-Z_][A-Z0-9_]*\s*=", line):
            continue  # other environment lines (SHELL=, PATH=, MAILTO=)
        body, _, trailing = line.partition(" #")
        meta = pending_comment + " " + trailing
        pending_comment = ""
        if body.startswith("@"):
            sched, _, cmd = body.partition(" ")
        else:
            parts = body.split(None, 5)
            if len(parts) < 6:
                raise CronError(f"line {n}: expected 5 schedule fields and a command")
            sched, cmd = " ".join(parts[:5]), parts[5]
        try:
            cron = Cron.parse(sched)
        except CronError as exc:
            raise CronError(f"line {n}: {exc}") from exc
        nm = NAME_RE.search(meta)
        name = (
            nm.group(1)
            if nm
            else re.sub(r"[^\w.-]+", "-", cmd.split()[0].split("/")[-1])[:40]
            if cmd.strip()
            else f"job-{n}"
        )
        jobs.append(
            Job(
                name=name,
                schedule=sched,
                cron=cron,
                duration_min=_duration(meta),
                tz=tz,
                pinned="pin" in meta.lower().split(),
                concurrency_policy="Forbid" if "flock" in cmd else "Allow",
                command=cmd.strip()[:200],
                source_line=n,
            )
        )
    return _dedupe(jobs)


def parse_k8s(text: str) -> list[Job]:
    jobs = []
    try:
        docs = list(yaml.safe_load_all(text))
    except yaml.YAMLError as exc:
        raise CronError("invalid YAML") from exc
    for d in docs:
        items = d.get("items", []) if isinstance(d, dict) and d.get("kind") == "List" else [d]
        for doc in items:
            if not isinstance(doc, dict) or doc.get("kind") != "CronJob":
                continue
            spec = doc.get("spec") or {}
            meta = doc.get("metadata") or {}
            ann = meta.get("annotations") or {}
            sched = str(spec.get("schedule", ""))
            name = str(meta.get("name", f"cronjob-{len(jobs) + 1}"))
            try:
                cron = Cron.parse(sched)
            except CronError as exc:
                raise CronError(f"CronJob {name}: {exc}") from exc
            jobs.append(
                Job(
                    name=name,
                    schedule=sched,
                    cron=cron,
                    duration_min=_duration(f"duration={ann.get('cronsentinel.io/duration', '5m')}"),
                    tz=_check_tz(str(spec.get("timeZone") or "UTC")),
                    pinned=str(ann.get("cronsentinel.io/pin", "")).lower() == "true",
                    concurrency_policy=str(spec.get("concurrencyPolicy", "Allow")),
                    command="",
                )
            )
    if not jobs:
        raise CronError("no CronJob objects found")
    return _dedupe(jobs)


def _dedupe(jobs: list[Job]) -> list[Job]:
    if not jobs:
        raise CronError("no jobs found")
    if len(jobs) > MAX_JOBS:
        raise CronError(f"at most {MAX_JOBS} jobs")
    seen: dict[str, int] = {}
    for j in jobs:
        if j.name in seen:
            seen[j.name] += 1
            j.name = f"{j.name}-{seen[j.name]}"
        else:
            seen[j.name] = 1
    return jobs


def parse_any(text: str) -> tuple[str, list[Job]]:
    if re.search(r"^\s*kind:\s*CronJob\s*$", text, re.M):
        return "kubernetes", parse_k8s(text)
    return "crontab", parse_crontab(text)


# ---------------------------------------------------------------- time handling


def _local_runs(job: Job, start_utc: datetime, days: int) -> list[datetime]:
    """Fire times as UTC datetimes for a job whose schedule is in job.tz."""
    tz = ZoneInfo(job.tz)
    local_start = start_utc.astimezone(tz).replace(tzinfo=None) - timedelta(days=1)
    out = []
    for t in job.cron.runs(local_start, local_start + timedelta(days=days + 2)):
        aware = t.replace(tzinfo=tz)
        # skip non-existent local times (spring forward): round-trip changes the wall clock
        if aware.astimezone(UTC).astimezone(tz).replace(tzinfo=None) != t:
            continue
        u = aware.astimezone(UTC)
        if start_utc <= u < start_utc + timedelta(days=days):
            out.append(u)
    return sorted(out)


def dst_transitions(tz_name: str, start: datetime, days: int = 366) -> list[dict]:
    tz = ZoneInfo(tz_name)
    out = []
    prev = start.astimezone(tz).utcoffset()
    t = start
    end = start + timedelta(days=days)
    while t < end:
        nxt = t + timedelta(hours=1)
        off = nxt.astimezone(tz).utcoffset()
        if off != prev:
            local = nxt.astimezone(tz)
            delta = (off - prev).total_seconds() / 60
            out.append(
                {
                    "kind": "spring-forward" if delta > 0 else "fall-back",
                    "date": local.date().isoformat(),
                    # spring-forward: the hour before the jump does not exist; fall-back: the new hour repeats
                    "local_hour": (local - timedelta(minutes=delta)).hour if delta > 0 else local.hour,
                    "minutes": abs(int(delta)),
                }
            )
            prev = off
        t = nxt
    return out


# ---------------------------------------------------------------- analysis


def _profile(
    jobs: list[Job], start: datetime, skip: str | None = None, override: dict | None = None
) -> tuple[list[int], list[list[str]]]:
    diff = [0] * (WEEK + 1)
    starts: list[list[str]] = [[] for _ in range(WEEK)]
    for j in jobs:
        if j.name == skip:
            continue
        runs = override[j.name] if override and j.name in override else j.runs
        for r in runs:
            m = int((r - start).total_seconds() // 60)
            starts[m].append(j.name)
            diff[m] += 1
            diff[min(WEEK, m + j.duration_min)] -= 1
    load, cur = [], 0
    for i in range(WEEK):
        cur += diff[i]
        load.append(cur)
    return load, starts


def _herds(starts: list[list[str]], njobs: int) -> list[dict]:
    need = max(3, round(njobs * 0.15))
    by_minute: dict[int, dict] = {}
    for m, names in enumerate(starts):
        if len(names) >= need:
            h = by_minute.setdefault(m % 1440, {"minute_of_day": m % 1440, "jobs": set(), "days": 0, "max": 0})
            h["jobs"].update(names)
            h["days"] += 1
            h["max"] = max(h["max"], len(names))
    out = [{**h, "jobs": sorted(h["jobs"])} for h in by_minute.values()]
    return sorted(out, key=lambda h: (-h["max"], h["minute_of_day"]))


def _hhmm(minute_of_day: int) -> str:
    return f"{minute_of_day // 60:02d}:{minute_of_day % 60:02d}"


def analyze(text: str, start: datetime | None = None, optimise: bool = True) -> dict:
    if not text.strip():
        raise CronError("input is empty")
    if len(text) > 1_000_000:
        raise CronError("input is larger than 1 MB")
    fmt, jobs = parse_any(text)
    if start is None:
        today = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
        start = today + timedelta(days=(7 - today.weekday()) % 7 or 7)  # next Monday 00:00 UTC
    for j in jobs:
        j.runs = _local_runs(j, start, 7)

    findings: list[dict] = []
    for j in jobs:
        if not j.runs and not _local_runs(j, start, 366):
            findings.append(
                {
                    "kind": "NEVER",
                    "severity": "high",
                    "job": j.name,
                    "detail": f"`{j.schedule}` never fires within a year.",
                }
            )
        if len(j.cron.minutes) == 60 and len(j.cron.hours) == 24:
            findings.append(
                {
                    "kind": "EVERY_MINUTE",
                    "severity": "medium",
                    "job": j.name,
                    "detail": "Runs 1,440 times a day — consider a queue or a longer interval.",
                }
            )
        if len(j.runs) >= 2 and j.concurrency_policy == "Allow":
            gap = min((b - a).total_seconds() / 60 for a, b in zip(j.runs, j.runs[1:], strict=False))
            if j.duration_min > gap:
                findings.append(
                    {
                        "kind": "OVERLAP",
                        "severity": "high",
                        "job": j.name,
                        "detail": f"Takes {j.duration_min} min but runs every {int(gap)} min — runs pile up. "
                        "Use concurrencyPolicy: Forbid (Kubernetes) or flock (crontab), or a longer interval.",
                    }
                )
        if j.tz != "UTC":
            for tr in dst_transitions(j.tz, start, 366):
                affected = tr["local_hour"] in j.cron.hours
                day = datetime.fromisoformat(tr["date"])
                if affected and j.cron.matches(day.replace(hour=tr["local_hour"], minute=min(j.cron.minutes))):
                    kind = "DST_SKIP" if tr["kind"] == "spring-forward" else "DST_DOUBLE"
                    what = "does not exist" if kind == "DST_SKIP" else "happens twice"
                    findings.append(
                        {
                            "kind": kind,
                            "severity": "medium",
                            "job": j.name,
                            "detail": f"On {tr['date']} ({j.tz}) {_hhmm(tr['local_hour'] * 60)}–{_hhmm(tr['local_hour'] * 60 + 59)} "
                            f"{what}; this job {'is skipped' if kind == 'DST_SKIP' else 'may run twice (scheduler-dependent)'}. Schedule it outside 01:00–03:00 local or in UTC.",
                        }
                    )

    load, starts = _profile(jobs, start)
    herds = _herds(starts, len(jobs))
    for h in herds[:5]:
        findings.append(
            {
                "kind": "HERD",
                "severity": "medium" if h["max"] < 6 else "high",
                "job": None,
                "detail": f"Up to {h['max']} jobs start together at {_hhmm(h['minute_of_day'])} UTC ({h['days']} day(s) a week): {', '.join(h['jobs'][:8])}{'…' if len(h['jobs']) > 8 else ''}",
            }
        )
    sev_rank = {"high": 0, "medium": 1, "low": 2}
    findings.sort(key=lambda f: (sev_rank[f["severity"]], f["kind"]))

    result = {
        "format": fmt,
        "window_start": start.isoformat(),
        "jobs": [
            {
                "name": j.name,
                "schedule": j.schedule,
                "tz": j.tz,
                "duration_min": j.duration_min,
                "pinned": j.pinned,
                "policy": j.concurrency_policy,
                "runs_per_week": len(j.runs),
                "next_runs": [r.isoformat() for r in j.runs[:3]],
                "command": j.command,
                "movable": j.cron.fixed_minute and not j.pinned,
            }
            for j in jobs
        ],
        "findings": findings,
        "peak": {
            "concurrency": max(load),
            "at": _hhmm(load.index(max(load)) % 1440),
            "day": load.index(max(load)) // 1440,
        },
        "max_starts_same_minute": max(len(s) for s in starts),
        "heatmap": _heatmap(load),
        "day_profile": [max(load[d * 1440 + m] for d in range(7)) for m in range(0, 1440, 5)],
    }
    if optimise:
        result["plan"] = _optimise(jobs, start, load)
        result["plan"]["max_starts_before"] = result["max_starts_same_minute"]
    return result


def _heatmap(load: list[int]) -> list[list[int]]:
    """7 days × 24 hours, max concurrency in each hour."""
    return [[max(load[d * 1440 + h * 60 : d * 1440 + h * 60 + 60]) for h in range(24)] for d in range(7)]


def _shift(runs: list[datetime], new_minute: int) -> list[datetime]:
    return [r.replace(minute=new_minute) for r in runs]


def _optimise(jobs: list[Job], start: datetime, load_before: list[int]) -> dict:
    movable = [j for j in jobs if j.cron.fixed_minute and not j.pinned and j.tz == "UTC" and j.runs]
    fixed_override: dict[str, list[datetime]] = {}
    base_jobs = [j for j in jobs if j not in movable]
    load, starts = _profile(base_jobs, start)
    order = sorted(movable, key=lambda j: -(j.duration_min * len(j.runs)))
    changes = []
    for j in order:
        best = None
        for minute in range(60):
            shifted = _shift(j.runs, minute)
            peak = 0
            collide = 0
            sq = 0
            for r in shifted:
                m = int((r - start).total_seconds() // 60)
                end = min(WEEK, m + j.duration_min)
                seg = load[m:end] or [0]
                peak = max(peak, max(seg) + 1)
                sq += sum(2 * v + 1 for v in seg)
                collide += len(starts[m])
            moved = minute != next(iter(j.cron.minutes))
            key = (peak, collide, sq, moved, minute % 5 == 0, minute)
            if best is None or key < best[0]:
                best = (key, minute, shifted)
        _, minute, shifted = best
        for r in shifted:
            m = int((r - start).total_seconds() // 60)
            for i in range(m, min(WEEK, m + j.duration_min)):
                load[i] += 1
            starts[m].append(j.name)
        fixed_override[j.name] = shifted
        old_min = next(iter(j.cron.minutes))
        if minute != old_min:
            parts = j.cron.expr.split() if not j.schedule.startswith("@") else _macro_fields(j.schedule)
            parts[0] = str(minute)
            changes.append(
                {
                    "job": j.name,
                    "before": j.schedule,
                    "after": " ".join(parts),
                    "minute_before": old_min,
                    "minute_after": minute,
                }
            )
    after_starts = max(len(s) for s in starts)
    return {
        "movable_jobs": len(movable),
        "changes": sorted(changes, key=lambda c: c["job"]),
        "peak_before": max(load_before),
        "peak_after": max(load),
        "max_starts_before": None,
        "max_starts_after": after_starts,
        "heatmap_after": _heatmap(load),
        "day_profile_after": [max(load[d * 1440 + m] for d in range(7)) for m in range(0, 1440, 5)],
        "note": "Only jobs with one fixed minute, in UTC and not pinned are moved, and only within the same hour.",
    }


def _macro_fields(sched: str) -> list[str]:
    from .cron import MACROS

    return MACROS[sched.lower()].split()
