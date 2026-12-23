# app/providers/azure/discovery.py
"""
Real Azure resource discovery via azure-mgmt SDKs. Mirrors
app.collector.discovery.runner's contract: writes/updates rows in
`resources`, scoped to a single account, called from AzureProvider.

Covers all 19 services curated in app.providers.azure.metric_catalog_data
(4 core + 15 extended). Every _discover_* function below was written
against azure-mgmt SDK client/method signatures verified by instantiating
each client with a dummy credential and introspecting its operations
group in a sandbox (no live Azure account was available to exercise these
end-to-end) — see the per-function notes for method choices that weren't
obvious (e.g. Redis/KeyVault have no namespace-wide `.list()`, VNet
Gateways require enumerating resource groups first).
"""
import json
import logging

from azure.identity import ClientSecretCredential
from azure.mgmt.compute import ComputeManagementClient
from azure.mgmt.storage import StorageManagementClient
from azure.mgmt.sql import SqlManagementClient
from azure.mgmt.web import WebSiteManagementClient
from azure.mgmt.containerservice import ContainerServiceClient
from azure.mgmt.cosmosdb import CosmosDBManagementClient
from azure.mgmt.redis import RedisManagementClient
from azure.mgmt.servicebus import ServiceBusManagementClient
from azure.mgmt.eventhub import EventHubManagementClient
from azure.mgmt.network import NetworkManagementClient
from azure.mgmt.keyvault import KeyVaultManagementClient
from azure.mgmt.containerinstance import ContainerInstanceManagementClient
from azure.mgmt.cdn import CdnManagementClient
from azure.mgmt.datafactory import DataFactoryManagementClient
from azure.mgmt.resourcegraph import ResourceGraphClient
from azure.mgmt.resourcegraph.models import QueryRequest, QueryRequestOptions
# ResourceManagementClient is NOT importable from azure.mgmt.resource's
# top-level package on the azure-mgmt-resource version range pinned in
# requirements.txt (23-27) — confirmed in sandbox; must come from the
# .resources submodule. Same gotcha noted previously for SubscriptionClient.
from azure.mgmt.resource.resources import ResourceManagementClient

from app.db import get_connection

logger = logging.getLogger(__name__)


def _credential(account: dict, secret: str) -> ClientSecretCredential:
    return ClientSecretCredential(
        tenant_id=account["tenant_id"],
        client_id=account["client_id"],
        client_secret=secret,
    )


def _upsert_resource(cursor, account_id, resource_type, resource_id, name, tags, region,
                      normalized_resource_type):
    # Same reasoning as app/providers/gcp/discovery.py's twin function:
    # last_seen_at is recorded, but not used for staleness filtering
    # yet -- Azure discovery has no recurring schedule either, only
    # onboarding + manual "Settings -> resource sync". See
    # 042_resource_last_seen_tracking.sql.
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


def _discover_vms(compute_client, account_id, cursor) -> int:
    count = 0
    for vm in compute_client.virtual_machines.list_all():
        _upsert_resource(
            cursor, account_id, "vm", vm.id, vm.name,
            dict(vm.tags or {}), vm.location, "compute",
        )
        count += 1
    return count


def _discover_storage_accounts(storage_client, account_id, cursor) -> int:
    count = 0
    for sa in storage_client.storage_accounts.list():
        _upsert_resource(
            cursor, account_id, "storage_account", sa.id, sa.name,
            dict(sa.tags or {}), sa.location, "storage",
        )
        count += 1
    return count


def _discover_sql_databases(sql_client, account_id, cursor) -> int:
    count = 0
    for server in sql_client.servers.list():
        # server.id looks like .../resourceGroups/{rg}/providers/Microsoft.Sql/servers/{name}
        rg = server.id.split("/resourceGroups/")[1].split("/")[0]
        for db in sql_client.databases.list_by_server(rg, server.name):
            if db.name == "master":
                continue
            _upsert_resource(
                cursor, account_id, "sql_database", db.id, f"{server.name}/{db.name}",
                dict(db.tags or {}), db.location, "database",
            )
            count += 1
    return count


def _discover_app_services(web_client, account_id, cursor) -> int:
    # web_apps.list() returns BOTH regular Web Apps and Function Apps —
    # Function Apps are just Sites with "functionapp" in their `kind`
    # string (e.g. "functionapp", "functionapp,linux"). Split them out
    # here so each lands under its own metric_catalog service key instead
    # of function apps silently being counted (and monitored) as app_service.
    count = 0
    for site in web_client.web_apps.list():
        if "functionapp" in (site.kind or ""):
            continue
        _upsert_resource(
            cursor, account_id, "app_service", site.id, site.name,
            dict(site.tags or {}), site.location, "compute",
        )
        count += 1
    return count


def _discover_function_apps(web_client, account_id, cursor) -> int:
    count = 0
    for site in web_client.web_apps.list():
        if "functionapp" not in (site.kind or ""):
            continue
        _upsert_resource(
            cursor, account_id, "function_app", site.id, site.name,
            dict(site.tags or {}), site.location, "compute",
        )
        count += 1
    return count


def _discover_vmss(compute_client, account_id, cursor) -> int:
    count = 0
    for vmss in compute_client.virtual_machine_scale_sets.list_all():
        _upsert_resource(
            cursor, account_id, "vmss", vmss.id, vmss.name,
            dict(vmss.tags or {}), vmss.location, "compute",
        )
        count += 1
    return count


def _discover_aks_clusters(cred, sub_id, account_id, cursor) -> int:
    client = ContainerServiceClient(cred, sub_id)
    count = 0
    for cluster in client.managed_clusters.list():
        _upsert_resource(
            cursor, account_id, "aks_cluster", cluster.id, cluster.name,
            dict(cluster.tags or {}), cluster.location, "compute",
        )
        count += 1
    return count


def _discover_cosmosdb_accounts(cred, sub_id, account_id, cursor) -> int:
    client = CosmosDBManagementClient(cred, sub_id)
    count = 0
    for acct in client.database_accounts.list():
        _upsert_resource(
            cursor, account_id, "cosmosdb_account", acct.id, acct.name,
            dict(acct.tags or {}), acct.location, "database",
        )
        count += 1
    return count


def _discover_redis_caches(cred, sub_id, account_id, cursor) -> int:
    # RedisManagementClient.redis has no subscription-wide `.list()` (only
    # `.list_by_resource_group` / `.list_by_subscription`) — confirmed by
    # inspecting the operations group directly; `.list_by_subscription()`
    # is the one that doesn't require enumerating resource groups first.
    client = RedisManagementClient(cred, sub_id)
    count = 0
    for cache in client.redis.list_by_subscription():
        _upsert_resource(
            cursor, account_id, "redis_cache", cache.id, cache.name,
            dict(cache.tags or {}), cache.location, "database",
        )
        count += 1
    return count


def _discover_service_bus_namespaces(cred, sub_id, account_id, cursor) -> int:
    client = ServiceBusManagementClient(cred, sub_id)
    count = 0
    for ns in client.namespaces.list():
        _upsert_resource(
            cursor, account_id, "service_bus_namespace", ns.id, ns.name,
            dict(ns.tags or {}), ns.location, "messaging",
        )
        count += 1
    return count


def _discover_eventhub_namespaces(cred, sub_id, account_id, cursor) -> int:
    client = EventHubManagementClient(cred, sub_id)
    count = 0
    for ns in client.namespaces.list():
        _upsert_resource(
            cursor, account_id, "eventhub_namespace", ns.id, ns.name,
            dict(ns.tags or {}), ns.location, "messaging",
        )
        count += 1
    return count


def _discover_load_balancers(net_client, account_id, cursor) -> int:
    count = 0
    for lb in net_client.load_balancers.list_all():
        _upsert_resource(
            cursor, account_id, "load_balancer", lb.id, lb.name,
            dict(lb.tags or {}), lb.location, "networking",
        )
        count += 1
    return count


def _discover_application_gateways(net_client, account_id, cursor) -> int:
    count = 0
    for agw in net_client.application_gateways.list_all():
        _upsert_resource(
            cursor, account_id, "application_gateway", agw.id, agw.name,
            dict(agw.tags or {}), agw.location, "networking",
        )
        count += 1
    return count


def _discover_vpn_gateways(net_client, resource_client, account_id, cursor) -> int:
    # VirtualNetworkGateways has no subscription-wide list — its `.list()`
    # requires a resource_group_name (verified via signature inspection),
    # unlike load_balancers/application_gateways which have `.list_all()`.
    # Enumerate resource groups first, same pattern AWS/GCP don't need but
    # Azure's ARM hierarchy does.
    count = 0
    for rg in resource_client.resource_groups.list():
        try:
            for gw in net_client.virtual_network_gateways.list(rg.name):
                _upsert_resource(
                    cursor, account_id, "vpn_gateway", gw.id, gw.name,
                    dict(gw.tags or {}), gw.location, "networking",
                )
                count += 1
        except Exception as e:
            logger.debug(f"VPN gateway discovery skipped for resource group {rg.name}: {e}")
    return count


def _discover_key_vaults(cred, sub_id, account_id, cursor) -> int:
    # vaults.list() (no suffix) returns generic Resource objects missing
    # location/tags — list_by_subscription() returns the full Vault model
    # these fields actually need. Confirmed via signature/return-type
    # inspection in sandbox.
    client = KeyVaultManagementClient(cred, sub_id)
    count = 0
    for kv in client.vaults.list_by_subscription():
        _upsert_resource(
            cursor, account_id, "key_vault", kv.id, kv.name,
            dict(kv.tags or {}), kv.location, "security",
        )
        count += 1
    return count


def _discover_container_instances(cred, sub_id, account_id, cursor) -> int:
    client = ContainerInstanceManagementClient(cred, sub_id)
    count = 0
    for cg in client.container_groups.list():
        _upsert_resource(
            cursor, account_id, "container_instance", cg.id, cg.name,
            dict(cg.tags or {}), cg.location, "compute",
        )
        count += 1
    return count


def _discover_cdn_profiles(cred, sub_id, account_id, cursor) -> int:
    client = CdnManagementClient(cred, sub_id)
    count = 0
    for profile in client.profiles.list():
        _upsert_resource(
            cursor, account_id, "cdn_profile", profile.id, profile.name,
            dict(profile.tags or {}), getattr(profile, "location", "global") or "global", "networking",
        )
        count += 1
    return count


def _discover_data_factories(cred, sub_id, account_id, cursor) -> int:
    client = DataFactoryManagementClient(cred, sub_id)
    count = 0
    for df in client.factories.list():
        _upsert_resource(
            cursor, account_id, "data_factory", df.id, df.name,
            dict(df.tags or {}), df.location, "analytics",
        )
        count += 1
    return count


def _discover_managed_disks(compute_client, account_id, cursor) -> int:
    count = 0
    attachments = []
    for disk in compute_client.disks.list():
        _upsert_resource(
            cursor, account_id, "managed_disk", disk.id, disk.name,
            dict(disk.tags or {}), disk.location, "storage",
        )
        count += 1
        # Topology auto-sync follow-up (roadmap phase 4/7, 2026-09-13),
        # same "the data was already in the response, just capture it"
        # principle as the AWS EC2<->EBS attachment sync. disk.managed_by
        # is the attaching VM's full ARM resource id when the disk is
        # attached (None otherwise) -- the SAME id shape _discover_vms()
        # above already stores as vm.id, so this needs no format
        # normalization the way EventSourceArn->bare-name did for AWS
        # Lambda mappings.
        #
        # Refresh cadence note: unlike AWS's continuous 30s describe-poll
        # loop, this only runs when discover_account_resources() runs --
        # account onboarding, or a manual re-discovery trigger (see
        # app/api/admin/accounts.py) -- there is no periodic Azure
        # discovery loop in this app today. Real, correctly-detected
        # edges, just refreshed less often than the AWS equivalent.
        if disk.managed_by:
            attachments.append((disk.managed_by, disk.id))
    if attachments:
        try:
            from app.topology_sync import sync_auto_edges
            sync_auto_edges(account_id, "attached_to", attachments)
        except Exception as e:
            logger.warning(f"Azure managed-disk attachment edge sync failed [account {account_id}]: {e}")
    return count


_STATE_QUERY = (
    "Resources | project id, state = coalesce(tostring(properties.extended.instanceView.powerState.code), "
    "tostring(properties.state), tostring(properties.status), tostring(properties.diskState), "
    "tostring(properties.statusOfPrimary), tostring(properties.provisioningState))"
)


def _sync_states(cred, sub_id, account_id):
    """One Resource Graph query fills resources.instance_state for every type (the UI's State column)."""
    client = ResourceGraphClient(cred)
    updates, token = [], None
    while True:
        options = QueryRequestOptions(skip_token=token) if token else None
        response = client.resources(QueryRequest(query=_STATE_QUERY, subscriptions=[sub_id], options=options))
        for row in response.data or []:
            state = (row.get("state") or "").split("/")[-1].lower()
            if state:
                state = "available" if state == "succeeded" else state
                updates.append((state[:30], account_id, row["id"]))
        token = response.skip_token
        if not token:
            break
    conn = get_connection(); cur = conn.cursor()
    try:
        cur.executemany("UPDATE resources SET instance_state = %s WHERE aws_account_id = %s AND resource_id = %s", updates)
        conn.commit()
    finally:
        cur.close(); conn.close()


def _prune_unseen(cursor, account_id, run_start, ok_types, rg_ok, failed_types):
    """Remove resources Azure no longer reports (deleted in the portal). Safety rules:
    only types whose listing succeeded this run are touched, and a run that would wipe every
    resource of the account is skipped (more likely a permission or API fault than a clean-up).
    Metric history cascades; open alerts resolve themselves because the resource row is gone."""
    cursor.execute("SELECT COUNT(*) FROM resources WHERE aws_account_id = %s", (account_id,))
    existing = cursor.fetchone()[0]
    where, params = "aws_account_id = %s AND last_seen_at < %s", [account_id, run_start]
    if rg_ok:   # the full Resource Graph sweep also completed: every type is covered except those that failed
        if failed_types:
            where += " AND resource_type NOT IN (" + ",".join(["%s"] * len(failed_types)) + ")"
            params += list(failed_types)
    elif ok_types:
        where += " AND resource_type IN (" + ",".join(["%s"] * len(ok_types)) + ")"
        params += list(ok_types)
    else:
        return 0
    cursor.execute(f"SELECT resource_type, name FROM resources WHERE {where}", params)
    gone = cursor.fetchall()
    if not gone:
        return 0
    if existing > 1 and len(gone) >= existing:
        logger.warning(f"[azure prune] account={account_id}: all {existing} resources look gone; skipping as a safety stop")
        return 0
    cursor.execute(f"DELETE FROM resources WHERE {where}", params)
    logger.info(f"[azure prune] account={account_id}: removed {len(gone)} deleted resource(s): "
                + ", ".join(f"{t}/{n}" for t, n in gone))
    return len(gone)


def discover_account_resources(account: dict, secret: str) -> dict:
    """Run discovery for a single Azure account. Returns a per-type count."""
    cred = _credential(account, secret)
    sub_id = account["subscription_id"]

    compute_client = ComputeManagementClient(cred, sub_id)
    storage_client = StorageManagementClient(cred, sub_id)
    sql_client = SqlManagementClient(cred, sub_id)
    web_client = WebSiteManagementClient(cred, sub_id)
    net_client = NetworkManagementClient(cred, sub_id)
    resource_client = ResourceManagementClient(cred, sub_id)

    conn = get_connection()
    cursor = conn.cursor()
    counts = {
        "vm": 0, "storage_account": 0, "sql_database": 0, "app_service": 0,
        "vmss": 0, "aks_cluster": 0, "function_app": 0, "cosmosdb_account": 0,
        "redis_cache": 0, "service_bus_namespace": 0, "eventhub_namespace": 0,
        "load_balancer": 0, "application_gateway": 0, "key_vault": 0,
        "container_instance": 0, "cdn_profile": 0, "vpn_gateway": 0,
        "data_factory": 0, "managed_disk": 0,
        "extended_via_resource_graph": 0,
    }
    # (count_key, fn) pairs. Each service is wrapped individually rather
    # than in one big try/except — a single service that's unregistered
    # for this subscription (e.g. Microsoft.ContainerService never
    # enabled) or hits a permissions gap shouldn't take down discovery for
    # every other service. Matches the fail-open design already used for
    # AWS's per-namespace collector fallback.
    steps = [
        ("vm",                    lambda: _discover_vms(compute_client, account["id"], cursor)),
        ("storage_account",       lambda: _discover_storage_accounts(storage_client, account["id"], cursor)),
        ("sql_database",          lambda: _discover_sql_databases(sql_client, account["id"], cursor)),
        ("app_service",           lambda: _discover_app_services(web_client, account["id"], cursor)),
        ("function_app",          lambda: _discover_function_apps(web_client, account["id"], cursor)),
        ("vmss",                  lambda: _discover_vmss(compute_client, account["id"], cursor)),
        ("managed_disk",          lambda: _discover_managed_disks(compute_client, account["id"], cursor)),
        ("aks_cluster",           lambda: _discover_aks_clusters(cred, sub_id, account["id"], cursor)),
        ("cosmosdb_account",      lambda: _discover_cosmosdb_accounts(cred, sub_id, account["id"], cursor)),
        ("redis_cache",           lambda: _discover_redis_caches(cred, sub_id, account["id"], cursor)),
        ("service_bus_namespace", lambda: _discover_service_bus_namespaces(cred, sub_id, account["id"], cursor)),
        ("eventhub_namespace",    lambda: _discover_eventhub_namespaces(cred, sub_id, account["id"], cursor)),
        ("load_balancer",         lambda: _discover_load_balancers(net_client, account["id"], cursor)),
        ("application_gateway",   lambda: _discover_application_gateways(net_client, account["id"], cursor)),
        ("vpn_gateway",           lambda: _discover_vpn_gateways(net_client, resource_client, account["id"], cursor)),
        ("key_vault",             lambda: _discover_key_vaults(cred, sub_id, account["id"], cursor)),
        ("container_instance",    lambda: _discover_container_instances(cred, sub_id, account["id"], cursor)),
        ("cdn_profile",           lambda: _discover_cdn_profiles(cred, sub_id, account["id"], cursor)),
        ("data_factory",          lambda: _discover_data_factories(cred, sub_id, account["id"], cursor)),
        ("extended_via_resource_graph", lambda: _rg_step()),
    ]
    rg_by_service = {}

    def _rg_step():
        out = discover_extended_via_resource_graph(cred, sub_id, account["id"], cursor)
        rg_by_service.update(out.get("by_service") or {})
        return out["matched"]

    try:
        cursor.execute("SELECT NOW()")
        run_start = cursor.fetchone()[0]
        ok_types, failed_types = [], []
        for key, fn in steps:
            try:
                counts[key] = fn()
                ok_types.append(key)
            except Exception as e:
                failed_types.append(key)
                logger.warning(f"Azure {key} discovery failed for {account.get('account_name')}: {e}")
        rg_ok = "extended_via_resource_graph" in ok_types
        typed_ok = [k for k in ok_types if k != "extended_via_resource_graph"]
        typed_failed = [k for k in failed_types if k != "extended_via_resource_graph"]
        try:
            _prune_unseen(cursor, account["id"], run_start, typed_ok, rg_ok, typed_failed)
        except Exception as e:
            logger.warning(f"[azure prune] account={account['id']} failed: {e}")
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        cursor.close()
        conn.close()

    # Services only the Resource Graph sweep saw (e.g. a catalogued service with no per-type function above) now
    # count as detected too, so onboarding / discovery auto-enable their default metrics.
    for svc, n in rg_by_service.items():
        if not counts.get(svc):
            counts[svc] = n

    try:
        _sync_states(cred, sub_id, account["id"])
    except Exception as e:
        logger.warning(f"[azure state] account={account['id']} failed: {e}")

    logger.info(f"Azure discovery for {account.get('account_name')}: {counts}")
    if not account.get("azure_alerts_imported_at"):
        try:
            from app.providers.azure.alert_import import import_alert_rules
            import_alert_rules(account, cred)
        except Exception as e:
            logger.warning(f"[azure alert import] account={account['id']} failed, will retry: {e}")
    return counts


# ── Generic extended-tier discovery (Resource Graph) ─────────────────
#
# Mirrors app.aws.resource_discovery's Tagging-API sweep, but for Azure:
# ONE Resource Graph query enumerates every resource in the subscription,
# any type, cross-referenced against metric_catalog so anything already
# registered (CURATED or DIRECTORY) gets a real `resources` row instead
# of sitting inert. See this module's own top-of-file docstring context
# and fix_azure_extended_resource_discovery.py for the full story.

_NAMESPACE_CATEGORY = {
    "microsoft.compute": "compute",
    "microsoft.storage": "storage",
    "microsoft.sql": "database",
    "microsoft.dbformysql": "database",
    "microsoft.dbforpostgresql": "database",
    "microsoft.documentdb": "database",
    "microsoft.cache": "database",
    "microsoft.network": "networking",
    "microsoft.keyvault": "security",
    "microsoft.recoveryservices": "security",
    "microsoft.security": "security",
    "microsoft.servicebus": "messaging",
    "microsoft.eventhub": "messaging",
    "microsoft.notificationhubs": "messaging",
    "microsoft.logic": "messaging",
    "microsoft.synapse": "analytics",
    "microsoft.databricks": "analytics",
    "microsoft.apimanagement": "networking",
    "microsoft.cdn": "networking",
    "microsoft.web": "compute",
    "microsoft.containerservice": "compute",
    "microsoft.containerinstance": "compute",
    "microsoft.operationalinsights": "analytics",
}


def _normalize_category(arm_type: str) -> str:
    """Best-effort ARM namespace -> normalized_resource_type. Anything
    not in the map falls back to \"other\" rather than guessing wrong --
    reviewable/extendable, not meant to be exhaustive."""
    ns = arm_type.split("/", 1)[0].lower()
    return _NAMESPACE_CATEGORY.get(ns, "other")


def _load_azure_namespace_map(cursor) -> dict:
    """namespace (lowercased) -> service key, from every azure row in
    metric_catalog -- both CURATED and DIRECTORY entries land there once
    scripts/seed_multicloud_metric_catalog.py has been run."""
    cursor.execute(
        "SELECT DISTINCT service, namespace FROM metric_catalog WHERE provider = \'azure\' "
        "AND namespace IS NOT NULL AND namespace != \'\'"
    )
    return {row[1].lower(): row[0] for row in cursor.fetchall() if row[0] and row[1]}


def _service_key_for(arm_type: str, kind, namespace_map: dict):
    """ARM type (+ `kind`) -> metric_catalog service key.

    Microsoft.Web/sites is ONE ARM type for both Web Apps and Function Apps; they differ only by `kind`
    ("functionapp", "functionapp,linux", ...). The catalogue registers Function Apps under the child namespace
    Microsoft.Web/sites/functions, which no real resource ever has as its type, so a plain namespace lookup filed
    every Function App as an App Service (a duplicate row next to the one _discover_function_apps writes, and the
    wrong metric set). Resolve it by kind, the same rule the per-type discovery functions use."""
    if arm_type == "microsoft.web/sites":
        if "functionapp" in str(kind or "").lower():
            return "function_app" if "function_app" in set(namespace_map.values()) else None
        return namespace_map.get(arm_type)
    return namespace_map.get(arm_type)


def _is_system_sql_database(service_key: str, name) -> bool:
    """The per-type SQL discovery skips the `master` system database; Resource Graph lists it, so skip it here too
    (it is not a billable database and has no DTU/CPU metrics worth alerting on)."""
    if service_key != "sql_database":
        return False
    return str(name or "").lower().rsplit("/", 1)[-1] == "master"


def detected_service_keys(counts: dict) -> set:
    """Service keys with at least one resource, from discover_account_resources()'s counts. The bookkeeping key
    `extended_via_resource_graph` is a TOTAL, not a service -- it used to leak into this set (and from there into
    enable_metrics_for_services) at onboarding."""
    return {k for k, v in (counts or {}).items() if v and k != "extended_via_resource_graph"}


def _scan_resource_graph(cred, sub_id, cursor):
    """
    Pure detection half of the Resource Graph sweep -- makes NO database
    writes. Shared by discover_extended_via_resource_graph (the real
    discovery cycle, which upserts these into `resources`) and
    detect_extended_service_keys (the onboarding wizard's Test Connection
    preview, which has no account_id yet to write against).

    Returns (matches, unrecognized): matches is a list of
    {"service_key", "id", "name", "tags", "location", "category"} dicts;
    unrecognized is the set of lowercased ARM types with no catalog entry.
    """
    namespace_map = _load_azure_namespace_map(cursor)
    if not namespace_map:
        logger.warning("Azure extended discovery: metric_catalog has no azure rows -- "
                        "run scripts/seed_multicloud_metric_catalog.py first. Skipping.")
        return [], set()

    client = ResourceGraphClient(cred)
    # `kind` is projected so a Function App (Microsoft.Web/sites with kind "functionapp...") is not filed as an
    # App Service -- see _service_key_for().
    query = "Resources | project id, type, name, tags, location, kind"

    matches = []
    unrecognized = set()
    skip_token = None
    while True:
        if skip_token is None:
            request = QueryRequest(query=query, subscriptions=[sub_id])
        else:
            request = QueryRequest(query=query, subscriptions=[sub_id],
                                    options=QueryRequestOptions(skip_token=skip_token))
        response = client.resources(request)
        rows = response.data or []

        for r in rows:
            arm_type = (r.get("type") or "").lower()
            service_key = _service_key_for(arm_type, r.get("kind"), namespace_map)
            if not service_key:
                unrecognized.add(arm_type)
                continue
            if _is_system_sql_database(service_key, r.get("name")):
                continue
            matches.append({
                "service_key": service_key, "id": r.get("id"),
                "name": r.get("name") or r.get("id"), "tags": r.get("tags") or {},
                "location": r.get("location"), "category": _normalize_category(arm_type),
            })

        skip_token = getattr(response, "skip_token", None)
        if not skip_token or not rows:
            break

    return matches, unrecognized


def discover_extended_via_resource_graph(cred, sub_id, account_id, cursor) -> dict:
    """
    One generic Azure Resource Graph query enumerates EVERY resource in
    the subscription, any type. Cross-referenced against every namespace
    already registered in metric_catalog (CURATED + DIRECTORY) -- any
    match gets a `resources` row via the same _upsert_resource used by
    every per-type discovery function above.

    Additive, not a replacement: the per-type functions above still run
    first and give richer per-type tag/name handling for the services
    worth that investment. Re-covering an already-curated resource here
    is a harmless no-op UPDATE (UNIQUE KEY on resource_id+resource_type).

    An ARM type with no metric_catalog entry is logged (capped,
    deduplicated) and left alone -- not silently made to look monitorable.

    Returns {"matched": int, "unrecognized_types": sorted list capped at 20}.
    """
    matches, unrecognized = _scan_resource_graph(cred, sub_id, cursor)

    for m in matches:
        _upsert_resource(
            cursor, account_id, m["service_key"], m["id"], m["name"],
            m["tags"], m["location"], m["category"],
        )

    if unrecognized:
        logger.info(
            f"Azure extended discovery: {len(unrecognized)} resource type(s) with no "
            f"metric_catalog entry (not monitorable until reviewed/added): "
            f"{sorted(unrecognized)[:20]}"
        )

    by_service = {}
    for m in matches:
        by_service[m["service_key"]] = by_service.get(m["service_key"], 0) + 1
    return {"matched": len(matches), "by_service": by_service,
            "unrecognized_types": sorted(unrecognized)[:20]}


def detect_extended_service_keys(cred, sub_id, cursor) -> set:
    """
    Read-only variant for the onboarding wizard's Test Connection preview,
    where no account_id exists yet to write resource rows against. Same
    detection as discover_extended_via_resource_graph, just the set of
    matched service keys -- nothing written to the database.
    """
    matches, _ = _scan_resource_graph(cred, sub_id, cursor)
    return {m["service_key"] for m in matches}
