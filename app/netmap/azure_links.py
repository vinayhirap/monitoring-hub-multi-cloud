"""
Azure links for the Application flow view, from the same list calls the network map makes: load balancer and
application gateway to their backends, private endpoint to its service, virtual machine to its disks. Only links whose
two ends are both discovered resources are stored.
"""
import logging

logger = logging.getLogger(__name__)

_LABELS = {"routes to": "routes_to", "private link to": "private_link"}
# If one of these could not be read, the answer is partial and storing it would delete links that still exist.
_NEEDED = ("Network interfaces", "Virtual machines", "Load balancers", "Application gateways", "Private endpoints",
           "App Service / Functions")


def edges(netmap, known_ids):
    """{relationship type: [(source, target)]} using the ids exactly as discovery stored them (ARM ids ignore case)."""
    known = {str(i).lower(): i for i in known_ids}
    found = [(_LABELS[l["label"]], l["source"], l["target"]) for l in netmap["links"] if l["label"] in _LABELS]
    found += [("attached_disk", vm, disk) for vm, disk in netmap.get("storage_links", [])]
    out: dict = {}
    for kind, source, target in found:
        a, b = known.get(source.lower()), known.get(target.lower())
        if a and b:
            out.setdefault(kind, []).append((a, b))
    return out


def sync_azure_links(account, secret):
    """Never raises: links are an extra, discovery must carry on without them."""
    try:
        from app.db import get_connection
        from app.netmap import azure
        from app.providers.azure.discovery import _credential
        from app.topology_sync import sync_auto_edges

        netmap = azure.build(_credential(account, secret), account["subscription_id"])
        if any(w.startswith(_NEEDED) for w in netmap["warnings"]):
            logger.warning("Azure links not updated for %s: %s", account.get("account_name"), "; ".join(netmap["warnings"]))
            return
        conn = get_connection(); cur = conn.cursor(dictionary=True)
        try:
            cur.execute("SELECT resource_id FROM resources WHERE aws_account_id = %s", (account["id"],))
            known = [r["resource_id"] for r in cur.fetchall()]
        finally:
            cur.close(); conn.close()
        for kind, pairs in edges(netmap, known).items():
            sync_auto_edges(account["id"], kind, pairs)
    except Exception as e:
        logger.warning("Azure link sync failed for %s: %s", account.get("account_name"), e)
