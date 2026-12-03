from datetime import UTC, datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from cronsentinel.analyzer import analyze, dst_transitions, parse_crontab, parse_k8s
from cronsentinel.api import app
from cronsentinel.cli import main
from cronsentinel.cron import Cron, CronError

SAMPLES = Path(__file__).resolve().parents[1] / "cronsentinel" / "samples"
MON = datetime(2026, 12, 7, tzinfo=UTC)


def runs(expr, a, b):
    return Cron.parse(expr).runs(a, b)


def test_cron_fields_steps_ranges_names():
    assert len(runs("*/15 9-17 * * mon-fri", datetime(2026, 12, 7), datetime(2026, 12, 8))) == 36
    assert len(runs("@hourly", datetime(2026, 12, 7), datetime(2026, 12, 8))) == 24
    assert len(runs("0 0 * jan,feb *", datetime(2026, 1, 1), datetime(2027, 1, 1))) == 31 + 28
    assert runs("5 4 * * 7", datetime(2026, 12, 7), datetime(2026, 12, 14))[0] == datetime(2026, 12, 13, 4, 5)


def test_dom_dow_or_rule_and_never():
    assert len(runs("0 12 1 * mon", datetime(2026, 12, 1), datetime(2027, 1, 1))) == 5  # Dec 1 + 4 Mondays
    assert runs("0 0 30 2 *", datetime(2026, 1, 1), datetime(2027, 1, 1)) == []


@pytest.mark.parametrize(
    "bad", ["* * * *", "61 * * * *", "* 24 * * *", "*/0 * * * *", "5-1 * * * *", "x * * * *", "@reboot", "1,,2 * * * *"]
)
def test_cron_errors(bad):
    with pytest.raises(CronError):
        Cron.parse(bad)


def test_dst_transitions():
    ny = dst_transitions("America/New_York", MON)
    assert ny[0] == {"kind": "spring-forward", "date": "2027-03-14", "local_hour": 2, "minutes": 60}
    assert ny[1]["kind"] == "fall-back" and ny[1]["local_hour"] == 1
    assert dst_transitions("UTC", MON) == []


def test_crontab_parsing_metadata():
    jobs = parse_crontab(
        "CRON_TZ=Europe/Berlin\n# name=backup duration=1h pin\n0 2 * * * /bin/backup\n*/5 * * * * flock -n /tmp/l /bin/x # duration=90s\n"
    )
    assert jobs[0].name == "backup" and jobs[0].duration_min == 60 and jobs[0].pinned and jobs[0].tz == "Europe/Berlin"
    assert jobs[1].duration_min == 2 and jobs[1].concurrency_policy == "Forbid"
    with pytest.raises(CronError):
        parse_crontab("CRON_TZ=Mars/Olympus\n0 0 * * * x\n")
    with pytest.raises(CronError, match="line 1"):
        parse_crontab("0 0 * * \n")


def test_k8s_parsing_and_errors():
    jobs = parse_k8s((SAMPLES / "k8s-cronjobs.yaml").read_text())
    assert len(jobs) == 8 and jobs[0].tz == "America/New_York" and jobs[0].duration_min == 50
    with pytest.raises(CronError):
        parse_k8s("kind: Deployment\n")
    with pytest.raises(CronError):
        parse_k8s("a: [")


def test_crontab_sample_findings_and_plan():
    r = analyze((SAMPLES / "company-crontab.txt").read_text(), MON)
    kinds = {(f["kind"], f["job"]) for f in r["findings"]}
    assert ("NEVER", "leap-report") in kinds
    assert ("OVERLAP", "queue-drain") in kinds and ("OVERLAP", "fraud-scan") in kinds
    assert ("EVERY_MINUTE", "health-ping") in kinds
    assert any(k == "HERD" for k, _ in kinds)
    p = r["plan"]
    assert p["peak_after"] < p["peak_before"] / 2 and p["max_starts_after"] < p["max_starts_before"]
    moved = {c["job"] for c in p["changes"]}
    assert "db-backup" not in moved  # pinned
    assert "health-ping" not in moved and "queue-drain" not in moved  # not a fixed minute
    for c in p["changes"]:
        assert c["after"].split()[1:] == (
            c["before"].split()[1:] if not c["before"].startswith("@") else c["after"].split()[1:]
        )


def test_k8s_sample_dst_and_overlap():
    r = analyze((SAMPLES / "k8s-cronjobs.yaml").read_text(), MON)
    kinds = {(f["kind"], f["job"]) for f in r["findings"]}
    assert ("DST_SKIP", "nightly-etl") in kinds
    assert ("DST_DOUBLE", "london-ledger-close") in kinds
    assert ("OVERLAP", "hourly-billing-sync") in kinds
    assert ("OVERLAP", "nightly-etl") not in kinds  # Forbid
    assert r["plan"]["peak_after"] < r["plan"]["peak_before"]


def test_default_start_and_validation():
    r = analyze("0 0 * * * x\n")
    assert datetime.fromisoformat(r["window_start"]).weekday() == 0
    with pytest.raises(CronError):
        analyze("   ")


def test_cli(capsys, tmp_path):
    assert main(["check", str(SAMPLES / "company-crontab.txt"), "--start", "2026-12-07"]) == 0
    assert "Suggested re-timing" in capsys.readouterr().out
    assert main(["check", str(SAMPLES / "k8s-cronjobs.yaml"), "--fail-on", "high"]) == 1
    assert main(["check", str(SAMPLES / "k8s-cronjobs.yaml"), "--format", "json"]) == 0
    ok = tmp_path / "ok.txt"
    ok.write_text("17 3 * * * /bin/x\n")
    assert main(["check", str(ok), "--fail-on", "medium"]) == 0
    bad = tmp_path / "bad.txt"
    bad.write_text("99 * * * * x\n")
    assert main(["check", str(bad)]) == 2


def test_api():
    c = TestClient(app)
    assert c.get("/health").json()["status"] == "ok"
    s = c.get("/api/samples").json()
    assert {x["name"] for x in s} == {"company-crontab.txt", "k8s-cronjobs.yaml"}
    r = c.post("/api/check", json={"text": s[0]["text"]})
    assert r.status_code == 200 and r.json()["plan"]["peak_after"] < r.json()["plan"]["peak_before"]
    assert c.post("/api/check", json={"text": "bad"}).status_code == 422
    assert c.post("/api/check", json={"text": "0 0 * * * x", "start": "not-a-date"}).status_code == 422
    assert (
        c.post("/api/check", content=b"x" * 1_300_000, headers={"content-type": "application/json"}).status_code == 413
    )
    home = c.get("/")
    assert "CronSentinel" in home.text and home.headers["x-frame-options"] == "DENY"
