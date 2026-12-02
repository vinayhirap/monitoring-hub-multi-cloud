#!/usr/bin/env python3
"""
Azure readiness check -- run on dev/prod (inside /opt/monitoring-hub/app) against a REAL, already-onboarded Azure
account. It is the live counterpart of the offline audit: it can only be answered by calling Azure.

    /opt/monitoring-hub/venv/bin/python3 scripts/azure_readiness_check.py [--account-id N]

For every curated service that has at least one discovered resource it asks Azure Monitor for that resource's metric
definitions and compares them with the catalogue: any catalogue metric Azure does not publish for that resource type
is listed as MISSING (a wrong name makes a whole batch query fail). It also checks the catalogue seed, the directory
service keys, regional metrics endpoints, stale rows, and Microsoft.Insights registration.
Exit code 0 = no FAIL lines, 1 = at least one FAIL. Read-only.
"""
import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from dotenv import load_dotenv  # noqa: E402
load_dotenv()

from app.db import get_connection  # noqa: E402
from app.credentials import load_credential  # noqa: E402
from app.providers.azure.metric_catalog_data import CURATED, DIRECTORY, directory_service_key  # noqa: E402

FAILS = 0


def ok(msg): print(f"  OK    {msg}")
def warn(msg): print(f"  WARN  {msg}")
def fail(msg):
    global FAILS
    FAILS += 1
    print(f"  FAIL  {msg}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--account-id", type=int, help="aws_accounts.id of the Azure account (default: every active one)")
    args = ap.parse_args()

    conn = get_connection(); cur = conn.cursor(dictionary=True)
    q = "SELECT * FROM aws_accounts WHERE provider = 'azure' AND status = 'active'"
    cur.execute(q + (" AND id = %s" if args.account_id else ""), (args.account_id,) if args.account_id else ())
    accounts = cur.fetchall()
    try:
        return _run(cur, accounts, args)
    finally:
        cur.close(); conn.close()


def _catalog_diff(cur):
    """Rows in metric_catalog (provider='azure') that the current code catalogue does not define, and vice versa.
    A stale default row is enabled at onboarding and asks Azure Monitor for a metric that no longer exists."""
    cur.execute("SELECT service, namespace, metric_name, category, is_default FROM metric_catalog WHERE provider='azure'")
    db = cur.fetchall()
    want_curated = {(svc, m[0]) for svc, v in CURATED.items() for m in v[3]}
    want_dir = {(directory_service_key(ns), ns) for _n, ns in DIRECTORY}
    curated_ns = {v[1] for v in CURATED.values()}
    want_dir = {(k, ns) for k, ns in want_dir if ns not in curated_ns}
    have_curated = {(r["service"], r["metric_name"]) for r in db if r["category"] in ("core", "extended")}
    have_dir = {(r["service"], r["namespace"]) for r in db if r["category"] == "directory" and not r["metric_name"]}
    extra_dir_metric_rows = [r for r in db if r["category"] == "directory" and r["metric_name"]]
    return (sorted(have_curated - want_curated), sorted(want_curated - have_curated),
            sorted(have_dir - want_dir), sorted(want_dir - have_dir), extra_dir_metric_rows)


def _run(cur, accounts, args):
    print("[0] Catalogue vs code (stale / missing rows)")
    stale_c, missing_c, stale_d, missing_d, dir_metric_rows = _catalog_diff(cur)
    (ok if not stale_c else fail)(f"stale curated rows in DB (not in code): {stale_c or 'none'}")
    (ok if not missing_c else fail)(f"curated rows missing from DB: {missing_c or 'none'}")
    (ok if not stale_d else warn)(f"stale directory rows in DB: {stale_d or 'none'}")
    (ok if not missing_d else fail)(f"directory rows missing from DB: {missing_d or 'none'}")
    if dir_metric_rows:
        ok(f"{len(dir_metric_rows)} directory metric rows fetched on demand by users (expected, not an error)")
    if not accounts:
        print("\nNo active Azure account yet: catalogue checks only. Onboard the account, then re-run for the live checks.")
        print(f"\n{'CATALOGUE OK' if not FAILS else 'NOT READY'}: {FAILS} failure(s)")
        return 1 if FAILS else 0

    print("\n[1] Metric catalogue")
    cur.execute("SELECT COUNT(*) n FROM metric_catalog WHERE provider='azure' AND category IN ('core','extended')")
    have = cur.fetchone()["n"]
    want = sum(len(v[3]) for v in CURATED.values())
    (ok if have >= want else fail)(f"{have} curated Azure catalogue rows in DB, {want} expected"
                                   + ("" if have >= want else " -> run scripts/seed_multicloud_metric_catalog.py"))
    cur.execute("SELECT COUNT(*) n FROM metric_catalog WHERE provider='azure' AND service='microsoft'")
    n = cur.fetchone()["n"]
    (ok if not n else fail)(f"{n} legacy service='microsoft' directory rows" + ("" if not n else " -> re-run the seed script"))
    cur.execute("SELECT service FROM metric_catalog WHERE provider='azure' AND category='directory'")
    got = {r["service"] for r in cur.fetchall()}
    missing = {directory_service_key(ns) for _, ns in DIRECTORY} - got
    (ok if not missing else fail)(f"directory services seeded ({len(got)}); missing: {sorted(missing) or 'none'}")

    from azure.identity import ClientSecretCredential
    from azure.mgmt.monitor import MonitorManagementClient
    from azure.mgmt.resource.resources import ResourceManagementClient
    from azure.monitor.query import MetricsClient

    for acc in accounts:
        print(f"\n=== {acc['account_name']} (id {acc['id']}, subscription {acc['subscription_id']}) ===")
        secret = load_credential(acc["id"])
        if not secret:
            fail("no stored credential"); continue
        cred = ClientSecretCredential(tenant_id=acc["tenant_id"], client_id=acc["client_id"], client_secret=secret)
        sub = acc["subscription_id"]

        print("[2] Provider registration")
        try:
            st = ResourceManagementClient(cred, sub).providers.get("Microsoft.Insights").registration_state
            (ok if (st or "").lower() == "registered" else fail)(f"Microsoft.Insights = {st}")
        except Exception as e:
            fail(f"cannot read provider registration: {e}")

        print("[3] Discovered resources / staleness")
        cur.execute("SELECT resource_type, COUNT(*) n, SUM(last_seen_at IS NULL OR last_seen_at < DATE_SUB(NOW(), INTERVAL 48 HOUR)) stale "
                    "FROM resources WHERE aws_account_id=%s GROUP BY resource_type", (acc["id"],))
        rows = cur.fetchall()
        for r in rows:
            (warn if r["stale"] else ok)(f"{r['resource_type']}: {r['n']} resource(s), {int(r['stale'] or 0)} stale")
        if not rows:
            warn("no resources discovered (empty subscription, or discovery has not run)")

        print("[4] Metric names vs Azure Monitor metric definitions")
        monitor = MonitorManagementClient(cred, sub)
        for svc, (disp, ns, cat, metrics) in CURATED.items():
            cur.execute("SELECT resource_id, region FROM resources WHERE aws_account_id=%s AND resource_type=%s LIMIT 1",
                        (acc["id"], svc))
            res = cur.fetchone()
            if not res:
                print(f"  --    {svc}: no resource, not checked"); continue
            query_ns = "Microsoft.Web/sites" if svc == "function_app" else ns
            try:
                defs = {d.name.value.lower() for d in monitor.metric_definitions.list(res["resource_id"], metricnamespace=query_ns)}
            except Exception as e:
                fail(f"{svc}: metric definitions call failed: {e}"); continue
            absent = [m[0] for m in metrics if m[0].lower() not in defs]
            if absent:
                (fail if any(m[3] for m in metrics if m[0] in absent) else warn)(
                    f"{svc}: not published by Azure for this resource: {absent}")
            else:
                ok(f"{svc}: all {len(metrics)} catalogue metrics exist")

        print("[5] Regional metrics endpoints")
        regions = {(r["region"] or acc["default_region"] or "").lower().replace(" ", "")
                   for svc in CURATED for r in _rows(cur, acc["id"], svc)}
        for region in sorted(x for x in regions if x and x not in ("global", "world", "worldwide")):
            try:
                MetricsClient(f"https://{region}.metrics.monitor.azure.com", cred)
                import socket
                socket.gethostbyname(f"{region}.metrics.monitor.azure.com")
                ok(f"{region}.metrics.monitor.azure.com resolves")
            except Exception as e:
                fail(f"{region}: endpoint unusable: {e}")

    print(f"\n{'READY' if not FAILS else 'NOT READY'}: {FAILS} failure(s)")
    return 1 if FAILS else 0


def _rows(cur, account_id, svc):
    cur.execute("SELECT DISTINCT region FROM resources WHERE aws_account_id=%s AND resource_type=%s", (account_id, svc))
    return cur.fetchall()


if __name__ == "__main__":
    sys.exit(main())
