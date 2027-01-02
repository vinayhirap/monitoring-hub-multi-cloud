"""Audit 01-A: background job heartbeats."""
import pathlib
import re
import sys

import pytest

from tests.conftest import load_module, install_stub

ROOT = pathlib.Path(__file__).resolve().parent.parent


class _Cur:
    def __init__(self, log, rows, accounts):
        self.log, self.rows, self.accounts, self.sql = log, rows, accounts, ""

    def execute(self, sql, params=()):
        self.sql = " ".join(sql.split())
        self.log.append((self.sql, params))

    def fetchall(self):
        return [{"n": self.accounts}] if "FROM aws_accounts" in self.sql else self.rows

    def close(self):
        pass


class _Conn:
    def __init__(self, log, rows, accounts):
        self.log, self.rows, self.accounts = log, rows, accounts

    def cursor(self, dictionary=False):
        return _Cur(self.log, self.rows, self.accounts)

    def commit(self):
        pass

    def close(self):
        pass


def _load(monkeypatch, rows=(), broken=False, accounts=1, **env):
    for key in ("COLLECTOR_ENABLED", "DESCRIBE_POLL_ENABLED", "HOST_AGENT_ENABLED", "REPORTS_ENABLED",
                "EMAIL_CENTER_ENABLED", "HEALTHCHECK_PING_URL"):
        monkeypatch.delenv(key, raising=False)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    log = []

    def get_connection():
        if broken:
            raise RuntimeError("db down")
        return _Conn(log, list(rows), accounts)

    install_stub("app.db", get_connection=get_connection)
    return load_module("app/collector/heartbeat.py"), log


def _row(name, finished=10, started=None, status="ok", registered=100000, failures=0, error=None):
    return {"job_name": name, "last_status": status, "last_error_type": error, "consecutive_failures": failures,
            "last_duration_ms": 5, "registered_age": registered,
            "started_age": finished if started is None else started, "finished_age": finished,
            "success_age": finished}


def test_successful_run_records_start_and_finish(monkeypatch):
    hb, log = _load(monkeypatch)
    with hb.beat("aws.standard"):
        pass
    assert len(log) == 2
    assert "last_started_at" in log[0][0]
    assert "last_status = 'ok'" in log[1][0]


def test_exception_is_recorded_and_still_raised(monkeypatch):
    hb, log = _load(monkeypatch)
    with pytest.raises(ValueError):
        with hb.beat("aws.standard"):
            raise ValueError("boom")
    assert "last_status = 'failed'" in log[-1][0]
    assert log[-1][1][:2] == ("boom", "ValueError")


def test_job_that_swallows_its_error_can_mark_the_run_failed(monkeypatch):
    hb, log = _load(monkeypatch)
    with hb.beat("azure.discovery") as run:
        run.fail(KeyError("x"))
    assert "last_status = 'failed'" in log[-1][0]


def test_database_failure_never_reaches_the_job(monkeypatch):
    hb, _ = _load(monkeypatch, broken=True)
    ran = []
    with hb.beat("aws.standard"):
        ran.append(1)
    hb.register_jobs()
    assert ran == [1]
    assert hb.report()["status"] == "unknown"


def test_unknown_job_name_writes_nothing(monkeypatch):
    hb, log = _load(monkeypatch)
    with hb.beat("azure.all"):
        pass
    assert log == []


@pytest.mark.parametrize("row,expected", [
    (_row("aws.standard"), "ok"),
    (_row("aws.standard", finished=5000), "stale"),
    (_row("aws.standard", status="failed", failures=3, error="OperationalError"), "failing"),
    (_row("aws.standard", finished=9000, started=5000), "stuck"),
    (_row("aws.standard", finished=400, started=100), "ok"),                    # running now, within limit
    (_row("aws.standard", finished=None, status=None, registered=60), "pending"),
    (_row("aws.standard", finished=None, status=None, registered=5000), "stale"),
])
def test_job_status(monkeypatch, row, expected):
    hb, _ = _load(monkeypatch, rows=[row, _row("leader")])
    report = hb.report()
    item = next(i for i in report["items"] if i["job"] == "aws.standard")
    assert item["status"] == expected
    assert ("aws.standard" in report["problems"]) == (expected in ("stale", "failing", "stuck"))


def test_no_leader_ever_is_a_problem(monkeypatch):
    hb, _ = _load(monkeypatch)
    assert hb.report()["problems"] == ["leader"]


def test_account_bound_jobs_are_idle_not_stale_without_accounts(monkeypatch):
    old = _row("escalation", finished=99999)
    hb, _ = _load(monkeypatch, rows=[old, _row("leader")], accounts=0)
    report = hb.report()
    assert next(i for i in report["items"] if i["job"] == "escalation")["status"] == "idle"
    assert report["problems"] == []


def test_disabled_jobs_are_not_reported(monkeypatch):
    hb, log = _load(monkeypatch, COLLECTOR_ENABLED="false", DESCRIBE_POLL_ENABLED="true")
    assert {i["job"] for i in hb.report()["items"]} == {"leader", "describe_poll"}
    log.clear()
    hb.register_jobs()
    assert {p[0] for _, p in log} == {"leader", "describe_poll"}


def test_everything_off_is_idle(monkeypatch):
    hb, _ = _load(monkeypatch, COLLECTOR_ENABLED="false")
    assert hb.report() == {"status": "idle", "problems": [], "items": []}


def test_error_message_is_not_exposed(monkeypatch):
    row = _row("aws.standard", status="failed", error="OperationalError")
    hb, _ = _load(monkeypatch, rows=[row, _row("leader")])
    item = next(i for i in hb.report()["items"] if i["job"] == "aws.standard")
    assert item["error_type"] == "OperationalError" and "last_error" not in item


def test_every_instrumented_name_is_registered(monkeypatch):
    hb, _ = _load(monkeypatch)
    used = set()
    for path in (ROOT / "app").rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        used.update(re.findall(r'\b_?beat\("([a-z0-9_.]+)"\)', text))
        for tier in re.findall(r'_beat\(f"(azure|gcp)\.\{tier_label\}"\)', text):
            used.update(f"{tier}.{t}" for t in ("critical", "standard", "low", "extended"))
    used.add("azure.slow_extended")
    assert used - set(hb.JOBS) == set()
    assert set(hb.JOBS) - used == set()
