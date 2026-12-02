# app/providers/azure/provider.py
"""
AzureProvider — CloudProvider implementation for Azure, backed by a real
Service Principal (tenant_id/client_id/client_secret/subscription_id) and
the azure-mgmt-* SDKs. No stubs: validate_credentials really calls ARM,
discover_resources really enumerates resources, get_console_url builds a
real Azure Portal deep link.
"""
from app.providers.base import CloudProvider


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
                first = next(iter(rm.resources.list()), None)
                if first is None:
                    warnings.append("The subscription has no resources yet, so metric access (Monitoring Reader) could not be verified.")
                else:
                    list(MonitorManagementClient(cred, sub).metric_definitions.list(first.id))
            except Exception as e:
                warnings.append("Metric definitions could not be read; assign the 'Monitoring Reader' role to the service "
                                f"principal on the subscription. Detail: {e}")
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
                       client_id, default_region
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
