"""Cron expression parsing and schedule expansion (Vixie-cron semantics).

Supports: lists (1,5), ranges (1-5), steps (*/15, 10-50/10), month/day names,
@yearly @monthly @weekly @daily @midnight @hourly, and the classic day-of-month /
day-of-week OR rule (if both are restricted, a match on either fires the job).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

MACROS = {
    "@yearly": "0 0 1 1 *",
    "@annually": "0 0 1 1 *",
    "@monthly": "0 0 1 * *",
    "@weekly": "0 0 * * 0",
    "@daily": "0 0 * * *",
    "@midnight": "0 0 * * *",
    "@hourly": "0 * * * *",
}
MONTHS = {m: i for i, m in enumerate(["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], start=1)}
DAYS = {d: i for i, d in enumerate(["sun", "mon", "tue", "wed", "thu", "fri", "sat"])}
FIELDS = [
    ("minute", 0, 59, {}),
    ("hour", 0, 23, {}),
    ("day", 1, 31, {}),
    ("month", 1, 12, MONTHS),
    ("weekday", 0, 7, DAYS),
]


class CronError(ValueError):
    pass


def _value(tok: str, names: dict, lo: int, hi: int, field: str) -> int:
    t = tok.lower()
    if t in names:
        return names[t]
    if not t.isdigit():
        raise CronError(f"{field}: '{tok}' is not a number")
    v = int(t)
    if not lo <= v <= hi:
        raise CronError(f"{field}: {v} is outside {lo}-{hi}")
    return v


def _field(spec: str, field: str, lo: int, hi: int, names: dict) -> set[int]:
    out: set[int] = set()
    for part in spec.split(","):
        if not part:
            raise CronError(f"{field}: empty list item")
        base, _, step_s = part.partition("/")
        step = 1
        if step_s:
            if not step_s.isdigit() or int(step_s) == 0:
                raise CronError(f"{field}: invalid step '{step_s}'")
            step = int(step_s)
        if base == "*":
            a, b = lo, hi
        elif "-" in base:
            x, y = base.split("-", 1)
            a, b = _value(x, names, lo, hi, field), _value(y, names, lo, hi, field)
            if a > b:
                raise CronError(f"{field}: range {a}-{b} is reversed")
        else:
            a = _value(base, names, lo, hi, field)
            b = hi if step_s else a
        out.update(range(a, b + 1, step))
    return out


@dataclass(frozen=True)
class Cron:
    expr: str
    minutes: frozenset
    hours: frozenset
    days: frozenset
    months: frozenset
    weekdays: frozenset
    dom_restricted: bool
    dow_restricted: bool

    @classmethod
    def parse(cls, expr: str) -> Cron:
        raw = expr.strip()
        spec = MACROS.get(raw.lower(), raw)
        if raw.lower() == "@reboot":
            raise CronError("@reboot has no schedule to analyse")
        parts = spec.split()
        if len(parts) != 5:
            raise CronError(f"expected 5 fields, got {len(parts)}: '{raw}'")
        sets = [_field(p, name, lo, hi, names) for p, (name, lo, hi, names) in zip(parts, FIELDS, strict=True)]
        wd = {0 if d == 7 else d for d in sets[4]}
        return cls(
            raw,
            frozenset(sets[0]),
            frozenset(sets[1]),
            frozenset(sets[2]),
            frozenset(sets[3]),
            frozenset(wd),
            parts[2] != "*",
            parts[4] != "*",
        )

    def matches(self, t: datetime) -> bool:
        if t.minute not in self.minutes or t.hour not in self.hours or t.month not in self.months:
            return False
        dom = t.day in self.days
        dow = (t.isoweekday() % 7) in self.weekdays
        if self.dom_restricted and self.dow_restricted:
            return dom or dow
        return dom and dow

    def runs(self, start: datetime, end: datetime) -> list[datetime]:
        """All fire times in [start, end), stepping by day then by matching hour/minute (fast)."""
        out = []
        day = start.replace(hour=0, minute=0, second=0, microsecond=0)
        hours, minutes = sorted(self.hours), sorted(self.minutes)
        while day < end:
            probe = day.replace(hour=hours[0], minute=minutes[0])
            if day.month in self.months and self.matches(probe):
                for h in hours:
                    for m in minutes:
                        t = day.replace(hour=h, minute=m)
                        if start <= t < end:
                            out.append(t)
            day += timedelta(days=1)
        return out

    @property
    def fixed_minute(self) -> bool:
        """True when the job fires at one fixed minute (e.g. '0 3 * * *', '@daily').

        Such jobs can be re-timed safely by changing only the minute field.
        """
        return len(self.minutes) == 1 and len(self.hours) <= 24
