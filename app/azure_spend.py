"""Whole-subscription Azure spend by service and resource group, in the billing currency.

Fetched on demand from Cost Management and cached per process (the API is heavily
rate limited). Needs Cost Management Reader on the subscription.
"""
import logging
import time
from datetime import datetime, timedelta, timezone

import requests

from app.credentials import load_credential
from app.db import get_connection

_TTL_OK, _TTL_ERROR = 6 * 3600, 300
_cache = {}


def _fetch(account, days):
    from azure.identity import ClientSecretCredential

    token = ClientSecretCredential(account["tenant_id"], account["client_id"], load_credential(account["id"])) \
        .get_token("https://management.azure.com/.default").token
    today = datetime.now(timezone.utc).date()
    body = {
        "type": "ActualCost", "timeframe": "Custom",
        "timePeriod": {"from": f"{today - timedelta(days=days - 1)}T00:00:00Z", "to": f"{today}T23:59:59Z"},
        "dataset": {"granularity": "None",
                    "aggregation": {"total": {"name": "PreTaxCost", "function": "Sum"}},
                    "grouping": [{"type": "Dimension", "name": n} for n in ("ServiceName", "ResourceGroupName")]},
    }
    url = (f"https://management.azure.com/subscriptions/{account['subscription_id']}"
           "/providers/Microsoft.CostManagement/query?api-version=2023-11-01")
    rows = []
    for _ in range(20):
        resp = requests.post(url, json=body, headers={"Authorization": f"Bearer {token}"}, timeout=30)
        if resp.status_code in (401, 403):
            raise RuntimeError("Needs the Cost Management Reader role on the subscription.")
        if resp.status_code == 429:
            raise RuntimeError("Azure is rate limiting cost queries. Try again in a few minutes.")
        resp.raise_for_status()
        props = resp.json()["properties"]
        cols = [c["name"].lower() for c in props["columns"]]
        for r in props["rows"]:
            row = dict(zip(cols, r))
            rows.append({"service": row.get("servicename") or "Other",
                         "resource_group": row.get("resourcegroupname") or "(none)",
                         "amount": float(row.get("pretaxcost") or 0), "currency": row.get("currency") or ""})
        url = props.get("nextLink")
        if not url:
            break
    return sorted(rows, key=lambda r: -r["amount"])


def spend(days):
    conn = get_connection(); cur = conn.cursor(dictionary=True)
    try:
        cur.execute("SELECT id, account_name, tenant_id, client_id, subscription_id FROM aws_accounts "
                    "WHERE status = 'active' AND provider = 'azure'")
        accounts = cur.fetchall()
    finally:
        cur.close(); conn.close()
    out = []
    for a in accounts:
        key = (a["id"], days)
        hit = _cache.get(key)
        if not hit or hit[0] < time.time():
            try:
                hit = (time.time() + _TTL_OK, {"rows": _fetch(a, days), "error": None})
            except Exception as e:
                msg = str(e) if isinstance(e, RuntimeError) else "Cost Management request failed; see server logs."
                logging.getLogger(__name__).warning(f"[azure spend] account={a['id']} {e}")
                hit = (time.time() + _TTL_ERROR, {"rows": [], "error": msg})
            _cache[key] = hit
        out.append({"account": a["account_name"], **hit[1]})
    return out
