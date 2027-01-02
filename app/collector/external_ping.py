"""
External "I'm alive" ping (audit 01-B), in the healthchecks.io style.

Job heartbeats cannot warn anyone when the whole server or app is down. The leader therefore calls
HEALTHCHECK_PING_URL every minute, and the outside service alerts when the calls stop. When jobs are unhealthy it
calls <url>/fail instead, with only the job names in the body. Unset URL = the feature is off.

To avoid paging on a blip: a stale or stuck job is reported at once (their limits are already generous), a failing
job only after FAILURES_BEFORE_DOWN runs in a row, and an unreadable job table only after that many checks.

The URL is a secret: it is never logged or stored, only the exception type is.
"""
import logging
import os
import time
import urllib.request

logger = logging.getLogger(__name__)

INTERVAL_SECONDS = 60
TIMEOUT_SECONDS = 10
FAILURES_BEFORE_DOWN = 3


def ping_url():
    return os.getenv("HEALTHCHECK_PING_URL", "").strip().rstrip("/")


def bad_jobs(report):
    """Job names serious enough to report "down". The ping's own job is ignored, or one lost ping would flap."""
    return [i["job"] for i in report["items"]
            if i["job"] != "external_ping"
            and (i["status"] in ("stale", "stuck")
                 or (i["status"] == "failing" and i["consecutive_failures"] >= FAILURES_BEFORE_DOWN))]


def send(url, problems):
    """One ping. Raises on failure, with no URL in the message."""
    if not url.startswith("https://"):
        raise ValueError("HEALTHCHECK_PING_URL must start with https://")
    body = ("jobs: " + ", ".join(problems)).encode() if problems else b""
    request = urllib.request.Request(url + ("/fail" if problems else ""), data=body, method="POST")
    with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS):
        pass


def check_and_ping(url, unreadable_count):
    """-> the new count of consecutive unreadable checks."""
    from app.collector import heartbeat
    report = heartbeat.report()
    if report["status"] == "unknown":
        unreadable_count += 1
        if unreadable_count < FAILURES_BEFORE_DOWN:
            return unreadable_count          # say nothing yet; the outside service's grace period covers this
        problems = ["job table unreadable"]
    else:
        unreadable_count = 0
        problems = bad_jobs(report)
    with heartbeat.beat("external_ping") as run:
        try:
            send(url, problems)
        except Exception as exc:
            logger.warning(f"[external-ping] not delivered: {type(exc).__name__}")
            run.fail(type(exc).__name__)
    return unreadable_count


def run_loop(leader_event):
    url = ping_url()
    unreadable = 0
    while leader_event.is_set():
        time.sleep(INTERVAL_SECONDS)         # wait first, so start-up is not judged before jobs have run
        if not leader_event.is_set():
            break
        try:
            unreadable = check_and_ping(url, unreadable)
        except Exception as exc:
            logger.warning(f"[external-ping] check failed (non-fatal): {type(exc).__name__}")
