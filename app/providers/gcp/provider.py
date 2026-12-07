# app/providers/gcp/provider.py
"""
GCPProvider — CloudProvider implementation for GCP, backed by a real
Service Account key (JSON) and google-cloud-* / google-api-python-client.
No stubs: validate_credentials really calls the Cloud Resource Manager API,
discover_resources really enumerates resources, get_console_url builds a
real Cloud Console deep link.
"""
from app.providers.base import CloudProvider


class GCPProvider(CloudProvider):
    name = "gcp"

    def validate_credentials(self, account: dict) -> dict:
        import json
        from google.oauth2 import service_account as gcp_service_account
        from google.cloud import resourcemanager_v3
        from app.credentials import load_credential

        project_id = (account.get("project_id") or "").strip()
        sa_key_json = account.get("service_account_key") or load_credential(account.get("id"))

        if not (project_id and sa_key_json):
            raise ValueError("project_id and service_account_key (JSON) are required")

        try:
            info = json.loads(sa_key_json)
        except json.JSONDecodeError as e:
            raise ValueError(f"service_account_key is not valid JSON: {e}")

        creds = gcp_service_account.Credentials.from_service_account_info(
            info, scopes=["https://www.googleapis.com/auth/cloud-platform.read-only"]
        )
        client = resourcemanager_v3.ProjectsClient(credentials=creds)
        project = client.get_project(name=f"projects/{project_id}")
        return {
            "status": "success",
            "project_display_name": project.display_name,
            "project_state": str(project.state),
        }

    def get_console_url(self, account: dict, resource_id: str, region: str,
                         service: str | None = None,
                         resource_name: str | None = None,
                         ecs_service_name: str | None = None,
                         requested_by: str | None = None) -> str:
        # requested_by unused: this provider deep-links straight into
        # its own cloud portal, which already requires the operator to
        # sign in with their own Google identity -- no shared/
        # impersonated identity to attribute here (AWS's console link
        # doesn't mint one either any more, see app/aws/federation.py,
        # but still records requested_by in its own audit log).
        project_id = account.get("project_id") or ""
        service = (service or "").lower()
        name = resource_name or (resource_id or "").split("/")[-1]

        if service == "compute_instance":
            zone = region or ""
            return (f"https://console.cloud.google.com/compute/instancesDetail/"
                    f"zones/{zone}/instances/{name}?project={project_id}")
        if service == "gcs_bucket":
            return f"https://console.cloud.google.com/storage/browser/{name}?project={project_id}"
        if service == "cloudsql_instance":
            return f"https://console.cloud.google.com/sql/instances/{name}/overview?project={project_id}"
        if service == "gke_cluster":
            return (f"https://console.cloud.google.com/kubernetes/clusters/details/"
                    f"{region}/{name}/details?project={project_id}")
        if service == "cloudfunctions_function":
            return (f"https://console.cloud.google.com/functions/details/"
                    f"{region}/{name}?project={project_id}")
        if service == "pubsub_topic":
            return f"https://console.cloud.google.com/cloudpubsub/topic/detail/{name}?project={project_id}"
        if service == "pubsub_subscription":
            return f"https://console.cloud.google.com/cloudpubsub/subscription/detail/{name}?project={project_id}"
        if service == "cloud_run_service":
            return (f"https://console.cloud.google.com/run/detail/"
                    f"{region}/{name}/metrics?project={project_id}")
        if service == "redis_instance":
            return (f"https://console.cloud.google.com/memorystore/redis/locations/"
                    f"{region}/instances/{name}/details/overview?project={project_id}")
        if service == "spanner_instance":
            return f"https://console.cloud.google.com/spanner/instances/{name}/details/databases?project={project_id}"
        if service == "gce_persistent_disk":
            zone = region or ""
            return (f"https://console.cloud.google.com/compute/disksDetail/"
                    f"zones/{zone}/disks/{name}?project={project_id}")
        if service == "bigquery_project":
            # This catalog entry is project-scoped by design (BigQuery
            # datasets/tables aren't tracked as individual `resources` rows)
            # -- the BigQuery console itself, not a guess at a specific table.
            return f"https://console.cloud.google.com/bigquery?project={project_id}"

        # Real deep links deliberately NOT attempted here -- constructing
        # one would require data this call site doesn't have (GKE node
        # pools need their parent cluster name) or the URL genuinely
        # varies by a sub-type this app doesn't track (Cloud Load
        # Balancing differs for HTTP(S)/TCP/internal; Cloud NAT is a
        # sub-resource of an untracked Cloud Router; Firestore's default
        # database name isn't reliably URL-safe across all modes). A
        # service-LIST page is still a real improvement over the fully
        # generic project dashboard below, without pretending precision
        # this doesn't have -- see this project's "do not fake support"
        # principle (app/providers/base.py's module docstring).
        if service == "gke_node":
            return f"https://console.cloud.google.com/kubernetes/list/overview?project={project_id}"
        if service == "cloud_lb":
            return f"https://console.cloud.google.com/net-services/loadbalancing/list/loadBalancers?project={project_id}"
        if service == "nat_gateway":
            return f"https://console.cloud.google.com/net-services/nat/list?project={project_id}"
        if service == "firestore_database":
            return f"https://console.cloud.google.com/firestore/databases?project={project_id}"
        if service == "gce_firewall_rule":
            # Added for the CSPM "firewall open to world" finding
            # (app/collector/cspm.py) -- firewall rules aren't a
            # `resources`-tracked type, but the console has a real
            # per-rule details page keyed by name+project, same shape
            # as every other branch above.
            return f"https://console.cloud.google.com/networking/firewalls/details/{name}?project={project_id}"

        return f"https://console.cloud.google.com/home/dashboard?project={project_id}"

    def discover_resources(self) -> None:
        from app.db import get_connection
        from app.credentials import load_credential
        from app.providers.gcp.discovery import discover_account_resources, detected_service_keys

        conn = get_connection()
        cursor = conn.cursor(dictionary=True)
        try:
            cursor.execute("""
                SELECT id, account_name, account_id, project_id,
                       service_account_email, default_region
                FROM aws_accounts
                WHERE status = 'active' AND provider = 'gcp'
            """)
            accounts = cursor.fetchall()
        finally:
            cursor.close()
            conn.close()

        for account in accounts:
            try:
                sa_key_json = load_credential(account["id"])
                if not sa_key_json:
                    continue
                counts = discover_account_resources(account, sa_key_json)

                from app.api.metric_catalog import enable_metrics_for_services
                detected = detected_service_keys(counts)
                result = enable_metrics_for_services(account["id"], detected, provider="gcp", source="discovered")
                if result["added"]:
                    import logging
                    logging.getLogger(__name__).info(
                        f"GCP: auto-enabled {result['added']} metric(s) for "
                        f"{account['account_name']} across services={result['services']}"
                    )
            except Exception as e:
                import logging
                logging.getLogger(__name__).error(
                    f"GCP discovery failed for {account['account_name']}: {e}"
                )

    def get_metric_catalog(self) -> dict:
        from app.providers.gcp.metric_catalog_data import CURATED

        return CURATED
