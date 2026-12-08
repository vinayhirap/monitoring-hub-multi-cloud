#!/usr/bin/env python3
"""
Azure + GCP stack readiness check (SDKs, credential encryption, DB schema, migrations, account wiring, frontend
build). Run on dev or prod from /opt/monitoring-hub/app, BEFORE onboarding:

    /opt/monitoring-hub/venv/bin/python3 scripts/cloud_stack_check.py

It makes NO call to Azure or Google. Read-only: it never writes to the database (the credential round-trip is done in
memory with a throw-away string). Per-provider API/permission/metric checks stay in scripts/azure_readiness_check.py
and scripts/gcp_readiness_check.py. Exit code 0 = no FAIL lines, 1 = at least one FAIL.
"""
import importlib
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

FAILS = 0

# every SDK module the Azure / GCP code imports at run time
SDK_MODULES = {
    "azure": [
        "azure.identity", "azure.mgmt.resource.resources", "azure.mgmt.compute", "azure.mgmt.storage", "azure.mgmt.sql",
        "azure.mgmt.web", "azure.mgmt.monitor", "azure.monitor.query", "azure.mgmt.containerservice",
        "azure.mgmt.cosmosdb", "azure.mgmt.redis", "azure.mgmt.servicebus", "azure.mgmt.eventhub",
        "azure.mgmt.network", "azure.mgmt.keyvault", "azure.mgmt.containerinstance", "azure.mgmt.cdn",
        "azure.mgmt.datafactory", "azure.mgmt.resourcegraph",
    ],
    "gcp": [
        "google.oauth2.service_account", "google.cloud.compute_v1", "google.cloud.storage",
        "google.cloud.resourcemanager_v3", "google.cloud.run_v2", "google.cloud.monitoring_v3",
        "googleapiclient.discovery", "google.cloud.container_v1", "google.cloud.functions_v2",
        "google.cloud.pubsub_v1", "google.cloud.redis_v1", "google.cloud.bigquery", "google.cloud.spanner_admin_instance_v1",
        "google.cloud.firestore_admin_v1", "google.cloud.asset_v1",
    ],
}

# table -> columns the Azure/GCP code reads or writes
REQUIRED_COLUMNS = {
    "aws_accounts": ["id", "account_name", "account_id", "provider", "tenant_id", "subscription_id", "client_id",
                     "project_id", "service_account_email", "credential_ref", "default_region", "status",
                     "owner_team", "environment"],
    "provider_credentials": ["aws_account_id", "provider", "credential_ref", "secret_encrypted"],
    "resources": ["aws_account_id", "resource_type", "resource_id", "name", "tags", "region",
                  "normalized_resource_type", "last_seen_at"],
    "metric_catalog": ["id", "provider", "service", "namespace", "metric_name", "unit", "statistic"],
    "account_metric_selections": ["aws_account_id", "metric_id", "enabled", "source"],
    "thresholds": ["aws_account_id", "resource_type", "metric_id", "warning_value", "critical_value",
                   "comparison", "enabled"],
}
# ENUM columns that must accept the new providers
PROVIDER_ENUMS = [("aws_accounts", "provider"), ("metric_catalog", "provider"), ("provider_credentials", "provider")]


def ok(msg): print(f"  OK    {msg}")
def warn(msg): print(f"  WARN  {msg}")


def fail(msg):
    global FAILS
    FAILS += 1
    print(f"  FAIL  {msg}")


def check_sdks():
    print("[1] Python SDKs installed in this venv")
    for prov, mods in SDK_MODULES.items():
        missing = []
        for m in mods:
            try:
                importlib.import_module(m)
            except Exception as e:  # ImportError or a broken install
                missing.append(f"{m} ({type(e).__name__})")
        (ok if not missing else fail)(f"{prov}: " + ("all {} modules import".format(len(mods)) if not missing
                                                    else "cannot import " + ", ".join(missing)
                                                    + "  -> pip install -r requirements.txt"))


def check_credential_encryption():
    print("[2] Credential encryption (Azure client secret / GCP key JSON)")
    from app import credentials as c
    env_key = bool(os.getenv("CREDENTIAL_ENCRYPTION_KEY"))
    key_file = c._KEY_FILE
    if env_key:
        ok("key comes from CREDENTIAL_ENCRYPTION_KEY")
    elif key_file.exists():
        mode = key_file.stat().st_mode & 0o777
        warn(f"key comes from {key_file} (not the env var). Back it up: losing it makes every stored Azure/GCP "
             f"secret unreadable")
        (ok if mode & 0o077 == 0 else fail)(f"key file permissions are {oct(mode)}"
                                            + ("" if mode & 0o077 == 0 else " (must not be group/world readable: chmod 600)"))
    else:
        warn(f"no key yet ({key_file} would be auto-created at the first onboarding). Create and back it up first, "
             f"or set CREDENTIAL_ENCRYPTION_KEY")
        return
    try:
        f = c._fernet()
        ok("round trip encrypt/decrypt works") if f.decrypt(f.encrypt(b"probe")) == b"probe" else fail("round trip mismatch")
    except Exception as e:
        fail(f"key is not a valid Fernet key: {e}")


def _columns(cur):
    # MySQL 8 returns information_schema column names in UPPER case, so alias them and lower-case the keys anyway
    cur.execute("SELECT table_name AS table_name, column_name AS column_name, column_type AS column_type "
                "FROM information_schema.columns WHERE table_schema = DATABASE()")
    out = {}
    for r in cur.fetchall():
        if isinstance(r, dict):
            r = {str(k).lower(): v for k, v in r.items()}
            t, c, ty = r["table_name"], r["column_name"], r["column_type"]
        else:
            t, c, ty = r
        out.setdefault(str(t).lower(), {})[str(c).lower()] = str(ty).lower()
    return out


def check_schema(cur):
    print("[3] Database schema")
    cols = _columns(cur)
    for table, needed in REQUIRED_COLUMNS.items():
        have = cols.get(table)
        if have is None:
            fail(f"table {table} is missing"); continue
        miss = [c for c in needed if c not in have]
        (ok if not miss else fail)(f"{table}: " + ("all columns present" if not miss else f"missing {miss}"))
    for table, col in PROVIDER_ENUMS:
        ty = cols.get(table, {}).get(col, "")
        bad = [p for p in ("azure", "gcp") if f"'{p}'" not in ty]
        (ok if not bad else fail)(f"{table}.{col} accepts azure and gcp" if not bad else f"{table}.{col} is {ty or '?'}: no {bad}")


def check_migrations(cur):
    print("[4] Migrations")
    files = sorted(p.name for p in (ROOT / "db" / "migrations").glob("*.sql") if not p.name.endswith("_rollback.sql"))
    try:
        cur.execute("SELECT filename FROM schema_migrations")
        applied = {(r["filename"] if isinstance(r, dict) else r[0]) for r in cur.fetchall()}
    except Exception as e:
        warn(f"schema_migrations not readable ({e}); run: python3 migrate.py status"); return
    pending = [f for f in files if f not in applied]
    (ok if not pending else fail)("all {} migration files applied".format(len(files)) if not pending
                                  else f"{len(pending)} not applied: {pending[:6]}  -> python3 migrate.py apply --all-pending")


def _catalogue_counts():
    from app.providers.gcp.metric_catalog_data import CURATED as GC, DIRECTORY as GD
    from app.providers.azure.metric_catalog_data import CURATED as AC, DIRECTORY as AD
    return {"gcp": sum(len(v[3]) for v in GC.values()), "azure": sum(len(v[3]) for v in AC.values())}, \
           {"gcp": len(GD), "azure": len(AD)}


def check_catalogue(cur):
    print("[5] Metric catalogue seeded")
    want, _ = _catalogue_counts()
    cur.execute("SELECT provider, COUNT(*) AS n FROM metric_catalog GROUP BY provider")
    have = {}
    for r in cur.fetchall():
        p, n = (r["provider"], r["n"]) if isinstance(r, dict) else r
        have[p] = int(n)
    for p, n in want.items():
        got = have.get(p, 0)
        (ok if got >= n else fail)(f"{p}: {got} rows in metric_catalog (curated metrics in code: {n})"
                                   + ("" if got >= n else "  -> python3 scripts/seed_multicloud_metric_catalog.py"))


def _one(cur, sql, params=()):
    cur.execute(sql, params)
    r = cur.fetchone()
    return (list(r.values())[0] if isinstance(r, dict) else r[0]) if r else 0


def check_accounts(cur):
    print("[6] Onboarded accounts (per account wiring)")
    cur.execute("SELECT id, account_name, account_id, provider, tenant_id, subscription_id, client_id, project_id, "
                "service_account_email, credential_ref, default_region, status FROM aws_accounts "
                "WHERE provider IN ('azure','gcp')")
    rows = cur.fetchall()
    if not rows:
        print("  --    no Azure/GCP account onboarded yet (nothing to check here)"); return
    from app import credentials as c
    for r in rows:
        a = r if isinstance(r, dict) else dict(zip(
            ["id", "account_name", "account_id", "provider", "tenant_id", "subscription_id", "client_id", "project_id",
             "service_account_email", "credential_ref", "default_region", "status"], r))
        print(f"  -- {a['provider']} {a['account_name']} (id {a['id']}, status {a['status']})")
        need = ["tenant_id", "subscription_id", "client_id"] if a["provider"] == "azure" else ["project_id", "service_account_email"]
        miss = [k for k in need + ["credential_ref", "default_region"] if not a.get(k)]
        (ok if not miss else fail)("identity fields set" if not miss else f"empty fields: {miss}")
        try:
            secret = c.load_credential(a["id"])
            (ok if secret else fail)("stored credential decrypts" if secret else "no stored credential (provider_credentials)")
        except Exception as e:
            fail(f"stored credential does not decrypt: {type(e).__name__} (encryption key changed or lost?)")
        n_res = _one(cur, "SELECT COUNT(*) FROM resources WHERE aws_account_id=%s", (a["id"],))
        n_sel = _one(cur, "SELECT COUNT(*) FROM account_metric_selections WHERE aws_account_id=%s AND enabled=1", (a["id"],))
        n_nothr = _one(cur, "SELECT COUNT(*) FROM account_metric_selections s WHERE s.aws_account_id=%s AND s.enabled=1 "
                            "AND NOT EXISTS (SELECT 1 FROM thresholds t WHERE t.aws_account_id=s.aws_account_id "
                            "AND t.metric_id=s.metric_id)", (a["id"],))
        n_orph = _one(cur, "SELECT COUNT(*) FROM thresholds t WHERE t.aws_account_id=%s AND t.enabled=1 AND NOT EXISTS "
                           "(SELECT 1 FROM resources r WHERE r.aws_account_id=t.aws_account_id AND r.resource_type=t.resource_type)",
                      (a["id"],))
        (ok if n_res else warn)(f"{n_res} resources discovered")
        (ok if n_sel else warn)(f"{n_sel} metrics enabled")
        (ok if not n_nothr else fail)(f"every enabled metric has a threshold row" if not n_nothr
                                      else f"{n_nothr} enabled metrics have NO threshold row (they will never alert)")
        if n_orph:
            warn(f"{n_orph} enabled thresholds match no discovered resource type (normal for services you do not run)")


def check_frontend():
    print("[7] Frontend build and API routes")
    dist = ROOT / "frontend" / "dist"
    if not dist.is_dir():
        fail(f"{dist} not built"); return
    blob = "".join(p.read_text(errors="ignore") for p in (dist / "assets").glob("*.js")) if (dist / "assets").is_dir() else ""
    for needle, what in (("test-azure-credentials", "Azure onboarding call"), ("test-gcp-credentials", "GCP onboarding call"),
                         ("project_id", "GCP form field"), ("subscription_id", "Azure form field")):
        (ok if needle in blob else fail)(f"built JS contains the {what}" if needle in blob
                                         else f"built JS lacks the {what}: rebuild (npm run build)")
    try:
        from app.api.admin import accounts
        paths = {getattr(r, "path", "") for r in accounts.router.routes}
        for p in ("/api/admin/accounts/test-azure-credentials", "/api/admin/accounts/test-gcp-credentials"):
            (ok if p in paths else fail)(f"backend route {p}")
    except Exception as e:
        fail(f"cannot import accounts router: {type(e).__name__}: {e}")


def check_cost(cur):
    print("[8] Cost readers (Cloud Cost page; optional, see docs/CLOUD_COST_AZURE_GCP.md)")
    from app import cloud_cost as cc
    cols = _columns(cur)
    miss = [t for t in ("cloud_cost_actuals", "cloud_cost_fetch_log") if t not in cols]
    (ok if not miss else fail)("cost tables exist (migration 126)" if not miss else f"missing tables {miss}: python3 migrate.py apply --all-pending")
    if not cc.enabled():
        print("  --    ACTUAL_COST_ENABLED is off: Azure/GCP billed cost is not collected (set it to 1 to turn it on)")
        return
    ok("ACTUAL_COST_ENABLED is on")
    raw = os.getenv("GCP_BILLING_EXPORT_TABLE", "").strip()
    if not raw:
        warn("GCP_BILLING_EXPORT_TABLE is unset: the GCP cost panel will say 'not configured' (Azure is unaffected)")
    elif not cc.gcp_export_table():
        fail(f"GCP_BILLING_EXPORT_TABLE={raw!r} is not project.dataset.table")
    else:
        ok(f"GCP_BILLING_EXPORT_TABLE={cc.gcp_export_table()}")
    import re
    for name in ("AZURE_CLOUDOPS_METER_REGEX", "GCP_CLOUDOPS_SKU_REGEX"):
        v = os.getenv(name, "").strip()
        try:
            re.compile(v)
            ok(f"{name} " + ("is a valid pattern" if v else "unset (built-in default)"))
        except re.error as e:
            fail(f"{name} is not a valid regular expression: {e}")
    try:
        float(os.getenv("BQ_PRICE_PER_TIB", "6.25"))
    except ValueError:
        fail("BQ_PRICE_PER_TIB is not a number")
    cur.execute("SELECT provider, account_name, status, rows_written, error, fetched_at FROM cloud_cost_fetch_log f "
                "WHERE f.id = (SELECT MAX(id) FROM cloud_cost_fetch_log g WHERE g.provider = f.provider "
                "AND g.aws_account_id = f.aws_account_id) ORDER BY provider, account_name")
    rows = cur.fetchall()
    if not rows:
        print("  --    no cost refresh has run yet (the first one runs after an Azure/GCP account is onboarded)")
    for r in rows:
        r = {str(k).lower(): v for k, v in r.items()} if isinstance(r, dict) else dict(zip(
            ["provider", "account_name", "status", "rows_written", "error", "fetched_at"], r))
        tag = f"{r['provider']} {r['account_name']}: last refresh {r['status']} at {r['fetched_at']}"
        if r["status"] == "ok":
            (ok if r["rows_written"] else warn)(tag + f", {r['rows_written']} rows"
                                                + ("" if r["rows_written"] else " (none: no CloudOps metric-call spend yet, or the meter/SKU regex does not match)"))
        else:
            warn(tag + f" -- {r['error'] or ''}")


def check_env():
    print("[9] Discovery intervals (information only)")
    print(f"  --    GCP_DISCOVERY_INTERVAL_SECONDS={os.getenv('GCP_DISCOVERY_INTERVAL_SECONDS', 'default 900')}; "
          f"AZURE_DISCOVERY_INTERVAL_SECONDS={os.getenv('AZURE_DISCOVERY_INTERVAL_SECONDS', 'default 900')}")


def main():
    from dotenv import load_dotenv
    load_dotenv()
    check_sdks()
    check_credential_encryption()
    from app.db import get_connection
    conn = get_connection()
    try:
        cur = conn.cursor(dictionary=True)
        try:
            check_schema(cur)
            check_migrations(cur)
            check_catalogue(cur)
            check_accounts(cur)
            check_cost(cur)
        finally:
            cur.close()
    finally:
        conn.close()
    check_frontend()
    check_env()
    print(f"\n{'STACK READY' if not FAILS else 'NOT READY'}: {FAILS} failure(s)")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
