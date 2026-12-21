"""One-time copy of Azure Monitor metric alert rules into CloudOps thresholds.

CloudOps thresholds are per account + metric, so several rules on one metric
collapse to the strictest. Runs once per account, so later edits in CloudOps
are never overwritten. Total rules are divided by their window in minutes (an
average rate, so a short burst can alert sooner than in Azure). Skipped (and
logged): dynamic thresholds, Count rules, and metrics not in the catalog.
"""
import logging

from app import threshold_effective
from app.db import get_connection

logger = logging.getLogger(__name__)

_OPS = {"GreaterThan": ">", "GreaterThanOrEqual": ">=", "LessThan": "<", "LessThanOrEqual": "<="}


def _collect(rules):
    """{(namespace, metric, op): {"warning": v, "critical": v}}"""
    out, skipped = {}, []
    for rule in rules:
        if not rule.enabled:
            continue
        level = "critical" if rule.severity <= 1 else "warning"
        for c in getattr(rule.criteria, "all_of", None) or []:
            op = _OPS.get(str(getattr(c, "operator", "")))
            value = getattr(c, "threshold", None)
            agg = str(getattr(c, "time_aggregation", ""))
            if not op or value is None or agg == "Count":
                skipped.append(f"{rule.name}: {c.metric_name}")
                continue
            if agg == "Total":   # CloudOps samples are per-minute totals
                value = value / max(rule.window_size.total_seconds() / 60, 1)
            namespace = c.metric_namespace or rule.target_resource_type or ""
            if not namespace and rule.scopes and "/providers/" in rule.scopes[0]:
                parts = rule.scopes[0].split("/providers/")[-1].split("/")
                namespace = "/".join([parts[0]] + parts[1::2])
            limits = out.setdefault((namespace.lower(), c.metric_name.lower(), op), {})
            strict = min if op.startswith(">") else max
            limits[level] = strict(value, limits.get(level, value))
    return out, skipped


def _merge(op, limits, old):
    """Fill the level Azure did not define from the existing row, if it stays consistent."""
    above = op.startswith(">")
    warn, crit = limits.get("warning"), limits.get("critical")
    if warn is None:
        keep = old and (old[0] <= crit if above else old[0] >= crit)
        warn = old[0] if keep else crit
    if crit is None:
        # Keep an existing critical only if it is strictly beyond the warning; otherwise store a
        # value no metric reaches (the column is NOT NULL), so a warning-level rule never pages as critical.
        keep = old and (old[1] > warn if above else old[1] < warn)
        crit = old[1] if keep else (1e30 if above else -1e30)
    return warn, crit


def import_alert_rules(account, cred):
    from azure.mgmt.monitor import MonitorManagementClient

    client = MonitorManagementClient(cred, account["subscription_id"])
    wanted, skipped = _collect(client.metric_alerts.list_by_subscription())
    conn = get_connection(); cur = conn.cursor()
    imported = 0
    try:
        for (namespace, metric, op), limits in wanted.items():
            cur.execute("SELECT id, service FROM metric_catalog WHERE LOWER(namespace) = %s AND LOWER(metric_name) = %s",
                        (namespace, metric))
            matches = cur.fetchall()
            if not matches:
                skipped.append(f"not in catalog: {namespace}/{metric}")
            for metric_id, service in matches:
                cur.execute("SELECT warning_value, critical_value FROM thresholds WHERE aws_account_id = %s AND metric_id = %s",
                            (account["id"], metric_id))
                warn, crit = _merge(op, limits, cur.fetchone())
                cur.execute("""
                    INSERT INTO thresholds (aws_account_id, resource_type, metric_id, warning_value, critical_value, comparison, enabled)
                    VALUES (%s, %s, %s, %s, %s, %s, 1)
                    ON DUPLICATE KEY UPDATE warning_value = VALUES(warning_value),
                        critical_value = VALUES(critical_value), comparison = VALUES(comparison), enabled = 1
                """, (account["id"], service, metric_id, warn, crit, op))
                cur.execute("""INSERT IGNORE INTO account_metric_selections (aws_account_id, metric_id, enabled, source)
                               VALUES (%s, %s, 1, 'discovered')""", (account["id"], metric_id))
                imported += 1
        cur.execute("UPDATE aws_accounts SET azure_alerts_imported_at = NOW() WHERE id = %s", (account["id"],))
        conn.commit()
    finally:
        cur.close(); conn.close()
    threshold_effective.invalidate(account["id"])
    logger.info(f"[azure alert import] account={account['id']} imported={imported} skipped={skipped}")
