"""
Background job heartbeats (audit 01-A).

Several jobs catch their own errors and carry on, so a dead or permanently failing job looked exactly like a
healthy one. Each job now runs inside a `beat()` block, which records start, finish, result and duration in
job_heartbeats (migration 155). GET /api/health/detail reports every job from that table.

Rules:
  - A heartbeat NEVER changes the job it watches: its own DB errors are swallowed, and the job's exception passes
    through unchanged.
  - All times are written and compared with UTC_TIMESTAMP(), so the server or session timezone cannot skew ages.
  - "ok" means the job ran and did not report an error. It does not prove the data is fresh; that is what the
    collector freshness block in health detail is for.
"""
import logging
import os
import socket
import time
from contextlib import contextmanager

logger = logging.getLogger(__name__)

_FALSE = ("false", "0", "no")
_TRUE = ("true", "1", "yes")

# name -> (group, stale_after_seconds). stale_after = how long without a finished run before the job is reported
# stale; generous on purpose, because several jobs share one thread and wait behind each other.
JOBS = {
    "leader": ("leader", 300),
    # AWS scheduler: 2-min tick
    "aws.critical": ("collector", 900),
    "alerts.p1": ("collector", 900),
    "synthetic": ("collector", 900),
    "maintenance": ("collector", 900),
    "host_watchdog": ("host_agents", 900),
    "cost_jump": ("collector", 900),
    # 5-min tier and what follows it
    "aws.standard": ("collector", 1200),
    "alerts.evaluate": ("collector", 1200),
    "health_score": ("collector", 1200),
    "pagerduty_resolve": ("collector", 1200),
    "escalation": ("collector", 1200),
    # 15-min tier. Up to 90 min because the daily STL pass inside it can hold the later steps for ~30 min.
    "aws.low": ("collector", 5400),
    "low.retention": ("collector", 5400),
    "low.baselines": ("collector", 5400),
    "low.threshold_tuning": ("collector", 5400),
    "low.cloudtrail": ("collector", 5400),
    "low.anomaly": ("collector", 5400),
    "low.correlation": ("collector", 5400),
    # slower tiers
    "aws.extended": ("collector", 9000),
    "aws.slow_extended": ("collector", 93600),
    "aws.discovery": ("collector", 3600),
    # Azure / GCP
    "azure.discovery": ("collector", 3600),
    "azure.critical": ("collector", 900),
    "azure.standard": ("collector", 1800),
    "azure.low": ("collector", 3600),
    "azure.extended": ("collector", 3600),
    "azure.slow_extended": ("collector", 9000),
    "gcp.discovery": ("collector", 3600),
    "gcp.critical": ("collector", 900),
    "gcp.standard": ("collector", 1800),
    "gcp.low": ("collector", 3600),
    "gcp.extended": ("collector", 9000),
    # outside the schedulers
    "describe_poll": ("describe", 600),
    "report_sweeper": ("reports", 900),
    "report_scheduler": ("email_center", 600),
    "email_rule_sweep": ("email_sweep", 1200),
    "external_ping": ("ping", 600),
}

# These only run when at least one account is active (scheduler.run_once returns early otherwise).
NEEDS_ACCOUNT = {"alerts.evaluate", "health_score", "pagerduty_resolve", "escalation", "low.retention",
                 "low.baselines", "low.threshold_tuning", "low.cloudtrail", "low.anomaly", "low.correlation"}


def _flag(name, default="false"):
    return os.getenv(name, default).strip().lower()


def enabled_groups():
    """Which job groups this deployment runs. Mirrors the start-up conditions in app/main.py."""
    collector = _flag("COLLECTOR_ENABLED", "true") not in _FALSE
    describe = os.getenv("DESCRIBE_POLL_ENABLED", str(collector)).strip().lower() not in _FALSE
    leader = collector or describe          # no leader election at all when both are off
    email = _flag("EMAIL_CENTER_ENABLED") in _TRUE
    on = {
        "leader": leader,
        "collector": collector,
        "describe": describe,
        "host_agents": collector and _flag("HOST_AGENT_ENABLED") in _TRUE,
        "reports": leader and _flag("REPORTS_ENABLED") in _TRUE,
        "email_center": leader and email,
        "email_sweep": collector and email,
        "ping": leader and bool(os.getenv("HEALTHCHECK_PING_URL", "").strip()),
    }
    return {group for group, is_on in on.items() if is_on}


def _execute(sql, params=()):
    """One short write. Never raises."""
    try:
        from app.db import get_connection
        conn = get_connection()
        try:
            cur = conn.cursor()
            try:
                cur.execute(sql, params)
                conn.commit()
            finally:
                cur.close()
        finally:
            conn.close()
    except Exception as exc:
        logger.debug(f"[heartbeat] not recorded (non-fatal): {type(exc).__name__}: {exc}")


def _host():
    return f"{socket.gethostname()}:{os.getpid()}"[:100]


def register_jobs():
    """Called when this process becomes leader: give every enabled job a row, so a job that never runs at all is
    still noticed. Existing rows are left alone."""
    on = enabled_groups()
    for name, (group, _) in JOBS.items():
        if group in on:
            _execute("INSERT IGNORE INTO job_heartbeats (job_name, registered_at) VALUES (%s, UTC_TIMESTAMP())",
                     (name,))


def _started(job):
    _execute(
        "INSERT INTO job_heartbeats (job_name, registered_at, last_started_at, host) "
        "VALUES (%s, UTC_TIMESTAMP(), UTC_TIMESTAMP(), %s) "
        "ON DUPLICATE KEY UPDATE last_started_at = UTC_TIMESTAMP(), host = %s",
        (job, _host(), _host()))


def _finished(job, error, duration_ms):
    if error is None:
        _execute(
            "UPDATE job_heartbeats SET last_finished_at = UTC_TIMESTAMP(), last_success_at = UTC_TIMESTAMP(), "
            "last_status = 'ok', consecutive_failures = 0, last_duration_ms = %s WHERE job_name = %s",
            (duration_ms, job))
    else:
        _execute(
            "UPDATE job_heartbeats SET last_finished_at = UTC_TIMESTAMP(), last_status = 'failed', "
            "consecutive_failures = consecutive_failures + 1, last_error = %s, last_error_type = %s, "
            "last_error_at = UTC_TIMESTAMP(), last_duration_ms = %s WHERE job_name = %s",
            (str(error)[:500], type(error).__name__[:100], duration_ms, job))


class _Run:
    error = None

    def fail(self, error):
        """For jobs that catch their own error: mark this run failed without raising."""
        self.error = error if isinstance(error, BaseException) else RuntimeError(str(error))


@contextmanager
def beat(job):
    run = _Run()
    if job not in JOBS:              # e.g. a manual one-off collection with its own label
        yield run
        return
    _started(job)
    began = time.monotonic()
    try:
        yield run
    except BaseException as exc:
        _finished(job, exc, int((time.monotonic() - began) * 1000))
        raise
    _finished(job, run.error, int((time.monotonic() - began) * 1000))


def _job_status(row, stale_after):
    if row is None:
        return "pending"             # no leader has registered it yet
    started, finished = row["started_age"], row["finished_age"]
    running = started is not None and (finished is None or started < finished)
    if running and started > stale_after:
        return "stuck"
    reference = finished if finished is not None else row["registered_age"]
    if reference is not None and reference > stale_after:
        return "stale"
    if row["last_status"] == "failed":
        return "failing"
    return "ok" if finished is not None else "pending"


def report():
    """-> {"status": ok|degraded|idle|unknown, "problems": [names], "items": [...]}. Never raises.
    Error messages stay in the database; the API returns only the exception type."""
    on = enabled_groups()
    if not on:
        return {"status": "idle", "problems": [], "items": []}
    try:
        from app.db import get_connection
        conn = get_connection()
        try:
            cur = conn.cursor(dictionary=True)
            try:
                cur.execute(
                    "SELECT job_name, last_status, last_error_type, consecutive_failures, last_duration_ms, "
                    "TIMESTAMPDIFF(SECOND, registered_at, UTC_TIMESTAMP()) AS registered_age, "
                    "TIMESTAMPDIFF(SECOND, last_started_at, UTC_TIMESTAMP()) AS started_age, "
                    "TIMESTAMPDIFF(SECOND, last_finished_at, UTC_TIMESTAMP()) AS finished_age, "
                    "TIMESTAMPDIFF(SECOND, last_success_at, UTC_TIMESTAMP()) AS success_age "
                    "FROM job_heartbeats")
                rows = {r["job_name"]: r for r in cur.fetchall()}
                cur.execute("SELECT COUNT(*) AS n FROM aws_accounts WHERE status = 'active'")
                has_accounts = any(r.get("n") for r in cur.fetchall())
            finally:
                cur.close()
        finally:
            conn.close()
    except Exception as exc:
        return {"status": "unknown", "error": type(exc).__name__, "problems": [], "items": []}

    items, problems = [], []
    for name, (group, stale_after) in JOBS.items():
        if group not in on:
            continue
        row = rows.get(name)
        status = _job_status(row, stale_after)
        if name == "leader" and row is None:
            status = "stale"         # nobody has ever been leader: no job is being run
        if name in NEEDS_ACCOUNT and not has_accounts:
            status = "idle"          # nothing to work on, so not running is correct
        if status in ("stuck", "stale", "failing"):
            problems.append(name)
        row = row or {}
        items.append({
            "job": name,
            "status": status,
            "last_run_age_seconds": row.get("finished_age"),
            "last_success_age_seconds": row.get("success_age"),
            "last_duration_ms": row.get("last_duration_ms"),
            "consecutive_failures": row.get("consecutive_failures") or 0,
            "error_type": row.get("last_error_type") if status == "failing" else None,
            "stale_after_seconds": stale_after,
        })
    return {"status": "degraded" if problems else "ok", "problems": problems, "items": items}
