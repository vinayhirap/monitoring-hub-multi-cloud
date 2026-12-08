# scripts/seed_multicloud_metric_catalog.py
"""
Seeds the metric_catalog table for Azure and GCP, same idempotent
ON DUPLICATE KEY pattern as scripts/seed_metric_catalog.py (AWS), but
explicitly tagging every row with its `provider` so it never collides
with or overwrites AWS's rows.

Usage:
    python scripts/seed_multicloud_metric_catalog.py
"""
import os
from dotenv import load_dotenv
load_dotenv()
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.db import get_connection
from app.providers.azure.metric_catalog_data import (
    CURATED as AZURE_CURATED, DIRECTORY as AZURE_DIRECTORY, directory_service_key as azure_directory_service_key,
)
from app.providers.gcp.metric_catalog_data import (
    CURATED as GCP_CURATED, DIRECTORY as GCP_DIRECTORY, directory_service_key as gcp_directory_service_key,
)

# SECURITY: see scripts/seed_metric_catalog.py's matching comment --
# this had the identical hardcoded password="root123" fallback and is
# fixed the identical way, reusing app.db.get_connection().


def seed_provider(cur, provider: str, curated: dict, directory: list, directory_key_fn=None) -> tuple[int, int]:
    curated_count = 0
    for service_key, (display_name, namespace, category, metrics) in curated.items():
        for metric_name, unit, statistic, is_default, description in metrics:
            interval = 60 if (category == "core" and is_default) else (300 if is_default else 900)
            cur.execute("""
                INSERT INTO metric_catalog
                    (service, namespace, display_service, metric_name,
                     statistic, unit, default_interval, category, description,
                     is_default, enabled, provider)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,1,%s)
                ON DUPLICATE KEY UPDATE
                    service          = VALUES(service),
                    display_service  = VALUES(display_service),
                    statistic        = VALUES(statistic),
                    unit             = VALUES(unit),
                    default_interval = VALUES(default_interval),
                    category         = VALUES(category),
                    description      = VALUES(description),
                    is_default       = VALUES(is_default),
                    provider         = VALUES(provider)
            """, (service_key, namespace, display_name, metric_name,
                  statistic, unit, interval, category, description, int(is_default), provider))
            curated_count += 1

    directory_count = 0
    curated_namespaces = {ns for _, ns, _, _ in curated.values()}
    for display_name, namespace in directory:
        if namespace in curated_namespaces:
            continue
        service_key = (directory_key_fn(namespace) if directory_key_fn
                       else namespace.split(".")[0].split("/")[-1].lower().replace(" ", "-"))
        cur.execute("""
            INSERT INTO metric_catalog
                (service, namespace, display_service, metric_name,
                 statistic, unit, default_interval, category, description,
                 is_default, enabled, provider)
            VALUES (%s,%s,%s,'',NULL,NULL,900,'directory',
                    'Namespace registered — metric names fetched on demand',
                    0,1,%s)
            ON DUPLICATE KEY UPDATE
                display_service  = VALUES(display_service),
                default_interval = VALUES(default_interval),
                provider         = VALUES(provider)
        """, (service_key, namespace, display_name, provider))
        directory_count += 1

    return curated_count, directory_count


def prune_stale_curated(cur, provider: str, curated: dict) -> tuple[int, list]:
    """Delete core/extended catalogue rows the code no longer defines (a metric renamed or dropped in
    metric_catalog_data.py). The seed only upserts, so without this a renamed metric leaves its OLD row behind as an
    enabled default: at onboarding it is selected and Azure Monitor is asked for a name that does not exist, which
    fails the whole batch query for that service. Rows an account has selected are never deleted -- returned for a
    warning instead."""
    # Keyed on (service, namespace, metric_name): the table's unique key is (provider, namespace, metric_name), so a
    # metric MOVED to another namespace (GCP Cloud Run request_count: run.googleapis.com/container ->
    # run.googleapis.com) is a new row and the old one is stale even though service + name are unchanged.
    wanted = {(svc, v[1], m[0]) for svc, v in curated.items() for m in v[3]}
    cur.execute("""
        SELECT mc.id, mc.service, mc.namespace, mc.metric_name,
               (SELECT COUNT(*) FROM account_metric_selections ams WHERE ams.metric_id = mc.id) AS n_sel
        FROM metric_catalog mc
        WHERE mc.provider = %s AND mc.category IN ('core', 'extended')
    """, (provider,))
    removed, kept = 0, []
    for row_id, service, namespace, metric_name, n_sel in cur.fetchall():
        if (service, namespace, metric_name) in wanted:
            continue
        if n_sel:
            kept.append((service, metric_name))
            continue
        cur.execute("DELETE FROM metric_catalog WHERE id = %s", (row_id,))
        removed += 1
    return removed, kept


def prune_stale_directory(cur, provider: str, curated: dict, directory, key_fn) -> tuple[int, list]:
    """Delete directory PLACEHOLDER rows (metric_name = '') whose (service, namespace) the code's directory list no
    longer has -- e.g. an older version listed a full metric type as a namespace. Rows that hold a metric name
    (discovered live, on demand) are never touched, and neither is a row an account has selected."""
    curated_ns = {v[1] for v in curated.values()}
    wanted = {(key_fn(ns), ns) for _n, ns in directory if ns not in curated_ns}
    cur.execute("""
        SELECT mc.id, mc.service, mc.namespace,
               (SELECT COUNT(*) FROM account_metric_selections ams WHERE ams.metric_id = mc.id) AS n_sel
        FROM metric_catalog mc
        WHERE mc.provider = %s AND mc.category = 'directory' AND (mc.metric_name IS NULL OR mc.metric_name = '')
    """, (provider,))
    removed, kept = 0, []
    for row_id, service, namespace, n_sel in cur.fetchall():
        if (service, namespace) in wanted:
            continue
        if n_sel:
            kept.append((service, namespace))
            continue
        cur.execute("DELETE FROM metric_catalog WHERE id = %s", (row_id,))
        removed += 1
    return removed, kept


def main():
    conn = get_connection()
    cur = conn.cursor()

    # Azure directory rows seeded by an older version of this script all carry service = 'microsoft' (see
    # app.providers.azure.metric_catalog_data.directory_service_key). Drop those that no account has selected so the
    # re-seed below does not leave a stale duplicate next to each correctly-keyed row.
    cur.execute("""
        DELETE mc FROM metric_catalog mc
        LEFT JOIN account_metric_selections ams ON ams.metric_id = mc.id
        WHERE mc.provider = 'azure' AND mc.service = 'microsoft' AND mc.category = 'directory'
          AND ams.metric_id IS NULL
    """)
    az_curated, az_dir = seed_provider(cur, "azure", AZURE_CURATED, AZURE_DIRECTORY,
                                       directory_key_fn=azure_directory_service_key)
    gcp_curated, gcp_dir = seed_provider(cur, "gcp", GCP_CURATED, GCP_DIRECTORY,
                                       directory_key_fn=gcp_directory_service_key)

    for label, prov, curated in (("Azure", "azure", AZURE_CURATED), ("GCP", "gcp", GCP_CURATED)):
        removed, kept = prune_stale_curated(cur, prov, curated)
        if removed:
            print(f"{label}: removed {removed} stale curated catalogue row(s) no longer defined in code")
        for svc, name in kept:
            print(f"WARNING: {label} catalogue row ({svc}, {name!r}) is no longer in code but an account has selected it; "
                  "left in place -- deselect it in the account's metric settings, then re-run this script.")

    for label, prov, curated, directory, key_fn in (
            ("Azure", "azure", AZURE_CURATED, AZURE_DIRECTORY, azure_directory_service_key),
            ("GCP", "gcp", GCP_CURATED, GCP_DIRECTORY, gcp_directory_service_key)):
        removed, kept = prune_stale_directory(cur, prov, curated, directory, key_fn)
        if removed:
            print(f"{label}: removed {removed} stale directory namespace row(s) no longer in code")
        for svc, ns in kept:
            print(f"WARNING: {label} directory row ({svc}, {ns!r}) is no longer in code but an account has selected it; left in place.")

    conn.commit()
    cur.close()
    conn.close()
    print(f"Azure: seeded {az_curated} curated metrics, {az_dir} directory namespaces")
    print(f"GCP:   seeded {gcp_curated} curated metrics, {gcp_dir} directory namespaces")


if __name__ == "__main__":
    main()
