#!/usr/bin/env python3
"""
GCP readiness check -- run on dev/prod (inside /opt/monitoring-hub/app).

    /opt/monitoring-hub/venv/bin/python3 scripts/gcp_readiness_check.py [--account-id N]

With NO GCP account onboarded it runs the catalogue-vs-code checks only (that is all dev can do) and says so.
With an onboarded account it also calls Google, read-only:

  * required APIs enabled (Service Usage)
  * Monitoring Viewer / Cloud Asset Viewer actually work
  * EVERY curated metric type exists in Cloud Monitoring (metricDescriptors.get) and its unit is what the collector
    assumes (fraction -> x100, ns -> ms, CPU-seconds -> rate); a metric Google does not publish is a FAIL for default
    metrics, a WARN otherwise
  * the monitored-resource labels the resolvers match on exist (cloudsql_database.database_id, cloud_run_revision
    .service_name, firestore database_id ...)
  * stale rows, duplicate Asset-Inventory rows, and that recurring discovery is actually refreshing last_seen_at
  * the number of time series the enabled metrics return (ListTimeSeries is billed per series returned)

Exit code 0 = no FAIL lines, 1 = at least one FAIL. Never writes to the database or to Google. The DB connection is
always closed.
"""
import argparse
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from dotenv import load_dotenv  # noqa: E402
load_dotenv()

from app.db import get_connection  # noqa: E402
from app.credentials import load_credential  # noqa: E402
from app.providers.gcp.metric_catalog_data import CURATED, DIRECTORY, directory_service_key  # noqa: E402
from app.providers.gcp.metrics_collector import (  # noqa: E402
    metric_type_for, _VALUE_SCALE, _RATE_METRIC_TYPES, STALE_RESOURCE_HOURS,
)

FAILS = 0

# descriptor unit strings Cloud Monitoring uses for a 0-1 fraction; the collector multiplies "Percent" metrics by 100
FRACTION_UNITS = {"1", "10^2.%"}

# resource label each resolver / group-by matches on: monitored-resource type -> labels that must exist
EXPECTED_RESOURCE_LABELS = {
    "cloudsql_database": {"database_id"},
    "cloud_run_revision": {"service_name", "location"},
    "gcs_bucket": {"bucket_name"},
    "gce_instance": {"instance_id"},
    "firestore_instance": {"database_id"},
    "firestore.googleapis.com/Database": {"database_id"},
    "pubsub_topic": {"topic_id"},
    "pubsub_subscription": {"subscription_id"},
    "redis_instance": {"region", "instance_id"},
    "spanner_instance": {"instance_id"},
    "cloud_function": {"function_name", "region"},
    "k8s_container": {"cluster_name", "location"},
    "nat_gateway": {"region", "router_id", "gateway_name"},
}

REQUIRED_APIS = ("monitoring.googleapis.com", "cloudresourcemanager.googleapis.com",
                 "compute.googleapis.com", "cloudasset.googleapis.com")


def ok(msg): print(f"  OK    {msg}")
def warn(msg): print(f"  WARN  {msg}")
def fail(msg):
    global FAILS
    FAILS += 1
    print(f"  FAIL  {msg}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--account-id", type=int, help="aws_accounts.id of the GCP account (default: every active one)")
    args = ap.parse_args()

    conn = get_connection()
    try:
        cur = conn.cursor(dictionary=True)
        try:
            q = "SELECT * FROM aws_accounts WHERE provider = 'gcp' AND status = 'active'"
            cur.execute(q + (" AND id = %s" if args.account_id else ""), (args.account_id,) if args.account_id else ())
            accounts = cur.fetchall()
            return _run(cur, accounts)
        finally:
            cur.close()
    finally:
        conn.close()


def catalog_diff(db_rows):
    """(stale, missing) curated rows as (service, namespace, metric_name), plus (stale, missing) directory
    (service, namespace). `db_rows` = metric_catalog rows for provider 'gcp'. Keyed on the table's real unique key
    (namespace included) so a metric moved to another namespace shows up as stale + missing."""
    want_c = {(svc, v[1], m[0]) for svc, v in CURATED.items() for m in v[3]}
    curated_ns = {v[1] for v in CURATED.values()}
    want_d = {(directory_service_key(ns), ns) for _n, ns in DIRECTORY if ns not in curated_ns}
    have_c = {(r["service"], r["namespace"], r["metric_name"]) for r in db_rows if r["category"] in ("core", "extended")}
    have_d = {(r["service"], r["namespace"]) for r in db_rows if r["category"] == "directory" and not r["metric_name"]}
    return sorted(have_c - want_c), sorted(want_c - have_c), sorted(have_d - want_d), sorted(want_d - have_d)


def expected_descriptor_unit_ok(service, metric_name, catalogue_unit, descriptor_unit, namespace=None):
    """(ok, note). Does the unit Google reports match what the collector converts from?"""
    mtype_scale = _VALUE_SCALE.get((service, metric_name))
    if mtype_scale == 1e-6:
        return descriptor_unit == "ns", "expected ns (collector converts to ms)"
    if catalogue_unit == "Percent":
        t = metric_type_for(service, namespace if namespace is not None else CURATED[service][1], metric_name)
        if t in _RATE_METRIC_TYPES:
            return descriptor_unit in ("s{CPU}", "s"), "expected s{CPU} (collector takes the rate, x100)"
        return descriptor_unit in FRACTION_UNITS, "expected a 0-1 fraction ('1' or '10^2.%'); the collector multiplies by 100"
    return True, ""


def _run(cur, accounts):
    print("[0] Catalogue vs code (stale / missing rows)")
    cur.execute("SELECT service, namespace, metric_name, category FROM metric_catalog WHERE provider='gcp'")
    db = cur.fetchall()
    stale_c, missing_c, stale_d, missing_d = catalog_diff(db)
    (ok if not stale_c else fail)(f"stale curated rows in DB (not in code): {stale_c or 'none'}"
                                  + ("" if not stale_c else " -> re-run scripts/seed_multicloud_metric_catalog.py"))
    (ok if not missing_c else fail)(f"curated rows missing from DB: {missing_c or 'none'}"
                                    + ("" if not missing_c else " -> run scripts/seed_multicloud_metric_catalog.py"))
    (ok if not stale_d else warn)(f"stale directory rows in DB: {stale_d or 'none'}")
    (ok if not missing_d else fail)(f"directory rows missing from DB: {missing_d or 'none'}")

    keys = [directory_service_key(ns) for _n, ns in DIRECTORY]
    dupes = sorted({k for k in keys if keys.count(k) > 1})
    (ok if not dupes else fail)(f"directory service keys unique: {dupes or 'yes'}")
    clash = sorted(set(keys) & set(CURATED))
    (ok if not clash else fail)(f"directory keys that collide with a curated service key: {clash or 'none'}")

    types = {}
    for svc, (_d, ns, _c, ms) in CURATED.items():
        for m in ms:
            types.setdefault(metric_type_for(svc, ns, m[0]), []).append(svc)
    shared = {t: v for t, v in types.items() if len(v) > 1}
    allowed_shared = {("compute_instance", "gce_persistent_disk")}
    (ok if not shared or {tuple(v) for v in shared.values()} <= allowed_shared else fail)(
        f"metric types shared by two services: {sorted(shared) or 'none'}"
        + (" (gce_persistent_disk is unresolved and never queried)" if shared else ""))

    if not accounts:
        print("\nNo active GCP account yet: catalogue checks only. Onboard the account on this server, then re-run "
              "for the live checks (API enablement, permissions, metric names, units, staleness).")
        print(f"\n{'CATALOGUE OK' if not FAILS else 'NOT READY'}: {FAILS} failure(s)")
        return 1 if FAILS else 0

    from google.oauth2 import service_account as gcp_service_account
    from google.cloud import monitoring_v3
    from google.cloud import asset_v1
    from googleapiclient.discovery import build as gapi_build
    from google.api_core import exceptions as gexc

    for acc in accounts:
        project = acc["project_id"]
        print(f"\n=== {acc['account_name']} (id {acc['id']}, project {project}) ===")
        secret = load_credential(acc["id"])
        if not secret:
            fail("no stored credential"); continue
        try:
            creds = gcp_service_account.Credentials.from_service_account_info(
                json.loads(secret), scopes=["https://www.googleapis.com/auth/cloud-platform.read-only"])
        except Exception as e:
            fail(f"stored credential unusable: {e}"); continue

        print("[1] Required APIs")
        try:
            su = gapi_build("serviceusage", "v1", credentials=creds, cache_discovery=False)
            resp = su.services().batchGet(parent=f"projects/{project}",
                                          names=[f"projects/{project}/services/{a}" for a in REQUIRED_APIS]).execute()
            state = {s["config"]["name"]: s.get("state") for s in resp.get("services", [])}
            for api in REQUIRED_APIS:
                (ok if state.get(api) == "ENABLED" else fail)(f"{api}: {state.get(api, 'unknown')}"
                                                              + ("" if state.get(api) == "ENABLED"
                                                                 else f" -> gcloud services enable {api} --project {project}"))
        except Exception as e:
            fail(f"cannot read API enablement (needs Viewer / Service Usage Viewer): {e}")

        print("[2] Permissions")
        mclient = monitoring_v3.MetricServiceClient(credentials=creds)
        try:
            next(iter(mclient.list_metric_descriptors(request={"name": f"projects/{project}", "page_size": 1})), None)
            ok("Monitoring Viewer: metric descriptors readable")
        except Exception as e:
            fail(f"cannot list metric descriptors -> grant roles/monitoring.viewer: {e}")
        try:
            aclient = asset_v1.AssetServiceClient(credentials=creds)
            next(iter(aclient.list_assets(request=asset_v1.ListAssetsRequest(
                parent=f"projects/{project}", content_type=asset_v1.ContentType.RESOURCE, page_size=1))), None)
            ok("Cloud Asset Viewer: assets readable")
        except Exception as e:
            warn(f"cannot list assets (only extra-service detection is lost) -> grant roles/cloudasset.viewer: {e}")

        print("[3] Discovered resources / staleness / duplicates")
        cur.execute("SELECT resource_type, COUNT(*) n, "
                    "SUM(last_seen_at IS NULL OR last_seen_at < DATE_SUB(NOW(), INTERVAL %s HOUR)) stale, "
                    "SUM(resource_id LIKE '//%%') dup, MAX(last_seen_at) newest "
                    "FROM resources WHERE aws_account_id=%s GROUP BY resource_type", (STALE_RESOURCE_HOURS, acc["id"]))
        rows = cur.fetchall()
        if not rows:
            warn("no resources discovered (empty project, or discovery has not run)")
        for r in rows:
            (warn if r["stale"] else ok)(f"{r['resource_type']}: {r['n']} resource(s), {int(r['stale'] or 0)} stale "
                                         f"(> {STALE_RESOURCE_HOURS} h, no longer collected)")
            if r["dup"] and r["resource_type"] in CURATED:
                fail(f"{r['resource_type']}: {int(r['dup'])} duplicate Asset-Inventory row(s) (resource_id starts with //) "
                     "from before the dedupe fix; delete them (they never receive metrics) or re-onboard")
        cur.execute("SELECT MAX(last_seen_at) newest, TIMESTAMPDIFF(MINUTE, MAX(last_seen_at), NOW()) age "
                    "FROM resources WHERE aws_account_id=%s", (acc["id"],))
        nw = cur.fetchone()
        if nw and nw["newest"] is not None:
            (ok if nw["age"] <= 120 else warn)(f"newest last_seen_at is {nw['age']} min old"
                                               + ("" if nw["age"] <= 120 else
                                                  " -> recurring GCP discovery is not running (check the scheduler: "
                                                  "journalctl -u monitoring-hub | grep multicloud:gcp:discovery)"))

        print("[4] Metric types and units vs Cloud Monitoring metricDescriptors")
        seen_resource_types = set()
        for svc, (_d, ns, _c, metrics) in CURATED.items():
            absent, unit_bad = [], []
            for m in metrics:
                mtype = metric_type_for(svc, ns, m[0])
                try:
                    d = mclient.get_metric_descriptor(request={"name": f"projects/{project}/metricDescriptors/{mtype}"})
                except gexc.NotFound:
                    absent.append((m[0], bool(m[3]))); continue
                except Exception as e:
                    fail(f"{svc}: descriptor call failed for {mtype}: {e}"); continue
                seen_resource_types.update(d.monitored_resource_types)
                good, note = expected_descriptor_unit_ok(svc, m[0], m[1], d.unit, ns)
                if not good:
                    unit_bad.append(f"{m[0]} (unit {d.unit!r}, {note})")
            if absent:
                (fail if any(default for _n, default in absent) else warn)(
                    f"{svc}: Google does not publish {[n for n, _ in absent]} (default metrics make this a FAIL)")
            if unit_bad:
                fail(f"{svc}: unit mismatch -> {unit_bad}")
            if not absent and not unit_bad:
                ok(f"{svc}: all {len(metrics)} metric types exist with the expected units")

        print("[5] Monitored-resource labels the resolvers match on")
        for rtype, labels in EXPECTED_RESOURCE_LABELS.items():
            try:
                d = mclient.get_monitored_resource_descriptor(
                    request={"name": f"projects/{project}/monitoredResourceDescriptors/{rtype}"})
            except gexc.NotFound:
                (warn if rtype not in seen_resource_types else fail)(f"{rtype}: monitored resource type not found")
                continue
            except Exception as e:
                fail(f"{rtype}: {e}"); continue
            have = {lab.key for lab in d.labels}
            (ok if labels <= have else fail)(f"{rtype}: labels {sorted(labels)} {'present' if labels <= have else 'MISSING ' + str(sorted(labels - have))}")

        print("[6] Time-series volume (ListTimeSeries is billed per series returned)")
        cur.execute("SELECT COUNT(*) n FROM account_metric_selections ams JOIN metric_catalog mc ON mc.id = ams.metric_id "
                    "WHERE ams.aws_account_id=%s AND mc.provider='gcp' AND ams.enabled=1", (acc["id"],))
        n_sel = cur.fetchone()["n"]
        ok(f"{n_sel} metric(s) enabled for this account. Free tier: 1,000,000 series returned per billing account "
           "per month; see docs/GCP_ONBOARDING_READINESS.md for the estimate")

    print(f"\n{'READY' if not FAILS else 'NOT READY'}: {FAILS} failure(s)")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
