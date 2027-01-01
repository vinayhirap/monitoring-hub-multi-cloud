"""
Creation date of each Azure resource. Discovery's per-service list calls do not return it; the generic ARM resource
list does when asked to expand it (one free read for the whole subscription). Stored in resource_details, the same
table the AWS details use, so the Resources page and its reports pick it up.
"""
import json
import logging

logger = logging.getLogger(__name__)


def created_dates(client) -> dict:
    """{lower-cased ARM id: 'YYYY-MM-DD'}. ARM ids are case-insensitive and Azure does not return one casing."""
    out = {}
    for r in client.resources.list(expand="createdTime"):
        if r.id and getattr(r, "created_time", None):
            out[r.id.lower()] = r.created_time.strftime("%Y-%m-%d")
    return out


def sync_azure_details(account, secret):
    """Never raises: a creation date is an extra, discovery must carry on without it."""
    try:
        from azure.mgmt.resource.resources import ResourceManagementClient

        from app.db import get_connection
        from app.providers.azure.discovery import _credential

        dates = created_dates(ResourceManagementClient(_credential(account, secret), account["subscription_id"]))
        conn = get_connection(); cur = conn.cursor(dictionary=True)
        try:
            cur.execute("SELECT resource_type, resource_id FROM resources WHERE aws_account_id = %s", (account["id"],))
            for row in cur.fetchall():
                created = dates.get(str(row["resource_id"]).lower())
                if created:
                    cur.execute("""
                        INSERT INTO resource_details (aws_account_id, resource_type, resource_id, details, updated_at)
                        VALUES (%s, %s, %s, %s, UTC_TIMESTAMP())
                        ON DUPLICATE KEY UPDATE details = VALUES(details), updated_at = VALUES(updated_at)
                    """, (account["id"], row["resource_type"], row["resource_id"][:500], json.dumps({"created": created})))
            conn.commit()
        finally:
            cur.close(); conn.close()
    except Exception as e:
        logger.warning("Azure creation dates not read for %s: %s", account.get("account_name"), e)
