# app/api/security.py
"""
Read-only-plus-console-link API for security_findings
(db/migrations/035_security_findings.sql, app/collector/cspm.py).
Findings themselves are entirely system-generated (like incidents --
see app/api/incidents.py's own docstring for the same reasoning) --
no create/edit/delete surface, gated on security.view only. The one
write side effect anywhere in this module is the audit-log entry the
console-url endpoint's underlying provider call makes for AWS (see
app/aws/federation.py's _write_console_open_audit) -- same pattern as
app/api/alerts.py's and app/api/admin/accounts.py's console-url
endpoints, not something specific to security findings.

2026-09-17 additions (see repo audit): an `account_id` filter (the
existing `accessible` scoping only ever restricted *which* accounts a
caller could see across every request -- there was no way to narrow
to just one on top of that, unlike every other list page in this
app), a lightweight `/accounts` endpoint to populate that filter's
dropdown without depending on the separate accounts.view permission,
and a `/{finding_id}/console-url` endpoint so a finding's Resource
column can deep-link straight into the correct account's console
instead of leaving "go find this yourself in AWS/Azure/GCP" implicit.
"""
import logging
from fastapi import APIRouter, Depends, HTTPException, Query, Response
from app import export_reports
from app.api.inventory import load_details
from app.db import get_connection
from app.auth.permissions import require_permission
from app.auth.authorization import get_accessible_account_ids

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/security-findings", tags=["Security"])

# check_id -> console-link (service, resource_id, resource_name) resolver.
#
# AWS check_ids map to the `service` keys app/aws/federation.py's
# resource_console_destination() already understands (extended
# alongside this change for "security_group"/"iam_user" -- see that
# file). Azure check_ids need no mapping at all: cspm.py stores the
# full ARM resource ID as resource_id, and AzureProvider.get_console_url
# builds its link directly from that path, ignoring `service` entirely.
# GCP check_ids map to the service keys app/providers/gcp/provider.py's
# get_console_url() dispatches on (added "gce_firewall_rule" alongside
# this change; "gcs_bucket" already existed for the metrics/discovery
# side and is reused as-is here).
def _console_params_for_finding(check_id: str, resource_id: str):
    """Returns (service, resource_id, resource_name) for the
    provider.get_console_url() call. Falls back to (None, resource_id,
    None) for any check_id not listed here -- Azure's provider ignores
    `service` anyway, and an unrecognized AWS/GCP service degrades to
    that provider's generic account/project console home rather than
    erroring, same "never fake precision" fallback every provider's
    get_console_url already documents."""
    if check_id == "s3_bucket_public":
        return "s3", resource_id, None
    if check_id in ("ebs_unencrypted", "ebs_unattached"):
        return "ebs", resource_id, None
    if check_id == "sg_open_to_world":
        return "security_group", resource_id, None
    if check_id == "iam_user_no_mfa":
        return "iam_user", resource_id, resource_id
    if check_id == "iam_stale_access_key":
        # cspm.py stores this as "username:key-id" -- see that file's
        # _check_stale_access_keys for why the username has to travel
        # with the finding at all.
        username = resource_id.split(":", 1)[0] if ":" in resource_id else resource_id
        return "iam_user", resource_id, username
    if check_id == "gcp_firewall_open_to_world":
        return "gce_firewall_rule", resource_id, resource_id
    if check_id == "gcp_gcs_bucket_public":
        return "gcs_bucket", resource_id, resource_id
    return None, resource_id, None


def _accessible_where(current_user: dict, where: list, params: list) -> bool:
    """Appends the account-scoping clause in place; returns False if
    the caller should get an empty result immediately (accessible ==
    [] -- a real scope with zero accounts in it, distinct from
    accessible is None meaning FULL_ACCESS)."""
    accessible = get_accessible_account_ids(current_user)
    if accessible is None:
        return True
    if not accessible:
        return False
    placeholders = ", ".join(["%s"] * len(accessible))
    where.append(f"f.aws_account_id IN ({placeholders})")
    params.extend(accessible)
    return True


@router.get("")
def list_findings(
    status: str = Query("open", pattern="^(open|resolved|all)$"),
    severity: str = Query(None, pattern="^(HIGH|MEDIUM|LOW)$"),
    account_id: int = Query(None, description="Filter to a single aws_accounts.id"),
    limit: int = Query(1000, ge=1, le=5000),
    offset: int = Query(0, ge=0),
    response: Response = None,
    current_user: dict = Depends(require_permission("security.view")),
):
    """Bounded (F27): at most `limit` rows per call; the full match count
    is returned in the X-Total-Count header for paging. Findings of
    deactivated accounts are excluded (F26) -- they can no longer be
    rescanned, so they'd otherwise stay 'open' forever."""
    conn = get_connection(); cursor = conn.cursor(dictionary=True)
    try:
        where = ["acc.status = 'active'"]
        params = []
        if status != "all":
            where.append("f.status = %s")
            params.append(status)
        if severity:
            where.append("f.severity = %s")
            params.append(severity)
        if not _accessible_where(current_user, where, params):
            return []
        if account_id is not None:
            where.append("f.aws_account_id = %s")
            params.append(account_id)

        where_sql = " AND ".join(where)
        if response is not None:
            cursor.execute(f"""
                SELECT COUNT(*) AS n
                FROM security_findings f
                JOIN aws_accounts acc ON acc.id = f.aws_account_id
                WHERE {where_sql}
            """, tuple(params))
            response.headers["X-Total-Count"] = str(cursor.fetchone()["n"])
        cursor.execute(f"""
            SELECT f.*, acc.account_name, acc.provider AS account_provider
            FROM security_findings f
            JOIN aws_accounts acc ON acc.id = f.aws_account_id
            WHERE {where_sql}
            ORDER BY FIELD(f.severity, 'HIGH', 'MEDIUM', 'LOW'), f.last_seen_at DESC, f.id DESC
            LIMIT %s OFFSET %s
        """, (*params, limit, offset))
        return cursor.fetchall()
    finally:
        cursor.close(); conn.close()


def _enrich(rows):
    """Adds what a reader needs to act: the cloud account number, the resource's name and, where the check stores none,
    its region."""
    ids = sorted({r["aws_account_id"] for r in rows})
    if not ids:
        return
    marks = ", ".join(["%s"] * len(ids))
    conn = get_connection(); cur = conn.cursor(dictionary=True)
    try:
        cur.execute(f"SELECT id, COALESCE(NULLIF(account_id, ''), subscription_id, project_id) AS ref FROM aws_accounts "
                    f"WHERE id IN ({marks})", tuple(ids))
        refs = {a["id"]: a["ref"] for a in cur.fetchall()}
        cur.execute(f"SELECT aws_account_id, resource_id, name, region FROM resources WHERE aws_account_id IN ({marks})", tuple(ids))
        known = {(x["aws_account_id"], x["resource_id"]): x for x in cur.fetchall()}
        named = {(k[0], k[2]): v.get("name") for k, v in load_details(cur, ids).items() if v.get("name")}
    finally:
        cur.close(); conn.close()
    for r in rows:
        key = (r["aws_account_id"], r.get("resource_id"))
        row = known.get(key) or {}
        r["account_ref"] = refs.get(r["aws_account_id"])
        r["resource_name"] = named.get(key) or row.get("name")
        r["region"] = r.get("region") or row.get("region")


@router.get("/report")
def findings_report(
    format: str = Query("pdf", pattern="^(pdf|csv|xlsx)$"),
    status: str = Query("open", pattern="^(open|resolved|all)$"),
    severity: str = Query(None, pattern="^(HIGH|MEDIUM|LOW)$"),
    account_id: int = Query(None),
    check_id: str = Query(None, max_length=80),
    q: str = Query(None, max_length=200),
    current_user: dict = Depends(require_permission("security.view")),
):
    """CSV / PDF of the findings on screen, grouped by account. Same scoping and filters as the list."""
    rows = list_findings(status=status, severity=severity, account_id=account_id, limit=5000, offset=0,
                         response=None, current_user=current_user)
    if check_id:
        rows = [r for r in rows if r["check_id"] == check_id]
    if q and q.strip():
        needle = q.strip().lower()
        rows = [r for r in rows if needle in " ".join(str(v or "") for v in (
            r.get("resource_id"), r.get("account_name"), r.get("description"),
            export_reports.CHECK_LABELS.get(r["check_id"], r["check_id"]))).lower()]
    _enrich(rows)
    scope = (rows[0]["account_name"] if rows else "Selected account") if account_id is not None else "All accounts"
    filters = ", ".join(p for p in (f"Status: {status.title()}", f"Severity: {severity.title()}" if severity else None,
                                    export_reports.CHECK_LABELS.get(check_id, check_id) if check_id else None,
                                    f'search "{q}"' if q else None) if p)
    prepared_by = current_user.get("username") or current_user.get("email") or ""
    if format == "xlsx":
        body = export_reports.findings_xlsx(rows, filter_label=filters, prepared_by=prepared_by)
        media = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    elif format == "csv":
        body, media = ("\ufeff" + export_reports.findings_csv(rows)).encode("utf-8"), "text/csv; charset=utf-8"
    else:
        body, media = export_reports.findings_pdf(rows, scope_label=scope, filter_label=filters, prepared_by=prepared_by), "application/pdf"
    name = export_reports.export_filename("Security-Findings", scope, format)
    return Response(content=body, media_type=media,
                    headers={"Content-Disposition": f'attachment; filename="{name}"', "Cache-Control": "no-store"})


@router.get("/accounts")
def list_findings_accounts(current_user: dict = Depends(require_permission("security.view"))):
    """
    Every account this caller can see findings for, regardless of
    whether it currently has any -- used to populate the Account
    filter dropdown on the frontend. Deliberately its own endpoint
    (gated on security.view, same as the rest of this router) rather
    than reusing GET /api/admin/accounts, which requires the separate
    accounts.view permission -- a viewer with security.view but not
    accounts.view should still get a working account filter here.
    """
    accessible = get_accessible_account_ids(current_user)
    conn = get_connection(); cursor = conn.cursor(dictionary=True)
    try:
        where = ["status = 'active'"]
        params = []
        if accessible is not None:
            if not accessible:
                return []
            placeholders = ", ".join(["%s"] * len(accessible))
            where.append(f"id IN ({placeholders})")
            params.extend(accessible)

        cursor.execute(f"""
            SELECT id AS account_id, account_name, provider
            FROM aws_accounts
            WHERE {' AND '.join(where)}
            ORDER BY account_name
        """, tuple(params))
        return cursor.fetchall()
    finally:
        cursor.close(); conn.close()


@router.get("/summary")
def findings_summary(current_user: dict = Depends(require_permission("security.view"))):
    """
    Per-account open-finding counts by severity -- the "posture score"
    view for a fleet overview page, same shape as
    app/api/incidents.py's fleet-wide health summary.
    """
    accessible = get_accessible_account_ids(current_user)
    conn = get_connection(); cursor = conn.cursor(dictionary=True)
    try:
        where = ["f.status = 'open'", "acc.status = 'active'"]
        params = []
        if accessible is not None:
            if not accessible:
                return []
            placeholders = ", ".join(["%s"] * len(accessible))
            where.append(f"f.aws_account_id IN ({placeholders})")
            params.extend(accessible)

        cursor.execute(f"""
            SELECT acc.id AS account_id, acc.account_name,
                   SUM(f.severity = 'HIGH')   AS high_count,
                   SUM(f.severity = 'MEDIUM') AS medium_count,
                   SUM(f.severity = 'LOW')    AS low_count,
                   COUNT(*) AS total_open
            FROM security_findings f
            JOIN aws_accounts acc ON acc.id = f.aws_account_id
            WHERE {' AND '.join(where)}
            GROUP BY acc.id, acc.account_name
            ORDER BY high_count DESC, total_open DESC
        """, tuple(params))
        return cursor.fetchall()
    finally:
        cursor.close(); conn.close()


def _get_finding_and_account(finding_id: int):
    """Returns the finding row joined with its full aws_accounts row
    (dict, prefixed so nothing collides -- f_* / everything else is
    the account), or None if the finding doesn't exist."""
    conn = get_connection(); cursor = conn.cursor(dictionary=True)
    try:
        cursor.execute("""
            SELECT f.id AS f_id, f.check_id AS f_check_id, f.resource_id AS f_resource_id,
                   f.aws_account_id AS f_account_id, f.region AS f_region, acc.*
            FROM security_findings f
            JOIN aws_accounts acc ON acc.id = f.aws_account_id
            WHERE f.id = %s
        """, (finding_id,))
        return cursor.fetchone()
    finally:
        cursor.close(); conn.close()


@router.post("/{finding_id}/console-url")
def get_finding_console_url(
    finding_id: int,
    current_user: dict = Depends(require_permission("security.view")),
):
    """
    Deep link into this finding's resource, in this finding's account,
    on whichever cloud that account actually lives on -- dispatched
    through the provider layer exactly the way app/api/alerts.py's
    /{alert_id}/console-url does, so this works for AWS, Azure and GCP
    findings alike without this endpoint needing to know the
    difference.

    POST, not GET: mirrors alerts.py/admin/accounts.py's identical
    reasoning -- AWS's leg of this call writes an audit-log entry as a
    side effect (app/aws/federation.py's _write_console_open_audit),
    which a GET would let a CSRF'd top-level navigation trigger under
    SameSite=Lax cookies.
    """
    row = _get_finding_and_account(finding_id)
    if not row:
        raise HTTPException(status_code=404, detail="Finding not found")

    # SECURITY: scope check BEFORE building any link -- same
    # account_id-not-in-accessible pattern as _require_alert_access in
    # app/api/alerts.py. Without this, any user holding the ROLE-level
    # security.view permission (not itself account-scoped) could pull
    # a live console link into an account entirely outside their
    # assigned scope just by iterating finding_id.
    accessible = get_accessible_account_ids(current_user)
    if accessible is not None and row["f_account_id"] not in accessible:
        # 404, not 403: a distinct status let an out-of-scope caller
        # enumerate which finding ids exist in other accounts.
        raise HTTPException(status_code=404, detail="Finding not found")

    service, resource_id, resource_name = _console_params_for_finding(row["f_check_id"], row["f_resource_id"])

    try:
        from app.providers.registry import get_provider
        from app.aws.federation import NoConsoleCredentialsError
        provider = get_provider(row.get("provider") or "aws")
        url = provider.get_console_url(
            # Regional findings (SG/EBS, F17) must open in THEIR region.
            row, resource_id, row.get("f_region") or row.get("default_region"),
            service=service, resource_name=resource_name,
            requested_by=current_user["username"],
        )
    except NoConsoleCredentialsError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception:
        logger.exception("Failed to build console URL for security finding %s", finding_id)
        raise HTTPException(status_code=502, detail="Could not generate console link")

    return {"url": url, "account_id": row["f_account_id"]}
