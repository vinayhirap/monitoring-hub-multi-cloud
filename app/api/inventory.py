# app/api/inventory.py
"""
Resource Inventory: every resource CloudOps currently knows about, across the accounts the caller may see, with a
CSV / PDF download. Reads only the database (the discovery jobs keep it current); no cloud calls.
"""
from fastapi import APIRouter, Depends, HTTPException, Query, Response

from app import export_reports
from app.api.live_data import _AWS_STALE_AFTER_MINUTES
from app.auth.authorization import get_accessible_account_ids
from app.auth.permissions import require_permission
from app.db import get_connection

router = APIRouter(prefix="/api/inventory", tags=["Inventory"])
MAX_ROWS = 20000


def _rows(current_user: dict, account_id, resource_type, q):
    accessible = get_accessible_account_ids(current_user)
    if accessible is not None:
        if not accessible:
            return []
        if account_id is not None and account_id not in accessible:
            raise HTTPException(status_code=403, detail="You do not have access to this account")
    # Same presence rule as the Services and Topology pages: AWS rows not seen by recent discovery are gone.
    where = ["acc.status = 'active'", "r.resource_type <> 'eni'",
             f"(COALESCE(acc.provider, 'aws') <> 'aws' OR r.last_seen_at > NOW() - INTERVAL {_AWS_STALE_AFTER_MINUTES} MINUTE)"]
    params = []
    if account_id is not None:
        where.append("r.aws_account_id = %s")
        params.append(account_id)
    elif accessible is not None:
        where.append(f"r.aws_account_id IN ({', '.join(['%s'] * len(accessible))})")
        params.extend(accessible)
    if resource_type:
        where.append("r.resource_type = %s")
        params.append(resource_type)
    if q:
        where.append("(r.name LIKE %s OR r.resource_id LIKE %s)")
        like = "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        params.extend([like, like])

    conn = get_connection(); cur = conn.cursor(dictionary=True)
    try:
        cur.execute(f"""
            SELECT r.aws_account_id AS account_id, acc.account_name, COALESCE(acc.provider, 'aws') AS provider,
                   r.region, r.resource_type, r.name, r.resource_id, r.instance_state, r.env_resolved AS environment,
                   r.tags, r.last_seen_at
            FROM resources r
            JOIN aws_accounts acc ON acc.id = r.aws_account_id
            WHERE {' AND '.join(where)}
            ORDER BY acc.account_name, r.resource_type, r.name, r.resource_id
            LIMIT {MAX_ROWS}
        """, tuple(params))
        rows = cur.fetchall()
        counts = {}
        for key, sql in (("open_alerts", "SELECT aws_account_id, resource_id, COUNT(*) AS n FROM alerts WHERE resolved_at IS NULL GROUP BY aws_account_id, resource_id"),
                         ("open_findings", "SELECT aws_account_id, resource_id, COUNT(*) AS n FROM security_findings WHERE status = 'open' GROUP BY aws_account_id, resource_id")):
            cur.execute(sql)
            counts[key] = {(c["aws_account_id"], c["resource_id"]): c["n"] for c in cur.fetchall()}
        for r in rows:
            for key, by_resource in counts.items():
                r[key] = by_resource.get((r["account_id"], r["resource_id"]), 0)
        return rows
    finally:
        cur.close(); conn.close()


@router.get("")
def list_inventory(account_id: int = Query(None), resource_type: str = Query(None, max_length=60),
                   q: str = Query(None, max_length=200),
                   current_user: dict = Depends(require_permission("resources.view"))):
    rows = _rows(current_user, account_id, resource_type, q)
    for r in rows:
        r["tags"] = export_reports.tag_text(r.get("tags"))
        r["last_seen_at"] = r["last_seen_at"].strftime("%Y-%m-%dT%H:%M:%SZ") if r.get("last_seen_at") else None
    return rows


@router.get("/accounts")
def inventory_accounts(current_user: dict = Depends(require_permission("resources.view"))):
    """Accounts for the filter, gated like the list itself (not on accounts.view)."""
    accessible = get_accessible_account_ids(current_user)
    conn = get_connection(); cur = conn.cursor(dictionary=True)
    try:
        cur.execute("SELECT id, account_name FROM aws_accounts WHERE status = 'active' ORDER BY account_name")
        return [a for a in cur.fetchall() if accessible is None or a["id"] in accessible]
    finally:
        cur.close(); conn.close()


@router.get("/report")
def inventory_report(format: str = Query("pdf", pattern="^(pdf|csv)$"), account_id: int = Query(None),
                     resource_type: str = Query(None, max_length=60), q: str = Query(None, max_length=200),
                     current_user: dict = Depends(require_permission("resources.view"))):
    rows = _rows(current_user, account_id, resource_type, q)
    scope = (rows[0]["account_name"] if rows else "Selected account") if account_id is not None else "All accounts"
    filters = ", ".join(p for p in (resource_type, f'search "{q}"' if q else None) if p) or "All resource types"
    if format == "csv":
        body = ("\ufeff" + export_reports.inventory_csv(rows)).encode("utf-8")
        media = "text/csv; charset=utf-8"
    else:
        body = export_reports.inventory_pdf(rows, scope_label=scope, filter_label=filters)
        media = "application/pdf"
    name = export_reports.export_filename("Resource-Inventory", scope, format)
    return Response(content=body, media_type=media,
                    headers={"Content-Disposition": f'attachment; filename="{name}"', "Cache-Control": "no-store"})
