# app/providers/gcp/metrics_collector.py
"""
Pulls metric VALUES for a GCP account's enabled metric selection and
writes them DIRECTLY into the local `metrics` last-value cache and
`metric_history` table -- GCP's counterpart to Phase 1 (AWS) and Phase 2
(Azure)'s direct-fetch retargets. See apply_gcp_direct_metrics_fetch.py
for the full story, including a genuine resource-matching bug this fix
found and closed for Compute specifically (Cloud Monitoring's gce_instance
labels are numeric-ID-only; this app's resources.resource_id is name-based
-- they never matched, so GCP Compute alerts likely never fired even
after the earlier fix_azure_gcp_alert_evaluation_gap.py).

Cost note (different from AWS, same shape as Azure at small scale, but
NOT identical): Cloud Monitoring's ListTimeSeries read API bills per
TIME SERIES RETURNED as of Google's Oct 2, 2025 pricing change ($0.50 per
million series returned, first 1,000,000/billing-account/month free) --
NOT per API call the way it used to, and there is no CloudWatch-
GetMetricData-style per-call billing either way. Because list_time_series()
below is fleet-wide per metric type (one call returns that metric for
every matching resource), call COUNT stays flat as the fleet grows, but
series-returned VOLUME (the thing now billed) scales directly with
(enabled metric types) x (resources of that type). Small deployments stay
comfortably inside the free 1M-series allotment; see
monitoring-hub-metric-audit.md §3.3 for the worked math and why this is
tiered core/extended in multicloud_scheduler.py rather than treated as
unconditionally free.

Efficiency: unlike Azure (batched by resource, capped at 50/call) or AWS
CloudWatch (one call per metric per resource without YACE), GCP's
list_time_series is naturally fleet-wide -- one filter='metric.type="..."'
call returns that metric for EVERY resource of that type in the project
in a single response. So one GCP account with 30 Compute instances and
6 enabled instance metrics costs exactly 6 API calls per cycle (one per
metric type), regardless of instance count.

Resource resolution: list_time_series() returns Cloud Monitoring's OWN
monitored-resource labels per series, not this app's resource_db_id, so
each series has to be matched back to a `resources` row. Resolvers below
are keyed by this app's `service` catalog field (compute_instance,
gcs_bucket, cloudsql_instance, cloud_run_service -- the 4 "core" GCP
services app/providers/gcp/discovery.py already collects) and reconstruct
the EXACT resource_id string discovery.py builds for that service, or --
for compute_instance only, since Cloud Monitoring's gce_instance type
gives a numeric ID with no name -- look up the numeric ID discovery.py
now also persists into resources.tags (see apply_gcp_direct_metrics_fetch.py).
Services with no resolver are skipped and counted, not guessed at. As
of app/providers/gcp/metrics_extended.py, that's 2 of the 12
extended-tier services (gke_node, gce_persistent_disk) -- fully
unresolved, never queried at all -- plus 3 of bigquery_project's 4
metrics, which DO have a working resolver but can never match a
resources row for those 3 specific metric names (no dataset_id label);
those 3 are now skipped by name in collect_account_metrics() before the
API call, rather than queried and discarded after -- see that function's
_BIGQUERY_PROJECT_UNRESOLVABLE_METRICS guard and
monitoring-hub-metric-audit.md §8/§10 for why.

Resource-presence gate: same idea as _BIGQUERY_PROJECT_UNRESOLVABLE_METRICS
above, generalized to every service. resource_id_maps/numeric_id_map are
built ONCE per account before this loop (see _build_resource_maps), so
collect_account_metrics() now checks -- per (metric_type, service) --
whether this account actually has any resources of that service BEFORE
calling list_time_series(), not after. Previously the call fired
regardless, and a zero-resource account (or a resolver-service pair no
one enabled yet) paid for series that were always going to end up
`unmatched` a few lines down. AWS (grouped-by-DB-row, see
metrics/runner.py::_get_resources_for_account) and Azure (`if not
resources: continue` in this package's Azure counterpart) already did
this; this was the one provider still missing it. See
monitoring-hub-metric-audit.md §8 flaw #2 for the AWS/Azure precedent
this closes the gap with.
"""
import logging
import time
import json

from app.db import get_connection
from app.credentials import load_credential
from app.collector.metrics_writer import write_metrics_batch, write_metric_history_batch

logger = logging.getLogger(__name__)

_WINDOW_SECONDS = 600  # DEFAULT ONLY -- fast core tiers (critical/standard).
# 2026-09-16 fix: this used to be the ONE lookback window for every tier,
# including the 60-min "extended" tier (GCP_EXTENDED_INTERVAL_SECONDS in
# multicloud_scheduler.py) -- a 10-min window polled once an hour has no
# guarantee of overlapping whenever Cloud Monitoring actually published a
# datapoint, which silently starved every GCP extended-tier service (GKE,
# Cloud Functions, Pub/Sub, ...) of chart data the same way AWS's
# analogous extended.py bug did (see that file's _LOOKBACK_MINUTES
# docstring for the fuller math). collect_account_metrics() now takes an
# explicit window_seconds, sized by multicloud_scheduler.py's per-pass
# call sites to match each tier's real poll interval; this constant is
# now only the fallback for callers that don't pass one.


def _point_value(point):
    """Extract a single scalar float from a Cloud Monitoring Point, or None
    if it's a distribution/string value (not a single scalar -- skip)."""
    kind = point.value._pb.WhichOneof("value")
    if kind == "double_value":
        return point.value.double_value
    if kind == "int64_value":
        return float(point.value.int64_value)
    if kind == "bool_value":
        return 1.0 if point.value.bool_value else 0.0
    return None


# ── Resource resolvers ────────────────────────────────────────
# Each takes (project_id, resource_labels, resource_id_map, numeric_id_map)
# and returns a resource_db_id (int) or None if it can't match.
# resource_id_map:  {resources.resource_id string -> resources.id}, scoped
#                    to this account + this one GCP service.
# numeric_id_map:   {numeric instance ID string -> resources.id}, compute
#                    only -- built from resources.tags._gcp_numeric_id.

def _resolve_compute_instance(project_id, labels, resource_id_map, numeric_id_map):
    # Cloud Monitoring's gce_instance type: labels are project_id,
    # instance_id (NUMERIC), zone -- no name. Confirmed against Google's
    # monitored-resource-type reference. Match via the numeric ID
    # discovery.py now persists, not a reconstructed path string.
    numeric_id = labels.get("instance_id")
    if not numeric_id:
        return None
    return numeric_id_map.get(numeric_id)


def _resolve_gcs_bucket(project_id, labels, resource_id_map, numeric_id_map):
    # Cloud Storage's gcs_bucket type includes the bucket name directly.
    # NOT directly confirmed against a live response here (see this
    # script's "WHAT THIS DOES NOT DO" section) -- verify via the live
    # server's skip/error logs before trusting GCS alerts.
    bucket_name = labels.get("bucket_name")
    if not bucket_name:
        return None
    return resource_id_map.get(f"projects/{project_id}/buckets/{bucket_name}")


def _resolve_cloudsql_instance(project_id, labels, resource_id_map, numeric_id_map):
    # Cloud SQL's cloudsql_database type: database_id is "project_id:instance_id"
    # (Google's monitored-resource reference), while discovery.py stores
    # projects/{project}/instances/{instance}. The earlier version compared the
    # whole composite and so could never match a real series; the project
    # prefix is stripped here (a bare instance name is still accepted).
    database_id = labels.get("database_id")
    if not database_id:
        return None
    instance_name = database_id.split(":")[-1]
    return resource_id_map.get(f"projects/{project_id}/instances/{instance_name}")


def _resolve_cloud_run_service(project_id, labels, resource_id_map, numeric_id_map):
    # Cloud Run's cloud_run_revision type: service_name + location give
    # exactly what discovery.py's stored resource_id path needs
    # (confirmed against Google's monitored-resource-type reference).
    location = labels.get("location")
    service_name = labels.get("service_name")
    if not (location and service_name):
        return None
    return resource_id_map.get(f"projects/{project_id}/locations/{location}/services/{service_name}")


_RESOLVERS = {
    "compute_instance": _resolve_compute_instance,
    "gcs_bucket": _resolve_gcs_bucket,
    "cloudsql_instance": _resolve_cloudsql_instance,
    "cloud_run_service": _resolve_cloud_run_service,
}

# Extended-tier resolvers (gke_cluster, cloudfunctions_function,
# pubsub_topic, pubsub_subscription, cloud_lb, redis_instance,
# bigquery_project, spanner_instance, firestore_database, nat_gateway)
# -- see app/providers/gcp/metrics_extended.py for the confidence
# breakdown, including the 2 of 12 extended services (gke_node,
# gce_persistent_disk) deliberately left unresolved there.
from app.providers.gcp.metrics_extended import EXTENDED_RESOLVERS
_RESOLVERS.update(EXTENDED_RESOLVERS)

# bigquery_project has a real resolver (_resolve_bigquery_project) that DOES
# work for storage/stored_bytes (carries a dataset_id label), but these
# three account/project-scoped metric names never carry dataset_id at all --
# see that function's own comment in metrics_extended.py -- so they can
# never resolve to a resources row no matter how many times they're polled.
# Without this guard, list_time_series() is still called and billed/counted
# for these every cycle (GCP's Oct-2025 read pricing bills per time series
# RETURNED, not per call -- monitoring-hub-metric-audit.md §3.3) and every
# returned series is then unconditionally discarded downstream. Skipped
# before the API call rather than after, at the same point genuinely
# unresolvable SERVICES are already skipped a few lines below.
_BIGQUERY_PROJECT_UNRESOLVABLE_METRICS = {
    "query/count",
    "query/execution_times",
    "slots/allocated_for_project",
}


def _enabled_gcp_metrics(cur, account_id: int, categories=None, only_metric_names=None):
    """[(namespace, service, metric_name), ...] for this account's enabled
    selection. categories: optional iterable of metric_catalog.category
    values to restrict to -- see collect_account_metrics()'s docstring.

    only_metric_names: optional {service: {metric_name, ...}} (see
    app/providers/gcp/severity_tiers.py), applied as a Python-side filter
    after the category-based SQL query -- same severity-tier-pass filter
    as Azure's counterpart, same no-schema-change reasoning."""
    query = """
        SELECT mc.namespace, mc.service, mc.metric_name
        FROM metric_catalog mc
        JOIN account_metric_selections ams ON ams.metric_id = mc.id
        WHERE ams.aws_account_id = %s AND ams.enabled = 1
              AND mc.provider = 'gcp' AND mc.metric_name IS NOT NULL AND mc.metric_name != ''
    """
    params = [account_id]
    if categories:
        placeholders = ",".join(["%s"] * len(categories))
        query += f" AND mc.category IN ({placeholders})"
        params.extend(categories)
    cur.execute(query, params)
    rows = cur.fetchall()

    if only_metric_names is not None:
        rows = [
            row for row in rows
            if row["metric_name"] in only_metric_names.get(row["service"], set())
        ]

    return rows


# Rows not re-seen by discovery for this long are treated as deleted and no longer receive metrics (same rule and
# window as AWS: collector/metrics/runner.py). Safe only because GCP discovery now recurs every 15 min.
STALE_RESOURCE_HOURS = 48


def _build_resource_maps(cur, account_id: int, services: set):
    """
    One-time-per-cycle-per-account lookup: for every service this account
    has enabled metrics for, {resources.resource_id: resources.id}, plus
    (compute_instance only) {numeric_id: resources.id} from tags.
    Services with no resolver are skipped -- no point querying resources
    for a service we can't match series back to anyway.
    """
    resource_id_maps = {}
    numeric_id_map = {}
    for service in services:
        if service not in _RESOLVERS:
            continue
        cur.execute("""
            SELECT id, resource_id, tags FROM resources
            WHERE aws_account_id = %s AND resource_type = %s
              AND (last_seen_at IS NULL OR last_seen_at >= DATE_SUB(NOW(), INTERVAL %s HOUR))
        """, (account_id, service, STALE_RESOURCE_HOURS))
        rows = cur.fetchall()
        resource_id_maps[service] = {r["resource_id"]: r["id"] for r in rows}
        if service == "compute_instance":
            for r in rows:
                try:
                    tags = json.loads(r["tags"]) if r["tags"] else {}
                except (TypeError, ValueError):
                    tags = {}
                nid = tags.get("_gcp_numeric_id")
                if nid:
                    numeric_id_map[nid] = r["id"]
    return resource_id_maps, numeric_id_map


def collect_account_metrics(account: dict, categories=None, only_metric_names=None,
                             window_seconds: int = _WINDOW_SECONDS) -> dict:
    """
    account: a row from aws_accounts (dict) for one GCP account. Must have
    id, project_id, and a service-account key stored via app.credentials.

    window_seconds: how far back (from "now") the Cloud Monitoring
    ListTimeSeries query looks. Defaults to _WINDOW_SECONDS (10 min) for
    any caller that doesn't pass one explicitly, but multicloud_scheduler.py
    now always passes a value sized to the calling tier's own poll
    interval -- see _WINDOW_SECONDS's docstring above for why a fixed
    10-min window broke GCP's extended tier specifically.

    categories: optional iterable restricting collection to specific
    metric_catalog.category values ('core','extended','directory') --
    used by multicloud_scheduler.py to run core GCP services (Compute
    Engine, Cloud Storage, Cloud SQL, Cloud Run) on a tighter cadence than
    extended ones (GKE, Cloud Functions, Pub/Sub, etc). Unlike AWS, GCP's
    read cost is billed per TIME SERIES RETURNED, not per call (GCP
    pricing change effective Oct 2, 2025: $0.50/million series returned
    above the first 1,000,000/billing-account/month, which are free) --
    and unlike Azure, that meter scales directly with (metrics enabled) x
    (resources of that type), because list_time_series() is fleet-wide per
    metric type. Slowing extended-tier polling directly slows growth
    toward that ceiling as more services/resources are added. See
    monitoring-hub-metric-audit.md §3.3, §8 flaw #3, §9. None (the
    default) preserves the original untiered behavior.

    only_metric_names: optional per-metric severity filter -- see
    app/providers/gcp/severity_tiers.py. Because GCP's read cost is
    genuinely usage-based (unlike Azure's free-up-to-a-ceiling shape),
    this is where 'core' gets split into a cost-conscious critical/
    standard/low cadence mirroring AWS's own tiering, rather than the
    freshness-driven split Azure's severity_tiers.py uses. None preserves
    the original category-only behavior.

    Returns {"pushed": int, "metric_types_queried": int, "errors": [str, ...]}.
    Never raises -- see the Azure collector's docstring for why.
    """
    result = {"pushed": 0, "metric_types_queried": 0, "errors": []}

    project_id = (account.get("project_id") or "").strip()
    sa_key_json = load_credential(account["id"])
    if not (project_id and sa_key_json):
        result["errors"].append("missing project_id/service account credential")
        return result

    try:
        from google.cloud import monitoring_v3
        from google.oauth2 import service_account as gcp_service_account
    except ImportError:
        result["errors"].append("google-cloud-monitoring not installed (pip install -r requirements.txt)")
        return result

    try:
        info = json.loads(sa_key_json)
        creds = gcp_service_account.Credentials.from_service_account_info(
            info, scopes=["https://www.googleapis.com/auth/monitoring.read"]
        )
        client = monitoring_v3.MetricServiceClient(credentials=creds)
    except Exception as e:
        result["errors"].append(f"auth/client setup failed: {e}")
        return result

    project_name = f"projects/{project_id}"
    now = time.time()
    interval = monitoring_v3.TimeInterval({
        "end_time": {"seconds": int(now)},
        "start_time": {"seconds": int(now - window_seconds)},
    })

    conn = get_connection(); cur = conn.cursor(dictionary=True)
    try:
        enabled = _enabled_gcp_metrics(
            cur, account["id"], categories=categories, only_metric_names=only_metric_names
        )
        if not enabled:
            return result
        resource_id_maps, numeric_id_map = _build_resource_maps(
            cur, account["id"], {row["service"] for row in enabled}
        )
    finally:
        cur.close(); conn.close()

    for row in enabled:
        service = row["service"]
        metric_type = metric_type_for(service, row["namespace"], row["metric_name"])
        result["metric_types_queried"] += 1

        if row["metric_name"] in _REMOVED_METRICS.get(service, set()):
            continue

        resolver = _RESOLVERS.get(service)
        if resolver is None:
            result["errors"].append(
                f"{metric_type}: no resource resolver for GCP service '{service}' yet "
                f"(extended-tier gap, not a match failure) -- skipped"
            )
            continue

        if service == "bigquery_project" and row["metric_name"] in _BIGQUERY_PROJECT_UNRESOLVABLE_METRICS:
            logger.info(
                f"{metric_type}: skipped -- known-unresolvable bigquery_project "
                f"metric (no dataset_id label, can never match a resources row)"
            )
            continue

        # Resource-presence gate -- mirrors Azure's "if not resources:
        # continue" (this file's own docstring flags this as the one gap
        # AWS/Azure already close: list_time_series() is fleet-wide and
        # billed per series RETURNED, so calling it when this account has
        # zero resources of `service` can only ever return series that
        # then fail to match anyone in resource_id_map/numeric_id_map --
        # a paid call for a guaranteed-unmatched result. compute_instance
        # matches via numeric_id_map only (see _resolve_compute_instance);
        # every other resolver matches via resource_id_map -- check
        # whichever one this service's resolver actually uses.
        resource_id_map = resource_id_maps.get(service, {})
        has_resources = bool(numeric_id_map) if service == "compute_instance" else bool(resource_id_map)
        if not has_resources:
            logger.info(
                f"{metric_type}: skipped -- zero '{service}' resources for this "
                f"account, avoids a paid list_time_series call with nothing to match"
            )
            continue

        try:
            request = {
                "name": project_name,
                "filter": f'metric.type = "{metric_type}"',
                "interval": interval,
                "view": monitoring_v3.ListTimeSeriesRequest.TimeSeriesView.FULL,
            }
            aggregation = _aggregation_for(monitoring_v3, client, project_name, metric_type,
                                           service, _statistic_for(service, row["metric_name"]))
            if aggregation is not None:
                request["aggregation"] = aggregation
            time_series = client.list_time_series(request=request)
        except Exception as e:
            result["errors"].append(f"{metric_type}: {e}")
            continue

        # metrics_rows: (resource_db_id, metric_name, value) -> latest
        #   value only, upserted into `metrics` for alert_evaluator.py.
        # history_rows: (resource_db_id, metric_name, value, timestamp)
        #   -> every returned datapoint, appended into `metric_history`.
        # metric_name here is row["metric_name"] -- metric_catalog's exact
        # stored name, matching what alert_evaluator.py's join expects
        # (same convention Azure Phase 2 uses).
        metrics_rows = []
        history_rows = []
        unmatched = 0
        series_returned = 0
        scale = _scale_for(service, row["metric_name"])
        try:
            for ts in time_series:
                series_returned += 1
                if not ts.points:
                    continue
                resource_db_id = resolver(
                    project_id, dict(ts.resource.labels), resource_id_map, numeric_id_map
                )
                if resource_db_id is None:
                    unmatched += 1
                    continue

                # Cloud Monitoring returns points newest-first; write every
                # point to history, and points[0] (the newest) as the
                # latest value -- same "full history + latest cache" split
                # as AWS/Azure's direct-fetch collectors.
                for point in ts.points:
                    value = _point_value(point)
                    if value is None:
                        continue
                    value *= scale
                    # proto-plus exposes Timestamp fields as native
                    # datetime.datetime objects on read -- NOT tested
                    # against a live response here, verify on the server.
                    history_rows.append(
                        (resource_db_id, row["metric_name"], value, point.interval.end_time)
                    )
                latest_value = _point_value(ts.points[0])
                if latest_value is not None:
                    metrics_rows.append((resource_db_id, row["metric_name"], latest_value * scale))
        except Exception as e:
            _record_usage(series_returned)
            result["errors"].append(f"{metric_type}: error parsing results: {e}")
            continue
        _record_usage(series_returned)

        if metrics_rows:
            write_metrics_batch(metrics_rows)
            result["pushed"] += len(metrics_rows)
        if history_rows:
            write_metric_history_batch(history_rows)
        if unmatched:
            result["errors"].append(
                f"{metric_type}: {unmatched} time series had no matching resource in "
                f"DB (resolver ran but found no match -- check discovery has run "
                f"recently, or that resources.tags._gcp_numeric_id is populated for "
                f"compute_instance rows discovered before this fix)"
            )

    return result


# ── Aggregation (polling audit 2026-09-23) ──────────────────────────────
# Without an aggregation, ListTimeSeries returned one billed series per
# label combination (e.g. every Cloud Run response_code) and raw
# DISTRIBUTION points, which _point_value() cannot read -- latency metrics
# were paid for and thrown away. Now: per-series aligner chosen from the
# metric's descriptor, reduced to ONE series per resource by grouping on
# exactly the resource labels the resolver needs.
try:
    from app.providers.gcp.severity_tiers import REMOVED_METRICS as _REMOVED_METRICS
except Exception:  # isolated test loader without the real package tree
    _REMOVED_METRICS = {"compute_instance": {"cpu/usage_time", "uptime_total"}}

_GROUP_BY = {
    "compute_instance":        ["resource.labels.instance_id"],
    "gcs_bucket":              ["resource.labels.bucket_name"],
    "cloudsql_instance":       ["resource.labels.database_id"],
    "cloud_run_service":       ["resource.labels.location", "resource.labels.service_name"],
    "gke_cluster":             ["resource.labels.location", "resource.labels.cluster_name"],
    "cloudfunctions_function": ["resource.labels.region", "resource.labels.function_name"],
    "pubsub_topic":            ["resource.labels.topic_id"],
    "pubsub_subscription":     ["resource.labels.subscription_id"],
    "cloud_lb":                ["resource.labels.forwarding_rule_name", "resource.labels.region"],
    "redis_instance":          ["resource.labels.region", "resource.labels.instance_id"],
    "bigquery_project":        ["resource.labels.dataset_id"],
    "spanner_instance":        ["resource.labels.instance_id"],
    "firestore_database":      ["resource.labels.database_id"],
    "nat_gateway":             ["resource.labels.region", "resource.labels.router_id",
                                "resource.labels.gateway_name"],
}

_DESCRIPTOR_CACHE = {}   # metric_type -> (kind, value_type) names, or None

# metric type = catalogue namespace + "/" + metric_name, except where a service's metrics span several Cloud Monitoring
# families. Cloud Storage's API and network metrics are storage.googleapis.com/api/... and .../network/..., NOT under
# the catalogue namespace storage.googleapis.com/storage (which would give .../storage/api/request_count -- no such type).
_METRIC_TYPE_OVERRIDES = {
    ("gcs_bucket", "api/request_count"):         "storage.googleapis.com/api/request_count",
    ("gcs_bucket", "network/sent_bytes_count"):  "storage.googleapis.com/network/sent_bytes_count",
}


def metric_type_for(service, namespace, metric_name):
    """The Cloud Monitoring metric type queried for a catalogue row."""
    return _METRIC_TYPE_OVERRIDES.get((service, metric_name)) or f"{namespace}/{metric_name}"

# Cloud Monitoring reports utilization / ratio metrics as a 0-1 FRACTION (unit "1" or "10^2.%"), but the catalogue's
# "Percent" unit -- what thresholds, the UI formatter and AWS/Azure parity all assume -- is 0-100. Every curated GCP
# metric declared "Percent" is such a fraction, so it is multiplied by 100 here, once, before it is stored.
_PERCENT_SCALE = 100.0

# DELTA metrics reported in CPU-seconds (unit s{CPU}) are only meaningful as a per-second RATE (= cores busy).
_RATE_METRIC_TYPES = frozenset({"redis.googleapis.com/stats/cpu_utilization"})


def _unit_for(service, metric_name):
    try:
        from app.providers.gcp.metric_catalog_data import CURATED
        entry = CURATED.get(service)
        if entry:
            for m in entry[3]:
                if m[0] == metric_name:
                    return m[1]
    except Exception:
        pass
    return None


# Metrics whose API unit differs from the catalogue unit by a constant factor (checked against the metric reference).
_VALUE_SCALE = {
    ("cloudfunctions_function", "execution_times"): 1e-6,   # API: nanoseconds -> catalogue: MilliSeconds
}


def _scale_for(service, metric_name):
    """Multiplier applied to every stored value of this metric: an explicit unit conversion from _VALUE_SCALE,
    else 100 for catalogue "Percent" (0-1 fraction -> 0-100), else 1."""
    explicit = _VALUE_SCALE.get((service, metric_name))
    if explicit is not None:
        return explicit
    return _PERCENT_SCALE if _unit_for(service, metric_name) == "Percent" else 1.0


def _statistic_for(service, metric_name):
    try:
        from app.providers.gcp.metric_catalog_data import CURATED
        entry = CURATED.get(service)
        if entry:
            for m in entry[3]:
                if m[0] == metric_name:
                    return m[2]
    except Exception:
        pass
    return "Average"


def _descriptor(client, project_name, metric_type):
    """(metric_kind, value_type) enum names; descriptor reads return no
    time series, so they are not billed under the per-series meter."""
    if metric_type not in _DESCRIPTOR_CACHE:
        try:
            d = client.get_metric_descriptor(name=f"{project_name}/metricDescriptors/{metric_type}")
            _DESCRIPTOR_CACHE[metric_type] = (d.metric_kind.name, d.value_type.name)
        except Exception as e:
            logger.info(f"{metric_type}: descriptor lookup failed ({e}) -- querying unaggregated")
            _DESCRIPTOR_CACHE[metric_type] = None
    return _DESCRIPTOR_CACHE[metric_type]


def _choose_aligner(kind, value_type, statistic, rate=False):
    """(aligner, reducer) enum-member names, or None for no aggregation. rate=True: per-second rate of a
    DELTA / CUMULATIVE metric (CPU-seconds -> cores busy)."""
    if value_type == "STRING":
        return None
    if rate and kind in ("DELTA", "CUMULATIVE") and value_type in ("DOUBLE", "INT64"):
        return ("ALIGN_RATE", "REDUCE_MEAN")
    if value_type == "DISTRIBUTION":
        return ("ALIGN_DELTA", "REDUCE_MEAN") if kind == "CUMULATIVE" else ("ALIGN_MEAN", "REDUCE_MEAN")
    if value_type == "BOOL":
        return ("ALIGN_FRACTION_TRUE", "REDUCE_MEAN")
    stat = (statistic or "Average").lower()
    if stat == "total":
        aligner = {"DELTA": "ALIGN_SUM", "CUMULATIVE": "ALIGN_DELTA"}.get(kind, "ALIGN_MEAN")
        return (aligner, "REDUCE_SUM")
    if stat == "maximum":
        return ("ALIGN_DELTA" if kind == "CUMULATIVE" else "ALIGN_MAX", "REDUCE_MAX")
    if stat == "minimum":
        return ("ALIGN_DELTA" if kind == "CUMULATIVE" else "ALIGN_MIN", "REDUCE_MIN")
    return ("ALIGN_RATE" if kind == "CUMULATIVE" else "ALIGN_MEAN", "REDUCE_MEAN")


def _aggregation_for(monitoring_v3, client, project_name, metric_type, service, statistic):
    try:
        desc = _descriptor(client, project_name, metric_type)
        if desc is None:
            return None
        choice = _choose_aligner(desc[0], desc[1], statistic, rate=metric_type in _RATE_METRIC_TYPES)
        if choice is None:
            return None
        Aggregation = monitoring_v3.Aggregation
        agg = {
            "alignment_period": {"seconds": 60},
            "per_series_aligner": getattr(Aggregation.Aligner, choice[0]),
        }
        group_by = _GROUP_BY.get(service)
        if group_by:
            agg["cross_series_reducer"] = getattr(Aggregation.Reducer, choice[1])
            agg["group_by_fields"] = list(group_by)
        return agg
    except Exception as e:
        logger.info(f"{metric_type}: aggregation unavailable ({e}) -- querying unaggregated")
        return None


def _record_usage(series):
    try:
        from app.collector import api_usage
        api_usage.record("gcp", _CURRENT_TIER, calls=1, units=series)
    except Exception:
        pass


_CURRENT_TIER = "unknown"


def _mark_synced(account_pk):
    """Overview reads last_synced_at; only the AWS runner used to set it."""
    conn = get_connection(); cur = conn.cursor()
    try:
        cur.execute("UPDATE aws_accounts SET last_synced_at = NOW() WHERE id = %s", (account_pk,))
        conn.commit()
    finally:
        cur.close(); conn.close()


def collect_all_gcp_accounts(categories=None, only_metric_names=None, window_seconds: int = _WINDOW_SECONDS,
                             tier_label: str = "unknown") -> dict:
    """Runs collect_account_metrics() for every active GCP account. Used by the scheduler.
    categories, only_metric_names, window_seconds: see collect_account_metrics()'s docstring."""
    global _CURRENT_TIER
    _CURRENT_TIER = tier_label
    conn = get_connection(); cur = conn.cursor(dictionary=True)
    try:
        cur.execute("""
            SELECT * FROM aws_accounts
            WHERE status = 'active' AND provider = 'gcp'
        """)
        accounts = cur.fetchall()
    finally:
        cur.close(); conn.close()

    totals = {"accounts": len(accounts), "pushed": 0, "errors": []}
    for account in accounts:
        r = collect_account_metrics(account, categories=categories, only_metric_names=only_metric_names,
                                     window_seconds=window_seconds)
        totals["pushed"] += r["pushed"]
        if r["pushed"]:
            _mark_synced(account["id"])
        if r["errors"]:
            totals["errors"].append({"account_id": account["id"], "errors": r["errors"]})
            for e in r["errors"]:
                logger.warning(f"[gcp collector] account={account['id']} {e}")
    return totals
