# app/providers/gcp/discovery.py
"""
Real GCP resource discovery. Mirrors app.collector.discovery.runner's
contract: writes/updates rows in `resources`, scoped to a single account,
called from GCPProvider.

Covers all 16 services curated in app.providers.gcp.metric_catalog_data
(4 core + 12 extended). Compute + Storage use the google-cloud-* client
libraries; Cloud SQL uses the SQL Admin API via google-api-python-client
(no dedicated google-cloud library exists for it). Every new client/method
below was verified by import + signature inspection in a sandbox (no live
GCP project was available to exercise these end-to-end) — see per-function
notes for the handful of services (BigQuery, Firestore, Spanner) that
don't fit the "list resources of type X" shape the others share.
"""
import json
import logging
import re

from google.oauth2 import service_account as gcp_service_account
from google.cloud import compute_v1
from google.cloud import storage as gcs
from google.cloud import run_v2
from google.cloud import container_v1
from google.cloud import functions_v2
from google.cloud import pubsub_v1
from google.cloud import redis_v1
from google.cloud import bigquery
from google.cloud import firestore_admin_v1
from google.cloud.spanner_admin_instance_v1 import InstanceAdminClient as SpannerInstanceAdminClient
from googleapiclient.discovery import build as gapi_build
from google.cloud import asset_v1

logger = logging.getLogger(__name__)

try:
    from app.providers.gcp.metric_catalog_data import CURATED as _CURATED
    _CURATED_SERVICE_KEYS = frozenset(_CURATED)
except Exception:  # pragma: no cover - import guard only
    _CURATED_SERVICE_KEYS = frozenset()

SCOPES = ["https://www.googleapis.com/auth/cloud-platform.read-only"]


def _credentials(sa_key_json: str):
    info = json.loads(sa_key_json)
    return gcp_service_account.Credentials.from_service_account_info(info, scopes=SCOPES)


def _upsert_resource(cursor, account_id, resource_type, resource_id, name, tags, region,
                      normalized_resource_type):
    # last_seen_at = NOW() on every call. Recurring GCP discovery now exists
    # (multicloud_scheduler._run_gcp_discovery, every 15 min by default), so the
    # metrics collector skips rows not seen for 48 h (metrics_collector.
    # STALE_RESOURCE_HOURS) -- the same rule AWS applies. That is only safe BECAUSE
    # discovery recurs: without it a resource untouched for weeks between manual
    # syncs would be treated as gone. See 042_resource_last_seen_tracking.sql.
    cursor.execute("""
        INSERT INTO resources
            (aws_account_id, resource_type, resource_id, name, tags, region, normalized_resource_type, last_seen_at)
        VALUES (%s, %s, %s, %s, %s, %s, %s, NOW())
        ON DUPLICATE KEY UPDATE
            name = VALUES(name),
            tags = VALUES(tags),
            region = VALUES(region),
            normalized_resource_type = VALUES(normalized_resource_type),
            last_seen_at = NOW()
    """, (account_id, resource_type, resource_id, name, json.dumps(tags or {}), region,
          normalized_resource_type))


def _discover_compute_instances(creds, project_id, account_id, cursor) -> int:
    client = compute_v1.InstancesClient(credentials=creds)
    count = 0
    for zone, response in client.aggregated_list(project=project_id):
        if not response.instances:
            continue
        zone_name = zone.split("/")[-1]
        for inst in response.instances:
            labels = dict(inst.labels or {})
            # Cloud Monitoring's gce_instance monitored resource only exposes
            # the NUMERIC instance ID (see
            # https://docs.cloud.google.com/monitoring/api/resources#tag_gce_instance),
            # never the name -- but resource_id below (and everything else this
            # app matches against) is name-based. Stash the numeric ID discovery
            # already has in hand so Phase 3's direct-fetch collector
            # (app/providers/gcp/metrics_collector.py) can resolve metrics back
            # to this resource without an extra API call. See
            # apply_gcp_direct_metrics_fetch.py.
            labels["_gcp_numeric_id"] = str(inst.id)
            resource_id = f"projects/{project_id}/zones/{zone_name}/instances/{inst.name}"
            _upsert_resource(
                cursor, account_id, "compute_instance", resource_id, inst.name,
                labels, zone_name, "compute",
            )
            count += 1
    return count


def _discover_gcs_buckets(creds, project_id, account_id, cursor) -> int:
    client = gcs.Client(project=project_id, credentials=creds)
    count = 0
    for bucket in client.list_buckets():
        resource_id = f"projects/{project_id}/buckets/{bucket.name}"
        _upsert_resource(
            cursor, account_id, "gcs_bucket", resource_id, bucket.name,
            dict(bucket.labels or {}), bucket.location or "", "storage",
        )
        count += 1
    return count


def _discover_cloudsql_instances(creds, project_id, account_id, cursor) -> int:
    service = gapi_build("sqladmin", "v1beta4", credentials=creds, cache_discovery=False)
    count = 0
    req = service.instances().list(project=project_id)
    while req is not None:
        resp = req.execute()
        for inst in resp.get("items", []):
            resource_id = f"projects/{project_id}/instances/{inst['name']}"
            _upsert_resource(
                cursor, account_id, "cloudsql_instance", resource_id, inst["name"],
                dict(inst.get("settings", {}).get("userLabels", {}) or {}),
                inst.get("region", ""), "database",
            )
            count += 1
        req = service.instances().list_next(previous_request=req, previous_response=resp)
    return count


# Cloud Run is regional with no "list across all regions" call, so we probe
# the same set of regions offered in the onboarding UI's GCP region picker.
# A region with no Cloud Run services (or where the API isn't enabled)
# raises here — caught and skipped per-region rather than failing the
# whole discovery run.
CLOUD_RUN_REGIONS = [
    "asia-south1", "asia-south2", "asia-southeast1", "asia-east1", "asia-northeast1",
    "australia-southeast1", "us-central1", "us-east1", "us-west1",
    "europe-west1", "europe-west2", "europe-central2",
]


def _discover_cloud_run(creds, project_id, account_id, cursor) -> int:
    client = run_v2.ServicesClient(credentials=creds)
    count = 0
    for region in CLOUD_RUN_REGIONS:
        parent = f"projects/{project_id}/locations/{region}"
        try:
            for svc in client.list_services(parent=parent):
                name = svc.name.split("/")[-1]
                resource_id = svc.name  # projects/{p}/locations/{r}/services/{name}
                _upsert_resource(
                    cursor, account_id, "cloud_run_service", resource_id, name,
                    dict(svc.labels or {}), region, "compute",
                )
                count += 1
        except Exception as e:
            logger.debug(f"Cloud Run discovery skipped for {project_id}/{region}: {e}")
    return count


def _discover_gke_clusters(creds, project_id, account_id, cursor) -> int:
    client = container_v1.ClusterManagerClient(credentials=creds)
    count = 0
    resp = client.list_clusters(parent=f"projects/{project_id}/locations/-")
    for cluster in resp.clusters:
        location = cluster.location or cluster.zone
        resource_id = f"projects/{project_id}/locations/{location}/clusters/{cluster.name}"
        _upsert_resource(
            cursor, account_id, "gke_cluster", resource_id, cluster.name,
            dict(cluster.resource_labels or {}), location, "compute",
        )
        count += 1
    return count


def _discover_gke_nodes(creds, project_id, account_id, cursor) -> int:
    # The Cluster Manager API doesn't expose individual nodes directly —
    # node counts live per node pool (cluster.node_pools[].initial_node_count
    # / cluster.node_pools[].autoscaling). Register one resource per node
    # pool (matching the "GKE Nodes" curated service, whose metrics are
    # pool-scoped anyway), rather than trying to enumerate raw Compute
    # Engine instances a second time (already covered by compute_instance).
    client = container_v1.ClusterManagerClient(credentials=creds)
    count = 0
    resp = client.list_clusters(parent=f"projects/{project_id}/locations/-")
    for cluster in resp.clusters:
        location = cluster.location or cluster.zone
        for pool in cluster.node_pools:
            resource_id = (
                f"projects/{project_id}/locations/{location}/clusters/"
                f"{cluster.name}/nodePools/{pool.name}"
            )
            _upsert_resource(
                cursor, account_id, "gke_node", resource_id, f"{cluster.name}/{pool.name}",
                {}, location, "compute",
            )
            count += 1
    return count


def _discover_cloudfunctions(creds, project_id, account_id, cursor) -> int:
    client = functions_v2.FunctionServiceClient(credentials=creds)
    count = 0
    for fn in client.list_functions(parent=f"projects/{project_id}/locations/-"):
        name = fn.name.split("/")[-1]
        # location is the 4th path segment: projects/{p}/locations/{loc}/functions/{name}
        parts = fn.name.split("/")
        location = parts[3] if len(parts) > 3 else ""
        _upsert_resource(
            cursor, account_id, "cloudfunctions_function", fn.name, name,
            dict(fn.labels or {}), location, "compute",
        )
        count += 1
    return count


def _discover_pubsub_topics(creds, project_id, account_id, cursor) -> int:
    client = pubsub_v1.PublisherClient(credentials=creds)
    count = 0
    for topic in client.list_topics(project=f"projects/{project_id}"):
        name = topic.name.split("/")[-1]
        _upsert_resource(
            cursor, account_id, "pubsub_topic", topic.name, name,
            dict(topic.labels or {}), "global", "messaging",
        )
        count += 1
    return count


def _discover_pubsub_subscriptions(creds, project_id, account_id, cursor) -> int:
    client = pubsub_v1.SubscriberClient(credentials=creds)
    count = 0
    for sub in client.list_subscriptions(project=f"projects/{project_id}"):
        name = sub.name.split("/")[-1]
        _upsert_resource(
            cursor, account_id, "pubsub_subscription", sub.name, name,
            dict(sub.labels or {}), "global", "messaging",
        )
        count += 1
    return count


def _discover_cloud_lb(creds, project_id, account_id, cursor) -> int:
    # "Cloud Load Balancing" spans several underlying resource kinds
    # (global HTTP(S) LB, regional internal/network LB). Forwarding rules
    # are the one object type that exists for every LB flavor — a global
    # forwarding rule for global LBs, a regional one for regional LBs —
    # so counting both gives an accurate total without double-counting
    # backend services, which can be shared across multiple LBs.
    count = 0
    global_client = compute_v1.GlobalForwardingRulesClient(credentials=creds)
    for rule in global_client.list(project=project_id):
        resource_id = f"projects/{project_id}/global/forwardingRules/{rule.name}"
        _upsert_resource(
            cursor, account_id, "cloud_lb", resource_id, rule.name,
            dict(rule.labels or {}), "global", "networking",
        )
        count += 1

    regional_client = compute_v1.ForwardingRulesClient(credentials=creds)
    for region, response in regional_client.aggregated_list(project=project_id):
        if not response.forwarding_rules:
            continue
        region_name = region.split("/")[-1]
        for rule in response.forwarding_rules:
            resource_id = f"projects/{project_id}/regions/{region_name}/forwardingRules/{rule.name}"
            _upsert_resource(
                cursor, account_id, "cloud_lb", resource_id, rule.name,
                dict(rule.labels or {}), region_name, "networking",
            )
            count += 1
    return count


def _discover_redis_instances(creds, project_id, account_id, cursor) -> int:
    client = redis_v1.CloudRedisClient(credentials=creds)
    count = 0
    for inst in client.list_instances(parent=f"projects/{project_id}/locations/-"):
        name = inst.name.split("/")[-1]
        parts = inst.name.split("/")
        location = parts[3] if len(parts) > 3 else ""
        _upsert_resource(
            cursor, account_id, "redis_instance", inst.name, name,
            dict(inst.labels or {}), location, "database",
        )
        count += 1
    return count


def _discover_bigquery_datasets(creds, project_id, account_id, cursor) -> int:
    # BigQuery has no "instance" concept — a dataset is the closest
    # analog to a monitorable resource unit. list_datasets() also
    # confirms the API is enabled / project actually uses BigQuery at all
    # (matches the "does this account use this service" question the
    # rest of discovery is answering).
    client = bigquery.Client(project=project_id, credentials=creds)
    count = 0
    for ds in client.list_datasets():
        resource_id = f"projects/{project_id}/datasets/{ds.dataset_id}"
        _upsert_resource(
            cursor, account_id, "bigquery_project", resource_id, ds.dataset_id,
            dict(ds.labels or {}) if hasattr(ds, "labels") else {}, "global", "analytics",
        )
        count += 1
    return count


def _discover_spanner_instances(creds, project_id, account_id, cursor) -> int:
    client = SpannerInstanceAdminClient(credentials=creds)
    count = 0
    for inst in client.list_instances(parent=f"projects/{project_id}"):
        name = inst.name.split("/")[-1]
        _upsert_resource(
            cursor, account_id, "spanner_instance", inst.name, name,
            dict(inst.labels or {}), inst.config.split("/")[-1] if inst.config else "", "database",
        )
        count += 1
    return count


def _discover_firestore_databases(creds, project_id, account_id, cursor) -> int:
    client = firestore_admin_v1.FirestoreAdminClient(credentials=creds)
    count = 0
    resp = client.list_databases(parent=f"projects/{project_id}")
    for db in resp.databases:
        name = db.name.split("/")[-1]
        _upsert_resource(
            cursor, account_id, "firestore_database", db.name, name,
            {}, getattr(db, "location_id", "") or "", "database",
        )
        count += 1
    return count


def _discover_nat_gateways(creds, project_id, account_id, cursor) -> int:
    # Cloud NAT is a sub-resource of a Router, not a standalone listable
    # object — enumerate routers, then each router's `.nats` entries.
    client = compute_v1.RoutersClient(credentials=creds)
    count = 0
    for region, response in client.aggregated_list(project=project_id):
        if not response.routers:
            continue
        region_name = region.split("/")[-1]
        for router in response.routers:
            for nat in (router.nats or []):
                resource_id = (
                    f"projects/{project_id}/regions/{region_name}/routers/"
                    f"{router.name}/nats/{nat.name}"
                )
                _upsert_resource(
                    cursor, account_id, "nat_gateway", resource_id, nat.name,
                    {}, region_name, "networking",
                )
                count += 1
    return count


def _gcp_relative_resource_path(uri: str) -> str | None:
    """
    GCP Disk.users entries are full resource URIs
    (https://www.googleapis.com/compute/v1/projects/.../instances/...),
    but this app's resource_id for compute_instance is the relative
    path only (projects/.../zones/.../instances/... -- see
    _discover_compute_instances above). Using the raw URI as-is would
    never match a real row, same class of mismatch the AWS Lambda
    event-source-mapping sync hit with EventSourceArn vs bare names.
    Strips everything up to and including the host, keeping "projects/"
    onward -- also a no-op passthrough if a future API version ever
    returns the relative path directly instead of the full URI.
    """
    if not uri:
        return None
    m = re.search(r"projects/.*", uri)
    return m.group(0) if m else None


def _discover_persistent_disks(creds, project_id, account_id, cursor) -> int:
    client = compute_v1.DisksClient(credentials=creds)
    count = 0
    attachments = []
    for zone, response in client.aggregated_list(project=project_id):
        if not response.disks:
            continue
        zone_name = zone.split("/")[-1]
        for disk in response.disks:
            resource_id = f"projects/{project_id}/zones/{zone_name}/disks/{disk.name}"
            _upsert_resource(
                cursor, account_id, "gce_persistent_disk", resource_id, disk.name,
                dict(disk.labels or {}), zone_name, "storage",
            )
            count += 1
            # Topology auto-sync follow-up (roadmap phase 4/7,
            # 2026-09-13), same "the data was already in the response"
            # principle as the AWS EC2<->EBS attachment sync. `users` is
            # a disk's list of attaching instance URIs (empty if
            # unattached) -- GCP allows multi-attach for some disk
            # types, hence a list here rather than the single
            # `attached_to` AWS's EBS model has.
            #
            # Refresh cadence note: unlike AWS's continuous 30s
            # describe-poll loop, this only runs when
            # discover_account_resources() runs -- account onboarding,
            # or a manual re-discovery trigger -- there is no periodic
            # GCP discovery loop in this app today. Real, correctly-
            # detected edges, just refreshed less often than AWS's.
            for user_uri in (disk.users or []):
                instance_id = _gcp_relative_resource_path(user_uri)
                if instance_id:
                    attachments.append((instance_id, resource_id))
    if attachments:
        try:
            from app.topology_sync import sync_auto_edges
            sync_auto_edges(account_id, "attached_to", attachments)
        except Exception as e:
            logger.warning(f"GCP persistent-disk attachment edge sync failed [account {account_id}]: {e}")
    return count


def detected_service_keys(counts: dict) -> set:
    """Service keys with at least one resource, from discover_account_resources()'s counts. The bookkeeping key
    `extended_via_asset_inventory` is a TOTAL, not a service -- it used to leak into this set (and from there into
    enable_metrics_for_services) at onboarding and in every discovery cycle."""
    return {k for k, v in (counts or {}).items() if v and k != "extended_via_asset_inventory"}


def discover_account_resources(account: dict, sa_key_json: str) -> dict:
    """Run discovery for a single GCP account. Returns a per-type count."""
    creds = _credentials(sa_key_json)
    project_id = account["project_id"]

    from app.db import get_connection
    conn = get_connection()
    cursor = conn.cursor()
    counts = {
        "compute_instance": 0, "gcs_bucket": 0, "cloudsql_instance": 0, "cloud_run_service": 0,
        "gke_cluster": 0, "gke_node": 0, "cloudfunctions_function": 0, "pubsub_topic": 0,
        "pubsub_subscription": 0, "cloud_lb": 0, "redis_instance": 0, "bigquery_project": 0,
        "spanner_instance": 0, "firestore_database": 0, "nat_gateway": 0, "gce_persistent_disk": 0,
        "extended_via_asset_inventory": 0,
    }
    # Same fail-open pattern as Azure: a service that's never been enabled
    # for this project (API not turned on) or hits a permissions gap
    # shouldn't abort discovery for every other service.
    steps = [
        ("compute_instance",         lambda: _discover_compute_instances(creds, project_id, account["id"], cursor)),
        ("gcs_bucket",               lambda: _discover_gcs_buckets(creds, project_id, account["id"], cursor)),
        ("cloudsql_instance",        lambda: _discover_cloudsql_instances(creds, project_id, account["id"], cursor)),
        ("cloud_run_service",        lambda: _discover_cloud_run(creds, project_id, account["id"], cursor)),
        ("gke_cluster",              lambda: _discover_gke_clusters(creds, project_id, account["id"], cursor)),
        ("gke_node",                 lambda: _discover_gke_nodes(creds, project_id, account["id"], cursor)),
        ("cloudfunctions_function",  lambda: _discover_cloudfunctions(creds, project_id, account["id"], cursor)),
        ("pubsub_topic",             lambda: _discover_pubsub_topics(creds, project_id, account["id"], cursor)),
        ("pubsub_subscription",      lambda: _discover_pubsub_subscriptions(creds, project_id, account["id"], cursor)),
        ("cloud_lb",                 lambda: _discover_cloud_lb(creds, project_id, account["id"], cursor)),
        ("redis_instance",           lambda: _discover_redis_instances(creds, project_id, account["id"], cursor)),
        ("bigquery_project",         lambda: _discover_bigquery_datasets(creds, project_id, account["id"], cursor)),
        ("spanner_instance",         lambda: _discover_spanner_instances(creds, project_id, account["id"], cursor)),
        ("firestore_database",       lambda: _discover_firestore_databases(creds, project_id, account["id"], cursor)),
        ("nat_gateway",              lambda: _discover_nat_gateways(creds, project_id, account["id"], cursor)),
        ("gce_persistent_disk",      lambda: _discover_persistent_disks(creds, project_id, account["id"], cursor)),
        ("extended_via_asset_inventory",
         lambda: discover_extended_via_asset_inventory(creds, project_id, account["id"], cursor)["matched"]),
    ]

    try:
        for key, fn in steps:
            try:
                counts[key] = fn()
            except Exception as e:
                logger.warning(f"GCP {key} discovery failed for {account.get('account_name')}: {e}")
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        cursor.close()
        conn.close()

    logger.info(f"GCP discovery for {account.get('account_name')}: {counts}")
    return counts


# ── Generic extended-tier detection (Cloud Asset Inventory) ──────────
#
# See fix_gcp_extended_service_detection.py for the full story on why
# this is shaped differently from the Azure equivalent: GCP's metric
# collector already works fleet-wide without `resources` rows, so the
# real gap here is auto-enable, not collection.

def _load_gcp_namespace_maps(cursor) -> tuple[dict, dict]:
    """
    Returns (exact_map, domain_map):
      exact_map:  full namespace (lowercased) -> service key
      domain_map: service-domain prefix (before first "/") -> service key,
                  ONLY for domains that map to exactly one service key
                  (ambiguous domains are deliberately excluded).
    """
    cursor.execute(
        "SELECT DISTINCT service, namespace FROM metric_catalog WHERE provider = \'gcp\' "
        "AND namespace IS NOT NULL AND namespace != \'\'"
    )
    rows = [(r[0], r[1]) for r in cursor.fetchall() if r[0] and r[1]]

    exact_map = {ns.lower(): service for service, ns in rows}

    domain_candidates = {}
    for service, ns in rows:
        domain = ns.split("/", 1)[0].lower()
        domain_candidates.setdefault(domain, set()).add(service)
    domain_map = {d: next(iter(s)) for d, s in domain_candidates.items() if len(s) == 1}

    return exact_map, domain_map


# Cloud Asset Inventory asset type -> curated service key, for the 16 services that have a dedicated discoverer.
# metric_catalog namespaces are METRIC families (cloudsql.googleapis.com/database, router.googleapis.com/nat, ...)
# and do not equal asset types (sqladmin.googleapis.com/Instance, compute.googleapis.com/Router), so matching on
# namespaces alone gave: Cloud SQL never detected; compute.googleapis.com/Instance and storage.googleapis.com/Bucket
# matched by namespace coincidence; run.googleapis.com/Revision, bigquery Table/Model/Routine etc. wrongly counted as
# the parent service via the "single service on this domain" fallback. Types listed here are authoritative.
_CURATED_ASSET_TYPES = {
    "compute.googleapis.com/instance": "compute_instance",
    "compute.googleapis.com/disk": "gce_persistent_disk",
    "storage.googleapis.com/bucket": "gcs_bucket",
    "sqladmin.googleapis.com/instance": "cloudsql_instance",
    "run.googleapis.com/service": "cloud_run_service",
    "container.googleapis.com/cluster": "gke_cluster",
    "container.googleapis.com/nodepool": "gke_node",
    "cloudfunctions.googleapis.com/cloudfunction": "cloudfunctions_function",
    "cloudfunctions.googleapis.com/function": "cloudfunctions_function",
    "pubsub.googleapis.com/topic": "pubsub_topic",
    "pubsub.googleapis.com/subscription": "pubsub_subscription",
    "compute.googleapis.com/forwardingrule": "cloud_lb",
    "compute.googleapis.com/globalforwardingrule": "cloud_lb",
    "redis.googleapis.com/instance": "redis_instance",
    "bigquery.googleapis.com/dataset": "bigquery_project",
    "spanner.googleapis.com/instance": "spanner_instance",
    "firestore.googleapis.com/database": "firestore_database",
}
# Service domains owned by a curated service. An asset type on one of these that is not listed above (Revision,
# Table, Snapshot, Firewall, Network, Router ...) is NOT a monitorable instance of that service -- skipped, never
# guessed through the domain fallback.
_CURATED_ASSET_DOMAINS = {t.split("/", 1)[0] for t in _CURATED_ASSET_TYPES} | {"router.googleapis.com"}


def _match_asset_type(asset_type: str, exact_map: dict, domain_map: dict):
    at = (asset_type or "").lower()
    if at in _CURATED_ASSET_TYPES:
        return _CURATED_ASSET_TYPES[at]
    domain = at.split("/", 1)[0]
    if domain in _CURATED_ASSET_DOMAINS:
        return None
    # Directory (non-curated) services only: exact namespace, else the domain if exactly one service owns it.
    if at in exact_map:
        return exact_map[at]
    return domain_map.get(domain)


def _scan_asset_inventory(creds, project_id, cursor):
    """
    Pure detection half of the Asset Inventory sweep -- makes NO database
    writes and does NOT call enable_metrics_for_services. Shared by
    discover_extended_via_asset_inventory (the real discovery cycle) and
    detect_extended_service_keys (the onboarding wizard's Test Connection
    preview, which has no account_id yet).

    Returns (matches, unrecognized): matches is a list of
    {"service_key", "id", "name", "tags", "location"} dicts.
    """
    exact_map, domain_map = _load_gcp_namespace_maps(cursor)
    if not exact_map and not domain_map:
        logger.warning("GCP extended discovery: metric_catalog has no gcp rows -- "
                        "run scripts/seed_multicloud_metric_catalog.py first. Skipping.")
        return [], set()

    client = asset_v1.AssetServiceClient(credentials=creds)
    request = asset_v1.ListAssetsRequest(
        parent=f"projects/{project_id}",
        content_type=asset_v1.ContentType.RESOURCE,
    )

    matches = []
    unrecognized = set()
    for asset in client.list_assets(request=request):
        service_key = _match_asset_type(asset.asset_type, exact_map, domain_map)
        if not service_key:
            unrecognized.add((asset.asset_type or "").lower())
            continue

        resource_data = {}
        location = None
        try:
            resource_data = dict(asset.resource.data) if asset.resource else {}
            location = asset.resource.location if asset.resource else None
        except Exception:
            pass  # best-effort -- some asset types don't populate resource.data the same way

        name = resource_data.get("name") or asset.name
        tags = resource_data.get("labels") or {}
        matches.append({"service_key": service_key, "id": asset.name, "name": name,
                         "tags": tags, "location": location})

    return matches, unrecognized


def discover_extended_via_asset_inventory(creds, project_id, account_id, cursor) -> dict:
    """
    One generic Cloud Asset Inventory query enumerates EVERY resource in
    the project, any type. Matches get a `resources` row AND are handed
    straight to enable_metrics_for_services() -- this is what actually
    closes GCP's gap: auto-enable was the missing piece, not resource
    inventory (collection already works fleet-wide once enabled).

    An asset type matching nothing in metric_catalog is logged (capped,
    deduplicated) and left alone -- not silently made to look monitorable.

    Returns {"matched": int, "unrecognized_types": sorted list capped at 20}.
    """
    matches, unrecognized = _scan_asset_inventory(creds, project_id, cursor)

    # The 16 curated services have dedicated discoverers that already wrote their rows (with their own resource_id
    # format). Writing the Asset Inventory copy as well created a SECOND row per resource under another id
    # ("//compute.googleapis.com/projects/..." vs "projects/.../instances/..."): counted twice in the UI, never
    # matched by the collector. This sweep therefore only files directory (non-curated) services.
    matches = [m for m in matches if m["service_key"] not in _CURATED_SERVICE_KEYS]

    matched_service_keys = set()
    for m in matches:
        _upsert_resource(cursor, account_id, m["service_key"], m["id"], m["name"],
                          m["tags"], m["location"], "other")
        matched_service_keys.add(m["service_key"])

    if unrecognized:
        logger.info(
            f"GCP extended discovery: {len(unrecognized)} asset type(s) with no "
            f"metric_catalog entry (not monitorable until reviewed/added): "
            f"{sorted(unrecognized)[:20]}"
        )

    if matched_service_keys:
        from app.api.metric_catalog import enable_metrics_for_services
        result = enable_metrics_for_services(account_id, matched_service_keys, provider="gcp", source="discovered")
        if result["added"]:
            logger.info(
                f"GCP extended discovery: auto-enabled {result['added']} metric(s) "
                f"across services={result['services']}"
            )

    return {"matched": len(matches), "unrecognized_types": sorted(unrecognized)[:20]}


def detect_extended_service_keys(creds, project_id, cursor) -> set:
    """
    Read-only variant for the onboarding wizard's Test Connection preview,
    where no account_id exists yet to write resource rows against, and
    nothing should be auto-enabled before the account is even saved. Same
    detection as discover_extended_via_asset_inventory, just the set of
    matched service keys.
    """
    matches, _ = _scan_asset_inventory(creds, project_id, cursor)
    return {m["service_key"] for m in matches}
