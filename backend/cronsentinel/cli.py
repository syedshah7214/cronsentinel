"""CronSentinel command line.

    python -m cronsentinel check crontab.txt
    python -m cronsentinel check cronjobs.yaml --format json
    kubectl get cronjobs -A -o yaml | python -m cronsentinel check - --fail-on high

Exit codes: 0 = no findings at/above --fail-on, 1 = findings, 2 = invalid input.
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import UTC, datetime
from pathlib import Path

from .analyzer import analyze
from .cron import CronError

RANK = {"high": 0, "medium": 1, "low": 2}


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(
        prog="cronsentinel", description="Find cron collisions, overlaps and DST traps; propose a calmer schedule"
    )
    sub = p.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("check", help="analyse a crontab or Kubernetes CronJob YAML ('-' = stdin)")
    c.add_argument("file")
    c.add_argument("--start", help="analysis week start, ISO date (default: next Monday UTC)")
    c.add_argument("--format", choices=["text", "json"], default="text")
    c.add_argument("--fail-on", choices=["high", "medium", "never"], default="never")
    args = p.parse_args(argv)
    try:
        text = sys.stdin.read(1_000_001) if args.file == "-" else Path(args.file).read_text(encoding="utf-8")
        start = datetime.fromisoformat(args.start).replace(tzinfo=UTC) if args.start else None
        r = analyze(text, start)
    except (OSError, ValueError, CronError) as exc:
        print(f"cronsentinel: {exc}", file=sys.stderr)
        return 2
    if args.format == "json":
        print(json.dumps(r, indent=2))
    else:
        plan = r["plan"]
        print(
            f"CronSentinel: {len(r['jobs'])} {r['format']} jobs · peak {r['peak']['concurrency']} running at {r['peak']['at']} UTC · "
            f"up to {r['max_starts_same_minute']} starts in one minute"
        )
        for f in r["findings"]:
            print(f"  [{f['severity'].upper():6}] {f['kind']:<12} {f['job'] or '':<22} {f['detail']}")
        print(
            f"\n  Suggested re-timing: peak {plan['peak_before']} → {plan['peak_after']}, "
            f"starts/minute {plan['max_starts_before']} → {plan['max_starts_after']}"
        )
        for ch in plan["changes"]:
            print(f"    {ch['job']:<24} {ch['before']:<16} →  {ch['after']}")
    if args.fail_on == "never":
        return 0
    return 1 if any(RANK[f["severity"]] <= RANK[args.fail_on] for f in r["findings"]) else 0
