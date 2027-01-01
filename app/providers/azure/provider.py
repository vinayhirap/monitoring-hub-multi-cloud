# app/providers/azure/provider.py
"""
AzureProvider — CloudProvider implementation for Azure, backed by a real
Service Principal (tenant_id/client_id/client_secret/subscription_id) and
the azure-mgmt-* SDKs. No stubs: validate_credentials really calls ARM,
discover_resources really enumerates resources, get_console_url builds a
real Azure Portal deep link.
"""
import itertools
import logging

from app.providers.base import CloudProvider

logger = logging.getLogger(__name__)

# How many resources preflight() will scan, at most, looking for one that publishes platform metrics.
_PROBE_SCAN_LIMIT = 500


def _metric_capable_types() -> set:
    """Lower-cased ARM resource types CloudOps collects metrics for (curated + directory catalogue)."""
    from app.providers.azure.metric_catalog_data import CURATED, DIRECTORY
    types = {entry[1].lower() for entry in CURATED.values()}
    types.update(ns.lower() for _, ns in DIRECTORY)
    return types


def _probe_error_kind(exc) -> str:
    """Classify a failed metric-definitions probe: 'authz' (the principal really lacks Monitoring Reader),
    'unsupported' (the probed resource type does not publish platform metrics: a 400 BadRequest, harmless),
    or 'other'. Only 'authz' justifies telling the operator to assign Monitoring Reader."""
    status = getattr(exc, "status_code", None)
    text = str(exc)
    if status in (401, 403) or "AuthorizationFailed" in text or "AuthenticationFailed" in text:
        return "authz"
    if status == 400 or "not a supported platform metric namespace" in text or "BadRequest" in text:
        return "unsupported"
    return "other"


class AzureProvider(CloudProvider):
    name = "azure"

    def validate_credentials(self, account: dict) -> dict:
        from azure.identity import ClientSecretCredential
        from azure.mgmt.resource.resources import ResourceManagementClient
        from app.credentials import load_credential

        tenant_id = (account.get("tenant_id") or "").strip()
        client_id = (account.get("client_id") or "").strip()
        subscription_id = (account.get("subscription_id") or "").strip()
        secret = account.get("client_secret") or load_credential(account.get("id"))

        if not (tenant_id and client_id and subscription_id and secret):
            raise ValueError(
                "tenant_id, client_id, subscription_id and client_secret are all required"
            )

        cred = ClientSecretCredential(tenant_id=tenant_id, client_id=client_id, client_secret=secret)
        # A real ARM call scoped to the given subscription — fails with a
        # clear auth/authorization error if the Service Principal is wrong
        # or lacks Reader on this subscription.
        rm_client = ResourceManagementClient(cred, subscription_id)
        group_count = sum(1 for _ in rm_client.resource_groups.list())
        return {
            "status": "success",
            "subscription_id": subscription_id,
            "resource_groups_visible": group_count,
        }

    def preflight(self, account: dict) -> list:
        """Non-fatal readiness checks run by Test Connection AFTER validate_credentials() passed. Returns a list of
        human-readable warnings (empty = all good). validate_credentials only proves Reader on the subscription;
        an account can pass that and still collect nothing, so check the three things that make that happen:
        the metric catalog is seeded, Microsoft.Insights is registered, and the principal can read metric
        definitions (Monitoring Reader). Never raises."""
        warnings = []
        try:
            from app.db import get_connection
            conn = get_connection(); cur = conn.cursor()
            try:
                cur.execute("SELECT COUNT(*) FROM metric_catalog WHERE provider = 'azure' AND category IN ('core','extended')")
                if not cur.fetchone()[0]:
                    warnings.append("The Azure metric catalog is empty: run 'python scripts/seed_multicloud_metric_catalog.py' "
                                    "on this server, otherwise no Azure metrics will be enabled for this account.")
            finally:
                cur.close(); conn.close()
        except Exception as e:
            warnings.append(f"Could not check the Azure metric catalog: {e}")

        try:
            from azure.identity import ClientSecretCredential
            from azure.mgmt.resource.resources import ResourceManagementClient
            from azure.mgmt.monitor import MonitorManagementClient
            from app.credentials import load_credential

            secret = account.get("client_secret") or load_credential(account.get("id"))
            cred = ClientSecretCredential(tenant_id=(account.get("tenant_id") or "").strip(),
                                          client_id=(account.get("client_id") or "").strip(), client_secret=secret)
            sub = (account.get("subscription_id") or "").strip()
            rm = ResourceManagementClient(cred, sub)
            try:
                state = (rm.providers.get("Microsoft.Insights").registration_state or "").lower()
                if state != "registered":
                    warnings.append(f"Resource provider Microsoft.Insights is '{state or 'unknown'}' in this subscription; "
                                    "register it (Subscriptions > Resource providers) or Azure Monitor metric reads will fail.")
            except Exception as e:
                warnings.append(f"Could not read the Microsoft.Insights registration: {e}")
            try:
                # Probe a resource whose type actually publishes platform metrics. The first resource in a subscription
                # can be a placeholder that does not (e.g. the free-trial Microsoft.BillingBenefits/freeServices), and
                # asking Azure Monitor about it returns a 400 that used to be misreported as a missing Monitoring Reader.
                capable = _metric_capable_types()
                probe = next((r for r in itertools.islice(rm.resources.list(), _PROBE_SCAN_LIMIT)
                              if (getattr(r, "type", "") or "").lower() in capable), None)
                if probe is None:
                    logger.info("azure preflight: no resource of a metric-capable type yet; Monitoring Reader not probed")
                else:
                    list(MonitorManagementClient(cred, sub).metric_definitions.list(probe.id))
            except Exception as e:
                kind = _probe_error_kind(e)
                if kind == "authz":
                    warnings.append("Metric definitions could not be read; assign the 'Monitoring Reader' role to the service "
                                    f"principal on the subscription. Detail: {e}")
                elif kind == "unsupported":
                    logger.info(f"azure preflight: metric probe hit a resource type without platform metrics (ignored): {e}")
                else:
                    warnings.append(f"Could not verify metric access right now ({type(e).__name__}); "
                                    "run Test Connection again, or check network access to management.azure.com.")
        except Exception as e:
            warnings.append(f"Preflight could not run: {e}")
        return warnings

    def get_console_url(self, account: dict, resource_id: str, region: str,
                         service: str | None = None,
                         resource_name: str | None = None,
                         ecs_service_name: str | None = None,
                         requested_by: str | None = None) -> str:
        # requested_by unused: this provider deep-links straight into
        # its own cloud portal, which already requires the operator to
        # sign in with their own Azure AD identity -- no shared/
        # impersonated identity to attribute here (AWS's console link
        # doesn't mint one either any more, see app/aws/federation.py,
        # but still records requested_by in its own audit log).
        # Azure resource IDs are already full ARM paths
        # (/subscriptions/.../resourceGroups/.../providers/...), so the
        # portal deep link is a direct construction -- no server-side
        # credential-minting step needed the way AWS's OLD (removed)
        # console federation approach required.
        tenant_id = account.get("tenant_id") or ""
        rid = resource_id or ""
        if not rid:
            # Page-level button: no single resource, so open the portal's list for this resource type.
            from app.providers.azure.metric_catalog_data import CURATED
            entry = CURATED.get(service or "")
            base = f"https://portal.azure.com/#@{tenant_id}"
            if entry:
                arm_type = "Microsoft.Web/sites" if service == "function_app" else entry[1]
                return f"{base}/browse/{arm_type.replace('/', '%2F')}"
            sub_id = account.get("subscription_id") or account.get("account_id")
            return f"{base}/resource/subscriptions/{sub_id}/overview"
        if not rid.startswith("/"):
            rid = f"/{rid}"
        return f"https://portal.azure.com/#@{tenant_id}/resource{rid}/overview"

    def discover_resources(self) -> None:
        from app.db import get_connection
        from app.credentials import load_credential
        from app.providers.azure.discovery import discover_account_resources, detected_service_keys

        conn = get_connection()
        cursor = conn.cursor(dictionary=True)
        try:
            cursor.execute("""
                SELECT id, account_name, account_id, tenant_id, subscription_id,
                       client_id, default_region, azure_alerts_imported_at
                FROM aws_accounts
                WHERE status = 'active' AND provider = 'azure'
            """)
            accounts = cursor.fetchall()
        finally:
            cursor.close()
            conn.close()

        for account in accounts:
            try:
                secret = load_credential(account["id"])
                if not secret:
                    continue
                counts = discover_account_resources(account, secret)

                # Links for the Application flow view (load balancer -> VM, VM -> disk, private endpoint -> service).
                from app.netmap.azure_links import sync_azure_links
                sync_azure_links(account, secret)

                from app.providers.azure.details import sync_azure_details
                sync_azure_details(account, secret)

                # Additive metric auto-enable — mirrors AWS's discovery/
                # runner.py reconciliation. Azure has no Tagging-API-style
                # limitation: these counts come straight from real ARM SDK
                # list calls, so nothing here depends on the resources
                # being tagged.
                from app.api.metric_catalog import enable_metrics_for_services
                detected = detected_service_keys(counts)
                result = enable_metrics_for_services(account["id"], detected, provider="azure", source="discovered")
                if result["added"]:
                    import logging
                    logging.getLogger(__name__).info(
                        f"Azure: auto-enabled {result['added']} metric(s) for "
                        f"{account['account_name']} across services={result['services']}"
                    )
            except Exception as e:
                import logging
                logging.getLogger(__name__).error(
                    f"Azure discovery failed for {account['account_name']}: {e}"
                )

    def get_metric_catalog(self) -> dict:
        from app.providers.azure.metric_catalog_data import CURATED

        return CURATED
