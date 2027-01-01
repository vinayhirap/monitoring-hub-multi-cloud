# app/netmap/service.py
"""Picks the provider collector for an account and caches the result (the page is read far more often than the network changes)."""
import logging
import threading
import time
from datetime import datetime, timezone

logger = logging.getLogger(__name__)

TTL_SECONDS = 600
MIN_REFRESH_SECONDS = 30
WAIT_SECONDS = 25
_cache: dict = {}          # account id -> (monotonic time, map or None, error or None)
_jobs: dict = {}           # account id -> running collection thread
_lock = threading.Lock()


def _collect(account, known):
    provider = account.get("provider") or "aws"
    if provider == "aws":
        from app.aws.sts import get_boto3_session
        from app.netmap import aws
        return aws.build(get_boto3_session(account), account.get("default_region"), known)
    if provider not in ("azure", "gcp"):     # before any credential lookup: on-premises accounts have none
        raise ValueError("A network map is available for AWS, Azure and GCP accounts")
    from app.credentials import load_credential
    secret = load_credential(account["id"])
    if not secret:
        raise RuntimeError("No stored credential for this account")
    if provider == "azure":
        from app.netmap import azure
        from app.providers.azure.discovery import _credential
        return azure.build(_credential(account, secret), account["subscription_id"])
    if provider == "gcp":
        from app.netmap import gcp
        from app.providers.gcp.discovery import _credentials
        return gcp.build(_credentials(secret), account["project_id"])


def _run(account, known, key):
    try:
        data = _collect(account, known)
        data["collected_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        _cache[key] = (time.monotonic(), data, None)
    except Exception as e:
        logger.exception("Network map failed for account %s", key)
        _cache[key] = (time.monotonic(), None, e)
    finally:
        _jobs.pop(key, None)


def get_network_map(account, known, refresh=False, wait=WAIT_SECONDS):
    """Returns the map, or {"status": "collecting"} when reading it takes longer than `wait` (nginx gives an API call
    60 s); the page then asks again. One collection per account at a time."""
    key = account["id"]
    with _lock:
        job = _jobs.get(key)
        if not job:
            hit = _cache.get(key)
            if hit and hit[1] and time.monotonic() - hit[0] < (MIN_REFRESH_SECONDS if refresh else TTL_SECONDS):
                return hit[1]
            if hit and hit[2] and not refresh and time.monotonic() - hit[0] < MIN_REFRESH_SECONDS:
                raise hit[2]
            job = _jobs[key] = threading.Thread(target=_run, args=(account, known, key), daemon=True)
            job.start()
    job.join(wait)
    if job.is_alive():
        return {"status": "collecting"}
    _at, data, error = _cache[key]
    if error:
        raise error
    return data
