# app/api/live_data.py
from fastapi import APIRouter, HTTPException, Query, Depends
from app.auth.permissions import require_permission
from app.auth.authorization import get_accessible_account_ids
from app.aws.collector_direct import (
    collect_ec2_instances,
    collect_ebs_volumes,
    collect_rds_instances,
    collect_lambda_functions,
    collect_s3_buckets,
    collect_elb,
    collect_ecs_clusters,
    collect_nlb,
    collect_acm_certificates,
    collect_backup_resources,
    collect_dms_instances,
    collect_direct_connections,
    collect_state_machines,
    collect_apigateway,
    collect_dynamodb_tables,
    collect_sqs_queues,
    collect_sns_topics,
    collect_cloudfront_distributions,
    collect_elasticache_clusters,
    collect_opensearch_domains,
    collect_eks_clusters,
    collect_efs_filesystems,
    collect_documentdb_clusters,
    collect_neptune_clusters,
    collect_msk_clusters,
    collect_kinesis_streams,
    collect_firehose_streams,
    collect_autoscaling_groups,
    collect_nat_gateways,
    collect_transit_gateways,
    collect_route53_zones,
    collect_waf_web_acls,
    collect_redshift_clusters,
    collect_memorydb_clusters,
    collect_dax_clusters,
    collect_eventbridge_rules,
    collect_kms_keys,
    collect_cloudwatch_log_groups,
    collect_vpn_connections,
    collect_cognito_user_pools,
    collect_global_accelerator_accelerators,
    get_account_summary,
    get_ec2_metric_series,
    get_s3_metric_series,
    _get_ebs_metric_series,
    _metric_history_query_range,
    _get_lambda_metric_series,
    _get_rds_metric_series,
    _get_elb_metric_series,
    _get_ecs_metric_series,
)
from app.db import get_connection
from app.env_tiers import label as _env_label
from app import alert_rules as _alert_rules
from app.alert_visibility import hidden_metrics_sql
from app.threshold_defaults import normalize_service_key
from app.utils.time_json import to_utc_iso
from app.metric_display import effective_hours, shape_response, bucketize, bucket_seconds, display_spec, period_cutover_epoch, RANGE_LADDER_HOURS, widen_window_hours, _epoch
from app.metric_meta import build_metric_meta
import datetime
import threading
import time
import json
import logging
from concurrent.futures import ThreadPoolExecutor, as_completed

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/live", tags=["Live Data"])

# Cache: 30s for near-real-time updates
_accounts_cache: dict = {"data": None, "ts": 0}
CACHE_TTL = 60   # seconds -- SLOW resource data only; alert fields are computed fresh
from app.alert_cache import FingerprintCache as _FingerprintCache
_ec2_health_cache = _FingerprintCache()


def invalidate_accounts_cache():
    """
    Call this any time the `alerts` table changes (ack/resolve/mute/
    clear -- see app/api/alerts.py's own _invalidate_cache(), which
    this is the live_data-side counterpart to). Without it, resolving
    or clearing alerts only invalidated alerts.py's OWN cache -- this
    module's separate _accounts_cache kept serving pre-resolve
    critical/warning counts (via _get_active_alert_counts_by_account()/
    _get_ec2_instance_health_by_account(), both read fresh from here
    only on a cache miss) for up to CACHE_TTL seconds after the DB
    already agreed the alert was gone. That's a second, timing-based
    way for the Overview banner/tiles to disagree with the Alerts
    page/sidebar badge on top of the raw-count-vs-distinct-resource
    issue already fixed there -- same class of bug, different cause.
    """
    # Audit C3: this runs on EVERY alert change (each evaluator cycle that
    # opens/resolves something, every ack/resolve/mute). It used to drop the
    # cached data, so the very next /api/live/accounts call paid for fresh AWS
    # describe calls on the request path (4.7-10.6 s measured). Layer 2 (alert
    # fields) is recomputed on every request anyway, so only EXPIRE layer 1:
    # the stale resource data is served at once and refreshed in the background
    # (see _refresh_accounts_cache_async).
    global _accounts_cache
    _accounts_cache = {"data": _accounts_cache.get("data"), "ts": 0}


def _serialize(obj):
    if isinstance(obj, dict):
        return {k: _serialize(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_serialize(i) for i in obj]
    if isinstance(obj, (datetime.datetime, datetime.date)):
        return to_utc_iso(obj)
    return obj


def _get_db_accounts():
    conn   = get_connection()
    try:
        cursor = conn.cursor(dictionary=True)
        cursor.execute("""
                SELECT id, account_name, account_id,
                    default_region, status, role_arn, auth_mode, external_id,
                    created_at, last_synced_at, provider, environment, owner_team
                FROM aws_accounts
                WHERE status = 'active'
                ORDER BY created_at DESC
            """)
        rows = cursor.fetchall()
        cursor.close()
        return rows
    finally:
        conn.close()


def _get_db_account(account_db_id: int) -> dict:
    conn   = get_connection()
    try:
        cursor = conn.cursor(dictionary=True)
        cursor.execute("SELECT * FROM aws_accounts WHERE id = %s", (account_db_id,))
        row = cursor.fetchone()
        cursor.close()
    finally:
        conn.close()
    if not row:
        raise HTTPException(status_code=404, detail="Account not found")
    return row


def _check_account_scope(user: dict, account_db_id: int):
    """403s if this account is outside the caller's effective scope.
    None from get_accessible_account_ids means unrestricted (admin);
    otherwise account_db_id must be in the returned set."""
    accessible = get_accessible_account_ids(user)
    if accessible is not None and account_db_id not in accessible:
        raise HTTPException(status_code=403, detail="You do not have access to this account")


def _check_resource_scope(user: dict, resource_identifier: str):
    """Same idea as _check_account_scope, but for the metrics-by-
    resource-id endpoints below (instance id / volume id / db id /
    function name / bucket name) which don't take account_db_id
    directly -- resolves the owning account via the `resources` table
    first. If the resource isn't tracked yet (not in `resources`),
    this intentionally does NOT block -- there's nothing to check
    against, and returning a scope error would be misleading for what
    is really just an empty/unknown metric lookup.

    2026-09-19: no longer called by any of the 5 per-resource metrics
    endpoints below -- they now take account_db_id explicitly in the
    URL and use _check_account_scope() instead, the same exact,
    already-proven pattern the ELB/ECS endpoints used from day one.
    See the comment above those 5 endpoints for why (the LIMIT-1-no-
    account-filter query below is the same shape of cross-account
    ambiguity that caused the 2026-09-18 metric_history leak, one
    level up). Left in place, not deleted, in case a future resource-
    identifier-only endpoint genuinely needs a best-effort scope check
    with no account context available at all -- just don't reach for
    it as the default for any NEW per-resource route; give the route
    account_db_id in its URL instead."""
    accessible = get_accessible_account_ids(user)
    if accessible is None:
        return
    conn = get_connection()
    try:
        cursor = conn.cursor(dictionary=True)
        cursor.execute(
            "SELECT aws_account_id FROM resources WHERE resource_id = %s LIMIT 1",
            (resource_identifier,),
        )
        row = cursor.fetchone()
        cursor.close()
    finally:
        conn.close()
    if row and row["aws_account_id"] not in accessible:
        raise HTTPException(status_code=403, detail="You do not have access to this resource")


def _resolve_resource_account(resource_identifier: str) -> dict | None:
    """
    Look up the aws_accounts row that owns `resource_identifier` (via
    `resources`, same lookup _check_resource_scope already does) so a
    live per-resource metrics call can assume the CORRECT account's
    credentials via get_session(..., account=...) instead of silently
    falling back to ambient/self credentials. Returns None if the
    resource isn't tracked yet -- callers should pass that straight
    through to get_session(account=None), which already degrades to
    the same ambient-credential behavior this had before.
    """
    conn = get_connection()
    try:
        cursor = conn.cursor(dictionary=True)
        cursor.execute(
            "SELECT aws_account_id FROM resources WHERE resource_id = %s LIMIT 1",
            (resource_identifier,),
        )
        row = cursor.fetchone()
        cursor.close()
    finally:
        conn.close()
    if not row:
        return None
    try:
        return _get_db_account(row["aws_account_id"])
    except HTTPException:
        return None


def _get_active_alert_counts_by_account() -> dict:
    """
    THE account-level alert numbers for the Overview banner/account cards:
    {aws_account_id: {"critical": N, "warning": N, "critical_resources": N,
    "warning_resources": N, "stale": N, "acknowledged": N, "suppressed": N,
    "services": {...}}}.

    Reads the SAME shared, fingerprint-validated rollup the Alerts page,
    /alerts/summary and the Services tiles read (app/alert_cache.py), so it can
    never be older than they are -- see that module for the two-worker
    staleness this replaces. "critical"/"warning" are ALERT ROWS in the FIRING
    state; *_resources are distinct resources.
    """
    try:
        from app.alert_cache import get_alert_rollup
        out = {}
        for acct, v in get_alert_rollup()["accounts"].items():
            out[acct] = {k: v[k] for k in (
                "critical", "warning", "critical_resources", "warning_resources",
                "stale", "acknowledged", "suppressed", "services")}
        return out
    except Exception as e:
        logger.error(f"Active alert count fetch error: {e}")
        return {}


def _get_active_services_by_account() -> dict:
    """{aws_account_id: {service_key, ...}} = the tiles on each account's
    Services page: services with >= 1 ENABLED metric for the account AND >= 1
    resource (AWS: seen within _AWS_STALE_AFTER_MINUTES). Slow-changing, so it is
    cached with the rest of the per-account resource data (60 s)."""
    try:
        return _get_active_services_by_account_unsafe()
    except Exception as e:
        # Never take the whole Overview down for the ring's denominator: the
        # ring then falls back to the services that are actually alerting.
        logger.error(f"Active services fetch error: {e}")
        return {}


def _get_active_services_by_account_unsafe() -> dict:
    conn = get_connection()
    try:
        cur = conn.cursor(dictionary=True)
        try:
            cur.execute("""
                SELECT ams.aws_account_id, mc.service
                FROM account_metric_selections ams
                JOIN metric_catalog mc ON mc.id = ams.metric_id
                WHERE ams.enabled = 1 AND mc.metric_name IS NOT NULL AND mc.metric_name <> ''
                GROUP BY ams.aws_account_id, mc.service
            """)
            enabled = cur.fetchall()
            cur.execute(f"""
                SELECT r.aws_account_id, r.resource_type, r.resource_id
                FROM resources r
                JOIN aws_accounts acc ON acc.id = r.aws_account_id AND acc.status = 'active'
                WHERE (COALESCE(acc.provider, 'aws') <> 'aws'
                       OR r.last_seen_at > NOW() - INTERVAL {_AWS_STALE_AFTER_MINUTES} MINUTE)
            """)
            present = cur.fetchall()
        finally:
            cur.close()
    finally:
        conn.close()
    have = {}
    for r in present:
        have.setdefault(r["aws_account_id"], set()).add(
            normalize_service_key(r["resource_type"], r["resource_id"] or ""))
    out = {}
    for r in enabled:
        if r["service"] in have.get(r["aws_account_id"], ()):
            out.setdefault(r["aws_account_id"], set()).add(r["service"])
    return out


def _get_service_counts_by_account() -> dict:
    """What the Overview account/region cards need to draw one chip per
    service: {"counts": {aws_account_id: {service_key: resource_count}},
               "labels": {service_key: display_service}}.

    Same presence rule and the same normalize_service_key() as
    _get_active_services_by_account() above and GET /resource-counts/{id}, so
    a chip's number is the number on the Services page the chip links to.
    Cached with the rest of layer 1 (60 s). Never raises: on any failure the
    cards fall back to the live per-type totals already on every row."""
    try:
        return _get_service_counts_by_account_unsafe()
    except Exception as e:
        logger.error(f"Service counts fetch error: {e}")
        return {"counts": {}, "labels": {}}


def _get_service_counts_by_account_unsafe() -> dict:
    conn = get_connection()
    try:
        cur = conn.cursor(dictionary=True)
        try:
            cur.execute(f"""
                SELECT r.aws_account_id, r.resource_type, r.resource_id
                FROM resources r
                JOIN aws_accounts acc ON acc.id = r.aws_account_id AND acc.status = 'active'
                WHERE (COALESCE(acc.provider, 'aws') <> 'aws'
                       OR r.last_seen_at > NOW() - INTERVAL {_AWS_STALE_AFTER_MINUTES} MINUTE)
            """)
            present = cur.fetchall()
            cur.execute("""
                SELECT service, MIN(display_service) AS display_service
                FROM metric_catalog
                GROUP BY service
            """)
            label_rows = cur.fetchall()
        finally:
            cur.close()
    finally:
        conn.close()
    counts = {}
    for r in present:
        key = normalize_service_key(r["resource_type"], r["resource_id"] or "")
        per_account = counts.setdefault(r["aws_account_id"], {})
        per_account[key] = per_account.get(key, 0) + 1
    labels = {r["service"]: r["display_service"] for r in label_rows if r.get("display_service")}
    return {"counts": counts, "labels": labels}


# Metrics that genuinely mean an EC2 instance is slow, degraded, or down --
# i.e. actually worth painting that instance's HealthRing wedge red/amber
# for. Deliberately a curated ALLOWLIST, not "any active alert on this
# resource": confirmed live on HCS-PROD-MD-01 (2026-09-11) that most
# alerts on a resource can be pure noise with zero performance impact --
# 37 CRITICAL alerts were disk_used_percent__snap_* (permanently-100%-used
# snap loopback/pseudo-fs mounts, see apply_cleanup_disk_mount_noise.py;
# these are read-only images sized exactly to their content and were never
# going to be a real "disk filling up" concern) against exactly 1 alert
# that reflected genuine resource pressure (NetworkOut, WARNING). Painting
# the ring off the raw alert count would have shown that instance as the
# account's worst offender when it was, in reality, the healthiest one
# with real signal on it.
#
# Matched by exact metric_name for EC2's own metrics. disk_used_percent
# (the real root-filesystem reading, see apply_add_cwagent_disk_threshold.py)
# IS included; the auto-registered disk_used_percent__<mount-slug> family
# is deliberately NOT -- see _is_performance_impacting() below for why an
# exact-match set handles that distinction for free.
PERFORMANCE_IMPACTING_EC2_METRICS = {
    "CPUUtilization",      # sustained high CPU -- instance genuinely slow
    "mem_used_percent",    # memory pressure -- instance genuinely slow
    "disk_used_percent",   # root filesystem full -- instance genuinely degraded
    "NetworkIn",           # bandwidth saturation
    "NetworkOut",          # bandwidth saturation
    "StatusCheckFailed",             # >0 = instance/system health check failing -- literally down
    "StatusCheckFailed_Instance",
    "StatusCheckFailed_System",
    "CPUCreditBalance",    # T-class credits nearly exhausted -- imminent CPU throttling
}

# EBS metrics that mean the ATTACHED instance is I/O-bottlenecked -- rolls
# up to that instance's wedge the same as the instance's own metrics
# above. Deliberately excludes plain throughput counters (VolumeReadOps/
# WriteOps/*Bytes, VolumeIdleTime, VolumeTotalRead/WriteTime) -- a volume
# doing a lot of I/O isn't itself a problem; only these two (per their own
# catalog descriptions in metric_catalog_data.py -- "I/O requests waiting,
# bottleneck signal" and burst-credit exhaustion) indicate the instance is
# actually waiting on disk.
PERFORMANCE_IMPACTING_EBS_METRICS = {
    "VolumeQueueLength",
    "BurstBalance",
}


def _is_performance_impacting(resource_type: str, metric_name: str) -> bool:
    """True if an alert on this (resource_type, metric_name) means the
    attached EC2 instance is actually slow/degraded/down -- see the two
    sets above for the reasoning and the concrete noise case that
    prompted this. Everything else on the instance/its attached EBS
    still counts toward the account-wide critical/warning tiles via
    _get_active_alert_counts_by_account() -- this function ONLY narrows
    what the HealthRing wedges react to."""
    if resource_type == "ec2":
        return metric_name in PERFORMANCE_IMPACTING_EC2_METRICS
    if resource_type == "ebs":
        return metric_name in PERFORMANCE_IMPACTING_EBS_METRICS
    return False


def _get_running_ec2_ids_by_account() -> dict:
    """
    {aws_account_id: {running EC2 resource_id, ...}}, straight from
    `resources` (kept current by discovery_ec2.py). Used to scope
    _get_ec2_instance_health_by_account() below to instances that
    actually appear in the HealthRing's own denominator (ec2_running
    -- see Overview.jsx's HealthRing/`total`). Without this, an alert
    on an EBS volume still attached to a now-STOPPED instance would
    count toward a wedge that doesn't exist in a ring sized by running
    count alone.
    """
    try:
        conn   = get_connection()
        try:
            cursor = conn.cursor(dictionary=True)
            cursor.execute("""
                SELECT aws_account_id, resource_id
                FROM resources
                WHERE resource_type = 'ec2' AND instance_state = 'running'
            """)
            rows = cursor.fetchall()
            cursor.close()
        finally:
            conn.close()
        out = {}
        for r in rows:
            out.setdefault(r["aws_account_id"], set()).add(r["resource_id"])
        return out
    except Exception as e:
        logger.error(f"Running EC2 id fetch error: {e}")
        return {}


def _get_ec2_instance_health_by_account() -> dict:
    """
    EC2 "server" health for the Overview dashboard's HealthRing,
    keyed by aws_account_id: {aws_account_id: {"critical": N,
    "warning": N}}, where N counts DISTINCT running EC2 instances --
    not raw alert rows, and not alerts on resource types the ring
    doesn't represent.

    _get_active_alert_counts_by_account() above is deliberately
    account/severity-wide -- every resource type (EC2, EBS, RDS,
    Lambda, S3, ELB...) rolls into it, which is correct for the top
    status pill and the account-level "N critical / N warning" tiles
    (an S3 policy alert SHOULD turn the account red). But the ring
    drawn under each account card visually represents that account's
    running EC2 fleet specifically (its centre label literally reads
    "N running"). Feeding it the account-wide alert count meant an
    alert with zero relationship to any EC2 instance -- an S3 bucket,
    a Lambda function, anything -- could still paint EC2 wedges red or
    amber: e.g. 2 critical + 2 warning anywhere in the account, 6
    running instances, ring shows 4 of 6 wedges unhealthy regardless
    of which resource actually alerted. Reported by Vinay 2026-09-10
    (dashboard screenshot: 6 running, ring showing 4 unhealthy wedges
    while the account only had 6 running instances and the alerts
    were partly on non-EC2 resources).

    Fix, matching how tools like Datadog/CloudWatch roll host status
    up from attached resources: an instance's wedge is only unhealthy
    if the alert is on the instance itself, OR on an EBS volume / ENI
    physically attached to it, AND the alerting metric is actually
    performance-impacting (see PERFORMANCE_IMPACTING_EC2_METRICS /
    _EBS_METRICS below -- added after a second real case: an alert
    existing on the resource is not the same as that resource actually
    being slow or down, e.g. a permanently-100%-used snap loopback
    mount alerting CRITICAL forever). discovery_ec2.py already tags
    every EBS volume and ENI with tags.parent_ec2 = <instance_id> at
    collection time (see its EBS/ENI INHERITANCE blocks) -- this reads
    that same linkage rather than adding a new one. Alerts on any
    other resource type (S3, Lambda, RDS, ELB, SQS, ...), or on a
    matching resource type but a non-performance-impacting metric,
    never touch this ring; they still count toward the account-wide
    tiles via _get_active_alert_counts_by_account(), unchanged.

    Per-instance severity is the worst of its own + any inherited
    alerts (critical beats warning) -- but ONLY among alerts whose
    metric is actually performance-impacting; see
    PERFORMANCE_IMPACTING_EC2_METRICS/_EBS_METRICS and
    _is_performance_impacting() above. An instance is never counted in
    both buckets. Stopped/terminated instances are excluded via
    _get_running_ec2_ids_by_account() -- see that function's docstring.
    """
    try:
        conn   = get_connection()
        try:
            cursor = conn.cursor(dictionary=True)
            cursor.execute("""
                SELECT r.aws_account_id, r.resource_type, r.resource_id, r.tags,
                       a.severity, a.metric_name
                FROM alerts a
                JOIN resources r      ON r.resource_id = a.resource_id
                                       AND r.aws_account_id = a.aws_account_id
                JOIN aws_accounts acc ON acc.id = r.aws_account_id
                                       AND acc.status = 'active'
                WHERE """ + _alert_rules.firing_where() + """
                  AND """ + _alert_rules.base_where() + """
                  AND r.resource_type IN ('ec2', 'ebs', 'eni')
            """)
            rows = cursor.fetchall()
            cursor.close()
        finally:
            conn.close()

        running_by_account = _get_running_ec2_ids_by_account()

        # account_id -> instance_id -> worst severity seen so far
        worst: dict = {}
        for r in rows:
            acc_id = r["aws_account_id"]

            if not _is_performance_impacting(r["resource_type"], r["metric_name"]):
                continue

            if r["resource_type"] == "ec2":
                instance_id = r["resource_id"]
            else:
                tags = r.get("tags")
                if isinstance(tags, str):
                    try:
                        tags = json.loads(tags)
                    except (TypeError, ValueError):
                        tags = {}
                instance_id = (tags or {}).get("parent_ec2")

            if not instance_id:
                continue
            if instance_id not in running_by_account.get(acc_id, set()):
                continue

            sev = (r["severity"] or "").upper()
            if sev not in ("CRITICAL", "WARNING"):
                continue

            bucket = worst.setdefault(acc_id, {})
            if sev == "CRITICAL":
                bucket[instance_id] = "CRITICAL"
            elif bucket.get(instance_id) != "CRITICAL":
                bucket[instance_id] = "WARNING"

        out = {}
        for acc_id, instances in worst.items():
            out[acc_id] = {
                "critical": sum(1 for s in instances.values() if s == "CRITICAL"),
                "warning":  sum(1 for s in instances.values() if s == "WARNING"),
            }
        return out
    except Exception as e:
        logger.error(f"EC2 instance health fetch error: {e}")
        return {}


_accounts_refresh_lock = threading.Lock()


def _build_base_accounts():
    """Layer 1: per-account AWS resource summary. Slow (live describe calls)."""
    accounts = _get_db_accounts()
    active_services = _get_active_services_by_account()
    service_counts = _get_service_counts_by_account()

    def process_account(acc):
        region  = acc.get("default_region")
        summary = (get_account_summary(region, role_arn=acc.get("role_arn"), external_id=acc.get("external_id"), account=acc)
                   if (acc.get("provider") or "aws") == "aws" else {})
        running = summary.get("ec2_running", 0)
        total   = summary.get("ec2_total",   0)
        avg_cpu = summary.get("ec2_avg_cpu", 0)

        services = []
        if summary.get("ec2_total", 0) > 0:
            services.append({
                "name":           "EC2",
                "status":         "ok",
                "instance_count": running,
                "cpu":            avg_cpu,
                "memory":         0,
            })
        if summary.get("rds_total", 0) > 0:
            services.append({
                "name":           "RDS",
                "status":         "ok",
                "instance_count": summary["rds_total"],
            })
        if summary.get("lambda_total", 0) > 0:
            services.append({
                "name":           "Lambda",
                "status":         "ok",
                "instance_count": summary["lambda_total"],
            })

        # One chip per service on the Overview cards. Limited to the services the
        # ring counts (active_services) so chips and ring can never disagree; an
        # alerting service outside that set is added by the frontend from
        # health_ring and shown without a count.
        active_keys    = set(active_services.get(acc["id"], ()))
        acct_counts    = service_counts["counts"].get(acc["id"], {})
        row_svc_counts = {k: v for k, v in acct_counts.items() if k in active_keys}
        row_svc_labels = {k: service_counts["labels"][k] for k in active_keys if k in service_counts["labels"]}

        return _serialize({
            "id":               acc["id"],
            "account_name":     acc["account_name"],
            "account_id":       acc["account_id"],
            "provider":         acc.get("provider") or "aws",
            "host_total":       sum(service_counts["counts"].get(acc["id"], {}).get(k, 0) for k in ("host", "netdevice", "netcheck")),
            "region":           region,
            "environment":      _env_label(acc.get("environment", "PROD")),
            "owner_team":       acc.get("owner_team", acc.get("team", "")),
            "ec2_total":        total,
            "ec2_running":      running,
            "ec2_stopped":      summary.get("ec2_stopped", 0),
            "ebs_total":        summary.get("ebs_total",    0),
            "rds_total":        summary.get("rds_total",    0),
            "lambda_total":     summary.get("lambda_total", 0),
            "s3_total":         summary.get("s3_total",     0),
            "elb_total":        summary.get("elb_total",    0),
            "ecs_total":        summary.get("ecs_total",    0),
            "avg_cpu":          avg_cpu,
            "instance_count":   total,
            "services":         services,
            "active_services":  sorted(active_services.get(acc["id"], ())),
            "service_counts":   row_svc_counts,
            "service_labels":   row_svc_labels,
            "created_at":       acc.get("created_at"),
            "last_synced_at":   acc.get("last_synced_at"),
        })

    base_accounts = []
    with ThreadPoolExecutor(max_workers=min(len(accounts), 8) or 1) as ex:
        futures = {ex.submit(process_account, acc): acc for acc in accounts}
        for f in as_completed(futures):
            try:
                base_accounts.append(f.result())
            except Exception as e:
                logger.error(f"Account processing error: {e}")

    return base_accounts


def _refresh_accounts_cache():
    """Rebuild layer 1 and store it. Single-flight per worker: if another thread is
    already rebuilding, wait for it and use its result instead of doubling the AWS calls."""
    global _accounts_cache
    with _accounts_refresh_lock:
        if _accounts_cache["data"] is not None and time.time() - _accounts_cache["ts"] < CACHE_TTL:
            return _accounts_cache["data"]   # someone else just refreshed it
        base_accounts = _build_base_accounts()
        _accounts_cache = {"data": base_accounts, "ts": time.time()}
        return base_accounts


def _refresh_accounts_cache_async():
    """Fire-and-forget refresh; a no-op if one is already running."""
    if _accounts_refresh_lock.locked():
        return

    def _run():
        try:
            _refresh_accounts_cache()
        except Exception as e:
            logger.error(f"Background accounts cache refresh failed: {e}")

    threading.Thread(target=_run, name="live-accounts-refresh", daemon=True).start()


@router.get("/accounts")
def live_accounts(current_user: dict = Depends(require_permission("resources.view"))):
    # Two layers, on purpose (2026-09-29):
    #   1. SLOW, per-account resource data (AWS describe calls, resource counts,
    #      which services have tiles) -- cached CACHE_TTL seconds, unfiltered
    #      (audit b16: the cache must never bake in one caller's scope).
    #   2. ALERT-DERIVED fields (status pill, counts, health ring) -- computed
    #      fresh on EVERY request from the shared rollup in app/alert_cache.py,
    #      which is validated against the alerts table on each call. They used
    #      to be cached together with layer 1 for 60 s, per worker, so this page
    #      showed an older alert picture than the Alerts page for up to minutes.
    now = time.time()
    if _accounts_cache["data"] is None:
        # Cold start only: nothing to serve yet, so build synchronously once.
        base_accounts = _refresh_accounts_cache()
    else:
        base_accounts = _accounts_cache["data"]
        if now - _accounts_cache["ts"] >= CACHE_TTL:
            _refresh_accounts_cache_async()   # serve stale now, refresh behind the response

    # ── fresh alert overlay (every request) ──────────────────────
    alert_counts_by_account = _get_active_alert_counts_by_account()
    ec2_health_by_account   = _ec2_health_cache.get(_get_ec2_instance_health_by_account)
    empty = {"critical": 0, "warning": 0, "critical_resources": 0, "warning_resources": 0,
             "stale": 0, "acknowledged": 0, "suppressed": 0, "services": {}}

    full_result = []
    for base in base_accounts:
        counts        = alert_counts_by_account.get(base["id"], empty)
        acct_critical = counts["critical"]
        acct_warning  = counts["warning"]
        ec2_health    = ec2_health_by_account.get(base["id"], {"critical": 0, "warning": 0})
        running       = base.get("ec2_running", 0)
        avg_cpu       = base.get("avg_cpu", 0)

        # Real active alerts (any resource type) are authoritative; avg_cpu is
        # only a fallback heuristic when nothing has alerted at all.
        if acct_critical > 0:
            health = "critical"
        elif acct_warning > 0:
            health = "warning"
        elif avg_cpu > 80:
            health = "critical"
        elif avg_cpu > 60:
            health = "warning"
        else:
            health = "healthy"

        unhealthy_resources = counts.get("critical_resources", 0) + counts.get("warning_resources", 0)
        unhealthy_count = min(unhealthy_resources, running) if running else unhealthy_resources

        row = dict(base)
        row.update({
            "status":              health,
            "alerts":              acct_critical + acct_warning,
            "critical_alerts":     acct_critical,
            "warning_alerts":      acct_warning,
            "stale_alerts":        counts.get("stale", 0),
            "acknowledged_alerts": counts.get("acknowledged", 0),
            "suppressed_alerts":   counts.get("suppressed", 0),
            # legacy EC2-only wedge counts, kept for API compatibility
            "ec2_critical_instances": ec2_health["critical"],
            "ec2_warning_instances":  ec2_health["warning"],
            "healthy_resources":   max(running - unhealthy_count, 0),
            "unhealthy_resources": unhealthy_count,
            # HealthRing: SERVICES (Services-page tiles), coloured by firing alerts
            "health_ring": _alert_rules.service_ring(base.get("active_services", ()), counts.get("services", {})),
        })
        full_result.append(row)

    status_order = {"critical": 0, "warning": 1, "healthy": 2}
    full_result.sort(key=lambda a: status_order.get(a.get("status", "healthy"), 9))

    accessible = get_accessible_account_ids(current_user)
    if accessible is not None:
        return [a for a in full_result if a["id"] in accessible]
    return full_result


@router.get("/ec2/{account_db_id}")
def live_ec2(account_db_id: int, current_user: dict = Depends(require_permission("resources.view"))):
    _check_account_scope(current_user, account_db_id)
    acc    = _get_db_account(account_db_id)
    region = acc.get("default_region") 
    return _serialize(collect_ec2_instances(region, account=acc))


@router.get("/ebs/{account_db_id}")
def live_ebs(account_db_id: int, current_user: dict = Depends(require_permission("resources.view"))):
    _check_account_scope(current_user, account_db_id)
    acc    = _get_db_account(account_db_id)
    region = acc.get("default_region") 
    return _serialize(collect_ebs_volumes(region, account=acc))


@router.get("/rds/{account_db_id}")
def live_rds(account_db_id: int, current_user: dict = Depends(require_permission("resources.view"))):
    _check_account_scope(current_user, account_db_id)
    acc    = _get_db_account(account_db_id)
    region = acc.get("default_region") 
    return _serialize(collect_rds_instances(region, account=acc))


@router.get("/lambda/{account_db_id}")
def live_lambda(account_db_id: int, current_user: dict = Depends(require_permission("resources.view"))):
    _check_account_scope(current_user, account_db_id)
    acc    = _get_db_account(account_db_id)
    region = acc.get("default_region") 
    return _serialize(collect_lambda_functions(region, account=acc))


@router.get("/s3/{account_db_id}")
def live_s3(account_db_id: int, current_user: dict = Depends(require_permission("resources.view"))):
    _check_account_scope(current_user, account_db_id)
    acc    = _get_db_account(account_db_id)
    region = acc.get("default_region") 
    return _serialize(collect_s3_buckets(region, account=acc))


@router.get("/elb/{account_db_id}")
def live_elb(account_db_id: int, current_user: dict = Depends(require_permission("resources.view"))):
    _check_account_scope(current_user, account_db_id)
    acc    = _get_db_account(account_db_id)
    region = acc.get("default_region") 
    return _serialize(collect_elb(region, account=acc))


@router.get("/ecs/{account_db_id}")
def live_ecs(account_db_id: int, current_user: dict = Depends(require_permission("resources.view"))):
    _check_account_scope(current_user, account_db_id)
    acc    = _get_db_account(account_db_id)
    region = acc.get("default_region") 
    return _serialize(collect_ecs_clusters(region, account=acc))


# ── Real-time per-service resource counts (ALL providers, ALL tiers) ──
# Used by the Services page to decide whether a tile should be shown at
# all — dynamically, per account, per service — instead of a hardcoded
# list anywhere in the app.
#
# PREVIOUSLY: AWS-only, 41 separate live boto3 calls per page load via
# _RESOURCE_COLLECTORS (one per curated AWS service), with GCP/Azure
# accounts getting no count at all (frontend comment: "no resource-count
# data source yet for GCP/Azure — they always show"). Two real problems
# with that: (1) a transient AWS error on any ONE of those 41 live calls
# (timeout, AccessDenied) came back as None, and the frontend treated
# Only AWS discovery (core + extended) runs on a known recurring
# schedule today -- app/collector/scheduler.py's DISCOVERY_INTERVAL,
# 15 minutes. 3 missed cycles (45 min) is a deliberately generous
# margin above that -- one slow/skipped cycle from an account-level
# error (see discovery/runner.py's per-account try/except) shouldn't
# make a tile flicker, but a resource genuinely gone from 3 consecutive
# cycles is a real signal, not noise. GCP/Azure are excluded from this
# entirely -- see 042_resource_last_seen_tracking.sql for why applying
# any time-based staleness rule to them today would be actively wrong.
_AWS_STALE_AFTER_MINUTES = 45


def _resource_scope_sql(provider: str) -> str:
    """Returns the extra WHERE-clause fragment (and nothing else -- no
    params) that scopes a `resources` query to "still considered
    present" for the given provider. AWS gets a recency filter because
    AWS has a real, known discovery cadence to measure staleness
    against; every other provider gets no extra filter, because "not
    recently re-synced" and "no longer exists" are NOT the same thing
    for a provider whose discovery only runs at onboarding or on a
    manual click."""
    if provider == "aws":
        return f" AND last_seen_at > NOW() - INTERVAL {_AWS_STALE_AFTER_MINUTES} MINUTE"
    return ""


# None exactly like a real zero -- so a broken/under-permissioned
# collector silently hid a service instead of surfacing that it wasn't
# being checked; (2) GCP/Azure had zero presence-checking at all.
#
# NOW: every provider's discovery pipeline — app/collector/discovery/
# runner.py (AWS core), app/collector/discovery/extended.py (AWS
# extended-tier), app/providers/gcp/discovery.py, app/providers/azure/
# discovery.py — already upserts every resource it finds into the same
# shared `resources` table (aws_account_id, resource_type), regardless
# of cloud. So instead of live-calling 41 AWS APIs and leaving GCP/Azure
# uncovered, this does ONE query against data that's already collected,
# for whichever provider the account actually is. That means:
#   - No live-call failure mode left to confuse with "genuinely zero" —
#     a resource_type with no rows IS zero, not "unknown".
#   - Automatically covers every resource_type any collector has ever
#     written for this account, core or extended, AWS or GCP or Azure —
#     no per-service allowlist to maintain here.
#   - One fast DB read instead of up to 41 parallel live API calls.
#
# Trade-off worth knowing: this is only as fresh as the last discovery
# cycle for that account. For AWS that's within ~15 minutes; for
# GCP/Azure, discovery is onboarding-or-manual-only (no recurring
# schedule exists yet — confirmed by reading scheduler.py end to end),
# so "freshness" there can genuinely be however long it's been since
# the account was set up or last manually re-synced.
#
# A resource deleted in the actual cloud drops out of this count for
# AWS once last_seen_at falls outside _AWS_STALE_AFTER_MINUTES — no
# row is ever deleted, so its full metric_history stays intact if
# discovery finds it again a cycle later (see
# 042_resource_last_seen_tracking.sql for why a hard delete would be
# dangerous here: ON DELETE CASCADE would wipe that history
# irreversibly on what might just be one flaky cycle). GCP/Azure rows
# are never filtered by age at all, for the reasons above — closing
# that gap needs recurring GCP/Azure discovery first, which doesn't
# exist yet.
@router.get("/resource-counts/{account_db_id}")
def live_resource_counts(account_db_id: int, current_user: dict = Depends(require_permission("resources.view"))):
    _check_account_scope(current_user, account_db_id)
    acc = _get_db_account(account_db_id)  # 404s if the account doesn't exist / isn't accessible
    provider = acc.get("provider") or "aws"

    conn = get_connection()
    try:
        cursor = conn.cursor(dictionary=True)
        # Fetched as individual rows (not GROUP BY resource_type) because
        # normalize_service_key() needs each row's resource_id, not just
        # its resource_type -- see that function's docstring for why
        # (ELB's alb/nlb split can only be told apart by ARN, and this
        # exact gap is what hid ALB/NLB entirely from the Services page).
        cursor.execute(
            "SELECT resource_type, resource_id FROM resources WHERE aws_account_id = %s"
            + _resource_scope_sql(provider),
            (account_db_id,),
        )
        rows = cursor.fetchall()
        cursor.close()
    finally:
        conn.close()

    counts = {}
    for row in rows:
        key = normalize_service_key(row["resource_type"], row["resource_id"])
        counts[key] = counts.get(key, 0) + 1
    return counts


# ── Generic resource listing (any service, any provider, any tier) ────
# Backs the "Services" page's generic detail view for the ~30+ services
# that don't have a bespoke page like ServiceDetail.jsx's EC2/EBS/RDS/S3/
# ECS/ELB/Lambda views. Same `resources` table this file's resource-
# counts endpoint above now reads from, filtered to one resource_type —
# works identically for an AWS-extended service, a GCP service, or an
# Azure service, since discovery for all of them upserts into this one
# table (see the comment above live_resource_counts for the full list of
# discovery modules this relies on, and for why the staleness filter
# below only applies to AWS). No per-provider branching beyond that one
# filter is needed here.
@router.get("/resources-list/{account_db_id}/{service}")
def live_resources_list(
    account_db_id: int,
    service: str,
    current_user: dict = Depends(require_permission("resources.view")),
):
    _check_account_scope(current_user, account_db_id)
    acc = _get_db_account(account_db_id)
    provider = acc.get("provider") or "aws"

    conn = get_connection()
    try:
        cursor = conn.cursor(dictionary=True)
        cursor.execute(
            """
            SELECT resource_id, name, region, tags, instance_state, created_at, last_seen_at
            FROM resources
            WHERE aws_account_id = %s AND resource_type = %s
            """ + _resource_scope_sql(provider) + """
            ORDER BY name
            """,
            (account_db_id, service),
        )
        rows = cursor.fetchall()
        cursor.close()
    finally:
        conn.close()

    for r in rows:
        if isinstance(r.get("tags"), str):
            try:
                r["tags"] = json.loads(r["tags"])
            except (TypeError, ValueError):
                r["tags"] = {}
    return _serialize(rows)


# ── Generic metric charts (any service, any provider, any tier) ───────
# Powers the chart section on the generic detail page for any service
# without a bespoke page. Deliberately reuses
# app/aws/collector_direct.py's _metric_history_query_range() as-is --
# that's the exact same function every bespoke EC2/EBS/RDS/Lambda chart
# in this app already calls, reading the same metric_history table
# every provider's metrics collector already writes into (Phase 1 GMD
# for AWS, Phase 2/3 for Azure/GCP -- see that function's own
# docstring). No new query logic, no new failure mode: same
# never-raises, degrade-to-empty-list contract as every existing chart.
#
# What's genuinely new here is deciding WHICH metric names to even try
# charting for an arbitrary service, since there's no per-service chart
# component (like ServiceDetail.jsx's switch-per-service) to hardcode
# that list. Answer: metric_catalog already has this mapping -- it's
# the same table Settings -> Metrics reads to know which metrics exist
# per service, per provider. Only metrics with at least one real data
# point in range are returned, so this never renders a wall of empty
# charts for metrics that are enabled but haven't collected anything
# yet (or aren't the right unit/resource combination for this specific
# resource).
# {resource_id:path} (not plain {resource_id}) — several extended
# services hand this endpoint a resource_id that legitimately contains
# "/": CloudWatch Logs group names always start with "/aws/..." or
# "/ecs/...", Step Functions/ACM/KMS/Backup-vault ARNs contain "/"
# too. The frontend already percent-encodes the slashes
# (encodeURIComponent in api.js's getGenericMetrics), but uvicorn
# decodes %2F back to a literal "/" before Starlette's route matching
# runs, so a plain single-segment {resource_id} converter 404'd on
# every one of those resources -- confirmed live via a 404 on
# GET .../metrics/generic/10/logs/%2Faws%2Fguardduty%2F... (browser
# console, 2026-09-17). The :path converter matches the rest of the
# URL including any "/" it contains, same fix already applied to
# /metrics/s3/{bucket_name:path} below.
@router.get("/metrics/generic/{account_db_id}/{service}/{resource_id:path}")
def live_generic_metrics(
    account_db_id: int,
    service: str,
    resource_id: str,
    hours: int = Query(24),
    current_user: dict = Depends(require_permission("metrics.view")),
):
    _check_account_scope(current_user, account_db_id)
    acc = _get_db_account(account_db_id)
    provider = acc.get("provider") or "aws"

    conn = get_connection()
    try:
        cursor = conn.cursor(dictionary=True)
        cursor.execute(
            """
            SELECT DISTINCT metric_name, unit, statistic, description
            FROM metric_catalog
            WHERE provider = %s AND service = %s
              AND (metric_name != '' AND metric_name IS NOT NULL)
            """,
            (provider, service),
        )
        catalog_rows = cursor.fetchall()
        cursor.close()
    finally:
        conn.close()

    req_hours = hours
    hours = effective_hours(hours)
    max_hours = effective_hours(RANGE_LADDER_HOURS[-1])
    bsec  = bucket_seconds(hours)
    end   = datetime.datetime.utcnow()
    start = end - datetime.timedelta(hours=hours)

    result = {}
    for row in catalog_rows:
        # account_id=account_db_id here closes the exact cross-account
        # leak found live on U4RAD (accounts 7 & 10 both discovered a
        # log group literally named "System") -- unlike every other
        # caller of _metric_history_query_range, this endpoint's URL
        # already carries account_db_id explicitly (no _resolve_
        # resource_account() guess needed), so there's no excuse for
        # leaving this unscoped. See the account_id note on
        # _metric_history_query_range's docstring in collector_direct.py.
        series = _metric_history_query_range(
            service, resource_id, row["metric_name"], start, end,
            match_field="resource_id", account_id=account_db_id,
        )
        m_hours, m_bsec, widened = hours, bsec, False
        if not series and hours < max_hours:
            # Nothing inside the requested window. A metric polled every 6 h / 1 d / 1 w is not "missing" at 1H or 3H, it
            # simply has no point there: look back once over the whole retention window and show the smallest preset
            # range that actually contains data. One extra read per EMPTY metric, none for metrics that have points.
            wide = _metric_history_query_range(
                service, resource_id, row["metric_name"], end - datetime.timedelta(hours=max_hours), end,
                match_field="resource_id", account_id=account_db_id,
            )
            if wide:
                now_e = end.replace(tzinfo=datetime.timezone.utc).timestamp()
                m_hours = widen_window_hours([_epoch(p["t"]) for p in wide], now_e, hours, max_hours)
                if m_hours:
                    m_bsec = bucket_seconds(m_hours)
                    cut = now_e - m_hours * 3600
                    series = [p for p in wide if _epoch(p["t"]) >= cut]
                    widened = True
        if not series:
            continue  # no data yet for this metric/resource combo -- skip, don't render an empty chart
        spec = display_spec(provider, service, row["metric_name"], row.get("unit"), row.get("statistic"))
        result[row["metric_name"]] = {
            "unit": spec["unit"],
            "statistic": row.get("statistic"),
            "description": row.get("description"),
            "title": spec["title"],
            "series": bucketize(series, m_bsec, spec["native_stat"], spec["scale"], rate=spec["rate"],
                               legacy_scale=spec["legacy_scale"], cutover=period_cutover_epoch()),
            "bucket_secs": m_bsec, "effective_hours": m_hours, "requested_hours": req_hours,
            "widened": widened,
        }
    return result


# ── AWS WAFv2 detail page: per-rule visibility (Phase 3, 2026-10-07) ──────────
# Read-only. The WebACL-wide series (allowed / blocked / captcha / challenge / BlockRatio) already come from
# live_generic_metrics above; this adds what that endpoint cannot see: the per-rule BlockedRequests / CountedRequests the
# WAF collector stores in metric_history under waf_rule__blocked__<rule metric> / waf_rule__counted__<rule metric>
# (they have no catalog row on purpose). Rules come from what discovery remembered, so a rule that was deleted keeps no
# row here and nothing is invented. Zero CloudWatch calls: it only reads our own tables.
def _waf_rule_db_name(kind, rule_metric):
    from app.collector.metrics.waf import rule_db_name     # one definition of the stored name (<= 100 chars)
    return rule_db_name(kind, rule_metric)


@router.get("/waf/{account_db_id}/rules/{resource_id:path}")
def live_waf_rules(
    account_db_id: int,
    resource_id: str,
    hours: int = Query(24),
    limit: int = Query(10, ge=1, le=50),
    current_user: dict = Depends(require_permission("metrics.view")),
):
    _check_account_scope(current_user, account_db_id)
    conn = get_connection()
    try:
        cursor = conn.cursor(dictionary=True)
        cursor.execute(
            "SELECT tags FROM resources WHERE aws_account_id = %s AND resource_type = 'wafv2' AND resource_id = %s",
            (account_db_id, resource_id),
        )
        row = cursor.fetchone()
        cursor.close()
    finally:
        conn.close()
    if not row:
        raise HTTPException(status_code=404, detail="WAF web ACL not found")
    tags = row.get("tags")
    if isinstance(tags, (str, bytes)):
        try:
            tags = json.loads(tags)
        except (TypeError, ValueError):
            tags = {}
    rules = (tags or {}).get("waf_rules")
    # rules is None until discovery has run with WAF_PER_RULE_ENABLED; [] means "no CloudWatch-enabled rules".
    if rules is None:
        return {"status": "not_collected", "rules": [], "effective_hours": effective_hours(hours)}

    hours = effective_hours(hours)
    bsec = bucket_seconds(hours)
    end = datetime.datetime.utcnow()
    start = end - datetime.timedelta(hours=hours)
    out = []
    for r in rules:
        action = r.get("action")
        if action in ("BLOCK", "NONE"):
            kind = "blocked"
        elif action in ("COUNT", "COUNT_OVERRIDE"):
            kind = "counted"
        else:
            continue
        series = _metric_history_query_range(
            "wafv2", resource_id, _waf_rule_db_name(kind, r["metric"]), start, end,
            match_field="resource_id", account_id=account_db_id,
        )
        if not series:
            continue
        total = sum(float(p["v"]) for p in series if p.get("v") is not None)
        out.append({
            "name": r.get("name"), "metric": r.get("metric"), "kind": kind, "action": action,
            "rule_type": r.get("kind"), "group": r.get("group"), "total": total,
            "series": bucketize(series, bsec, "Sum", 1.0),
        })
    out.sort(key=lambda x: x["total"], reverse=True)
    return {"status": "ok", "rules": out[:limit], "rules_tracked": len(rules), "rules_with_data": len(out),
            "bucket_secs": bsec, "effective_hours": hours}


@router.get("/metric-meta/{account_db_id}/{service}")
def live_metric_meta(
    account_db_id: int,
    service: str,
    resource_ids: str = Query("", description="comma-separated ids the resource is known by (instance id, name, ARN...)"),
    current_user: dict = Depends(require_permission("metrics.view")),
):
    """Chart metadata for every metric of one service on one resource: official
    title/unit, stats offered, REAL polling cadence, the CURRENT warning/critical
    lines (static / dynamic baseline / anomaly) and any open alert per metric.
    Re-fetched by the UI on every refresh so threshold changes show immediately.
    Same shape for every cloud/service; empty metrics map when nothing matches."""
    _check_account_scope(current_user, account_db_id)
    acc = _get_db_account(account_db_id)
    ids = [x.strip() for x in resource_ids.split(",") if x.strip()]
    try:
        return build_metric_meta(account_db_id, acc.get("provider") or "aws", service, ids)
    except Exception as e:
        logging.getLogger(__name__).warning(f"metric-meta failed [{account_db_id}/{service}]: {e}")
        return {"metrics": {}, "alerts_unmatched": [], "retention_days": None}


# ── CloudWatch metric series endpoints ───────────────────────
#
# 2026-09-19 (U4RAD 7-vs-10 log-group collision follow-up): these 5
# endpoints used to take ONLY the resource identifier in the URL
# (instance_id/volume_id/db_id/function_name/bucket_name) and guess the
# owning account via _resolve_resource_account()'s bare
# "WHERE resource_id = %s LIMIT 1" -- the exact same shape of ambiguity
# that caused the metric_history leak fixed the same day, just one
# level up (which ACCOUNT a chart even resolves to, rather than which
# ACCOUNT's data a resolved chart reads). EC2/EBS ids are AWS-assigned
# and genuinely globally unique, so that guess was safe for them in
# practice; Lambda/RDS/S3 identifiers are only unique WITHIN an
# account, so two accounts with e.g. the same Lambda function name
# could hit this the same way logs/events did. /metrics/elb/{account_
# db_id} and /metrics/ecs/{account_db_id} already required an explicit
# account id in the URL rather than guessing -- these 5 now follow
# that exact same, already-proven pattern instead of a 6th ad hoc
# variant. This is also the right shape for onboarding Azure/GCP:
# every future per-resource metrics route should take account_db_id
# explicitly, never resolve it from a bare resource identifier.

@router.get("/metrics/ec2/{account_db_id}/{instance_id}")
def live_ec2_metrics(
    account_db_id: int,
    instance_id: str,
    region: str = Query(None),
    hours: int  = Query(6),
    current_user: dict = Depends(require_permission("metrics.view")),
):
    _check_account_scope(current_user, account_db_id)
    account = _get_db_account(account_db_id)
    req = hours
    hours = effective_hours(hours)   # metric_history retention caps every range (same for all charts)
    return shape_response("ec2", get_ec2_metric_series(instance_id, region, hours, account=account), req)


@router.get("/metrics/ebs/{account_db_id}/{volume_id}")
def live_ebs_metrics(
    account_db_id: int,
    volume_id: str,
    region: str = Query(None),
    hours: int  = Query(6),
    current_user: dict = Depends(require_permission("metrics.view")),
):
    _check_account_scope(current_user, account_db_id)
    account = _get_db_account(account_db_id)
    req = hours
    hours = effective_hours(hours)
    return shape_response("ebs", _get_ebs_metric_series(volume_id, region, hours, account=account), req)


@router.get("/metrics/rds/{account_db_id}/{db_id}")
def live_rds_metrics(
    account_db_id: int,
    db_id: str,
    region: str = Query(None),
    hours: int  = Query(6),
    current_user: dict = Depends(require_permission("metrics.view")),
):
    _check_account_scope(current_user, account_db_id)
    account = _get_db_account(account_db_id)
    req = hours
    hours = effective_hours(hours)
    return shape_response("rds", _get_rds_metric_series(db_id, region, hours, account=account), req)


@router.get("/metrics/lambda/{account_db_id}/{function_name}")
def live_lambda_metrics(
    account_db_id: int,
    function_name: str,
    region: str = Query(None),
    hours: int  = Query(6),
    current_user: dict = Depends(require_permission("metrics.view")),
):
    _check_account_scope(current_user, account_db_id)
    account = _get_db_account(account_db_id)
    req = hours
    hours = effective_hours(hours)
    return shape_response("lambda", _get_lambda_metric_series(function_name, region, hours, account=account), req)


@router.get("/metrics/s3/{account_db_id}/{bucket_name:path}")
def live_s3_metrics(
    account_db_id: int,
    bucket_name: str,
    hours: int = Query(24),
    current_user: dict = Depends(require_permission("metrics.view")),
):
    _check_account_scope(current_user, account_db_id)
    account = _get_db_account(account_db_id)
    req = hours
    hours = effective_hours(hours)
    return shape_response("s3", get_s3_metric_series(bucket_name, hours, account=account), req)


@router.get("/metrics/elb/{account_db_id}")
def live_elb_metrics(
    account_db_id: int,
    lb_name: str = Query(..., description="Load balancer name"),
    region: str  = Query(None),
    hours: int   = Query(6),
    current_user: dict = Depends(require_permission("metrics.view")),
):
    """
    ELB CloudWatch metrics for a specific load balancer by name.
    Frontend calls: /api/live/metrics/elb/{accountId}?lb_name=<name>&region=<r>&hours=<h>
    """
    _check_account_scope(current_user, account_db_id)
    acc = _get_db_account(account_db_id)
    resolved_region = region or acc.get("default_region") 
    req = hours
    hours = effective_hours(hours)
    return shape_response("elb", _get_elb_metric_series(lb_name, resolved_region, hours, account=acc), req)


@router.get("/metrics/ecs/{account_db_id}")
def live_ecs_metrics(
    account_db_id: int,
    cluster_name: str  = Query(..., description="ECS cluster name"),
    service_name: str  = Query(None, description="ECS service name (optional — omit for cluster-level)"),
    region: str        = Query(None),
    hours: int         = Query(6),
    current_user: dict = Depends(require_permission("metrics.view")),
):
    """
    ECS CloudWatch metrics for a cluster or specific service.
    Frontend calls: /api/live/metrics/ecs/{accountId}?cluster_name=<c>&service_name=<s>&region=<r>&hours=<h>
    """
    _check_account_scope(current_user, account_db_id)
    acc = _get_db_account(account_db_id)
    resolved_region = region or acc.get("default_region")
    req = hours
    hours = effective_hours(hours)
    return shape_response("ecs", _get_ecs_metric_series(cluster_name, service_name, resolved_region, hours, account=acc), req)