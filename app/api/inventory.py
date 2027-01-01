"""
Resources: the cloud resources discovered in the accounts the caller may see, with a CSV / PDF download. Cloud facts
only (no alerts, findings or environment classification). Reads the database: discovery records what exists, and
app/inventory_details.py what the cloud says about each one.
"""
import json
import logging

from fastapi import APIRouter, Depends, HTTPException, Query, Response

from app import cloud_catalog as catalog
from app import export_reports
from app.api.live_data import _AWS_STALE_AFTER_MINUTES
from app.auth.authorization import get_accessible_account_ids
from app.auth.permissions import require_permission
from app.db import get_connection

router = APIRouter(prefix="/api/inventory", tags=["Inventory"])
logger = logging.getLogger(__name__)
MAX_ROWS = 20000


def load_details(cur, account_ids):
    """{(account, type, resource_id): details}. Empty when migration 154 has not been applied yet."""
    if not account_ids:
        return {}
    try:
        cur.execute(f"SELECT aws_account_id, resource_type, resource_id, details FROM resource_details "
                    f"WHERE aws_account_id IN ({', '.join(['%s'] * len(account_ids))})", tuple(account_ids))
        rows = cur.fetchall()
    except Exception as e:
        logger.warning("resource_details not readable: %s", e)
        return {}
    out = {}
    for r in rows:
        value = r["details"]
        out[(r["aws_account_id"], r["resource_type"], r["resource_id"])] = json.loads(value) if isinstance(value, (str, bytes)) else value
    return out


def _rows(current_user: dict, account_id=None, resource_type=None, q=None, provider=None):
    accessible = get_accessible_account_ids(current_user)
    if accessible is not None:
        if not accessible:
            return []
        if account_id is not None and account_id not in accessible:
            raise HTTPException(status_code=403, detail="You do not have access to this account")
    # Same presence rule as the Services and Topology pages: AWS rows not seen by recent discovery are gone.
    where = ["acc.status = 'active'", "COALESCE(acc.provider, 'aws') <> 'onprem'",
             f"r.resource_type NOT IN ({', '.join(['%s'] * len(catalog.INTERNAL_TYPES))})",
             f"(COALESCE(acc.provider, 'aws') <> 'aws' OR r.last_seen_at > NOW() - INTERVAL {_AWS_STALE_AFTER_MINUTES} MINUTE)"]
    params = list(catalog.INTERNAL_TYPES)
    if provider:
        where.append("COALESCE(acc.provider, 'aws') = %s")
        params.append(provider)
    if account_id is not None:
        where.append("r.aws_account_id = %s")
        params.append(account_id)
    elif accessible is not None:
        where.append(f"r.aws_account_id IN ({', '.join(['%s'] * len(accessible))})")
        params.extend(accessible)
    if resource_type:
        where.append("r.resource_type = %s")
        params.append(resource_type)

    conn = get_connection(); cur = conn.cursor(dictionary=True)
    try:
        cur.execute(f"""
            SELECT r.aws_account_id AS account_id, acc.account_name, COALESCE(acc.provider, 'aws') AS provider,
                   COALESCE(NULLIF(acc.account_id, ''), acc.subscription_id, acc.project_id) AS account_ref,
                   r.region, r.resource_type, r.name, r.resource_id, r.instance_state, r.tags
            FROM resources r
            JOIN aws_accounts acc ON acc.id = r.aws_account_id
            WHERE {' AND '.join(where)}
            ORDER BY acc.account_name, r.resource_type, r.name, r.resource_id
            LIMIT {MAX_ROWS}
        """, tuple(params))
        rows = cur.fetchall()
        details = load_details(cur, sorted({r["account_id"] for r in rows}))
    finally:
        cur.close(); conn.close()
    out = [catalog.describe(r, details.get((r["account_id"], r["resource_type"], r["resource_id"]))) for r in rows]
    needle = (q or "").strip().lower()
    if needle:
        out = [r for r in out if needle in f"{r['name']} {r['resource_id']} {r['tags']}".lower()]
    return out


@router.get("")
def list_inventory(account_id: int = Query(None), resource_type: str = Query(None, max_length=60),
                   q: str = Query(None, max_length=200), provider: str = Query(None, pattern="^(aws|azure|gcp)$"),
                   current_user: dict = Depends(require_permission("resources.view"))):
    return _rows(current_user, account_id, resource_type, q, provider)


@router.get("/accounts")
def inventory_accounts(current_user: dict = Depends(require_permission("resources.view"))):
    """Accounts for the filter, gated like the list itself (not on accounts.view)."""
    accessible = get_accessible_account_ids(current_user)
    conn = get_connection(); cur = conn.cursor(dictionary=True)
    try:
        cur.execute("SELECT id, account_name, COALESCE(provider, 'aws') AS provider FROM aws_accounts "
                    "WHERE status = 'active' AND COALESCE(provider, 'aws') <> 'onprem' ORDER BY account_name")
        return [a for a in cur.fetchall() if accessible is None or a["id"] in accessible]
    finally:
        cur.close(); conn.close()


@router.get("/report")
def inventory_report(format: str = Query("pdf", pattern="^(pdf|csv|xlsx)$"), account_id: int = Query(None),
                     resource_type: str = Query(None, max_length=60), q: str = Query(None, max_length=200),
                     provider: str = Query(None, pattern="^(aws|azure|gcp)$"),
                     current_user: dict = Depends(require_permission("resources.view"))):
    rows = _rows(current_user, account_id, resource_type, q, provider)
    cloud = catalog.PROVIDERS.get(provider, "")
    if account_id is not None:
        scope = rows[0]["account_name"] if rows else "Selected account"
    else:
        scope = f"All {cloud} accounts".replace("  ", " ")
    filters = ", ".join(p for p in (resource_type and " ".join(catalog.service_of(resource_type)),
                                    f'search "{q}"' if q else None) if p) or "All resource types"
    prepared_by = current_user.get("username") or current_user.get("email") or ""
    if format == "xlsx":
        body = export_reports.inventory_xlsx(rows, filter_label=filters, prepared_by=prepared_by)
        media = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    elif format == "csv":
        body = ("\ufeff" + export_reports.inventory_csv(rows)).encode("utf-8")
        media = "text/csv; charset=utf-8"
    else:
        body = export_reports.inventory_pdf(rows, scope_label=scope, filter_label=filters, prepared_by=prepared_by)
        media = "application/pdf"
    name = export_reports.export_filename("Cloud-Resource", scope, format)
    return Response(content=body, media_type=media,
                    headers={"Content-Disposition": f'attachment; filename="{name}"', "Cache-Control": "no-store"})
