# GCP onboarding: readiness runbook

Nothing in this runbook has been run against a live GCP project from the build environment. Everything marked
"verify" is what `scripts/gcp_readiness_check.py` checks against the real API on the server that has the account.

## 1. One-time, per server (dev, then prod)
```
cd /opt/monitoring-hub/app
/opt/monitoring-hub/venv/bin/python3 migrate.py apply --all-pending
/opt/monitoring-hub/venv/bin/python3 scripts/seed_multicloud_metric_catalog.py   # NOT run by setup.sh / update.sh
cd frontend && npm install --silent && npm run build && cd ..
sudo systemctl restart monitoring-hub
```
Re-run the seed after every pull that touches `app/providers/*/metric_catalog_data.py`. The seed also removes curated
GCP catalogue rows that are no longer in the code (including a metric that moved to another namespace), unless an
account has selected them; those are listed as warnings and must be deselected first.

## 2. GCP side (per project)

Run these in Cloud Shell or any machine with `gcloud` and Owner on the project (replace `PROJECT_ID`).

Enable the APIs:
```
gcloud services enable monitoring.googleapis.com cloudresourcemanager.googleapis.com compute.googleapis.com \
    cloudasset.googleapis.com serviceusage.googleapis.com --project PROJECT_ID
```
Also enable the API of every service the project actually uses (for example `sqladmin.googleapis.com`,
`run.googleapis.com`, `pubsub.googleapis.com`, `container.googleapis.com`, `redis.googleapis.com`,
`spanner.googleapis.com`, `firestore.googleapis.com`, `cloudfunctions.googleapis.com`, `bigquery.googleapis.com`);
a service whose API is off simply reports no resources.

Create the service account and key (read-only):
```
gcloud iam service-accounts create cloudops-monitor --display-name "CloudOps monitoring (read-only)" --project PROJECT_ID
SA=cloudops-monitor@PROJECT_ID.iam.gserviceaccount.com
for ROLE in roles/viewer roles/monitoring.viewer roles/cloudasset.viewer; do
  gcloud projects add-iam-policy-binding PROJECT_ID --member "serviceAccount:$SA" --role "$ROLE"
done
gcloud iam service-accounts keys create cloudops-monitor-key.json --iam-account "$SA"
```
- `roles/viewer`: discovery of every service, project validation, Service Usage checks.
- `roles/monitoring.viewer`: metric values and metric descriptors.
- `roles/cloudasset.viewer`: detection of services that have no dedicated discoverer.
- Cost (only if GCP cost is wanted): see `docs/CLOUD_COST_AZURE_GCP.md` (`roles/bigquery.jobUser` plus
  `roles/bigquery.dataViewer` on the billing-export dataset). Cost has not been verified against a live account.

Keep the key file private; paste its JSON into the onboarding form and delete the local copy.

## 3. Onboard
Accounts > Add > GCP > Test Connection. Any "Warning:" text lists what will stop data from flowing: an empty or partial
metric catalogue (run the seed), a required API that is not enabled (the message gives the `gcloud services enable`
command), a missing Monitoring Viewer or Cloud Asset Viewer grant. Resolve the warnings before saving. Saving runs the
first discovery and enables the default metrics for the services found.

## 4. Verify (live)
```
/opt/monitoring-hub/venv/bin/python3 scripts/gcp_readiness_check.py
```
- With no GCP account it checks the catalogue against the code only (stale / missing rows, directory keys, shared metric
  types) and says so; this is all dev can do.
- With an account it also checks: required APIs, permissions, **every curated metric type against Cloud Monitoring**
  (`metricDescriptors.get`) and that its unit is the one the collector converts from (0-1 fractions are multiplied by
  100, Cloud Functions nanoseconds are converted to ms, Memorystore CPU-seconds are taken as a rate), the monitored
  resource labels the resolvers match on, stale rows, duplicate Asset Inventory rows, and that recurring discovery is
  refreshing `last_seen_at`.
- Exit 1 = not ready. A metric Google does not publish is a FAIL only if it is a default metric.

Then: `journalctl -u monitoring-hub --since "20 min ago" | grep -i -E "gcp|multicloud"`. Expect a
`[multicloud:gcp:discovery] cycle complete` line within 15 minutes (tune with `GCP_DISCOVERY_INTERVAL_SECONDS`, minimum
300) and `[multicloud:gcp:...]` collection lines per tier.

## 5. What runs, and how often
| Tier | Interval | GCP metrics |
|---|---|---|
| critical | 2 min | Cloud SQL `up` |
| standard | 5 min | core metrics, Pub/Sub backlog and age, NAT allocation failures, Redis memory ratio |
| low | 15 min | disk / replication, GKE limits, load balancer latency, Spanner CPU / latency, NAT drops |
| extended | 60 min | the rest of the extended services |

Resource discovery runs every 15 minutes; the collector skips resources not re-seen for 48 hours.

### Metrics API volume and cost
`ListTimeSeries` is billed per time series returned (the first 1,000,000 series per billing account per month are free,
as stated in `app/providers/gcp/severity_tiers.py` from Google's 2025 pricing; confirm the current price on your
billing page). One call returns every resource of a metric type, so volume is roughly
`enabled metrics x resources of that type x polls per month`. Example: 10 metrics on 20 resources polled every 5 minutes
is `10 x 20 x 8,640 = 1.7 million` series a month, over the free tier. The script prints how many metrics are enabled;
trim non-essential metrics in the account's metric settings if the estimate is high. Per-project API rate limits are
not an issue at these volumes, but Cloud Asset `ListAssets` and the per-service list calls have per-minute quotas, which
is why discovery has a 300 s floor.

## 6. Known limits
- **Not verified live**: everything above was checked against Google's documentation and unit tests only. Run the script.
- **Unresolved series**: GKE nodes, persistent disks and three BigQuery project-level metrics (`query/count`,
  `query/execution_times`, `slots/allocated_for_project`) cannot be attributed to a single resource row, so they are
  not collected (BigQuery ones are skipped before the paid API call).
- **Percent metrics are scaled by 100** in the collector; history stored before that change (none on a fresh install)
  would still be 0-1.
- **Deleted resources**: they stop receiving metrics after 48 hours but stay in resource lists until the account is
  re-synced; AWS has an additional "resource gone" sweep that GCP does not.
- **NAT gateways** are found by their dedicated discoverer, not by the onboarding preview (no Asset Inventory type).
- **Cloud Storage** size metrics are published once a day by Google, yet are polled every 15 minutes (tracked in the
  polling audit as a known open item).
- **Cost and CSPM** (two GCP checks) have not been verified against a live project.
- **Firestore** and **Cloud SQL** resource labels (`database_id`) come from Google's resource reference; the script's
  step 5 confirms them live.

## Cost setup (GCP), do once per billing account

Optional, but it is what fills the GCP side of the Cloud Cost page. Billing export is not retroactive, so switch it on
as early as possible.

1. Console > Billing > Billing export > BigQuery export > **Standard usage cost** > Edit settings: pick a project and
   a dataset (for example `billing_export`), Save. The table is created by Google within a few hours and is named
   `PROJECT.billing_export.gcp_billing_export_v1_XXXXXX_XXXXXX_XXXXXX`.
2. Let the CloudOps service account run queries and read that dataset (replace the names):
```
gcloud projects add-iam-policy-binding PROJECT_ID --member "serviceAccount:$SA" --role roles/bigquery.jobUser
bq add-iam-policy-binding --member "serviceAccount:$SA" --role roles/bigquery.dataViewer EXPORT_PROJECT:billing_export
```
3. On prod, set the env keys (idempotent, keeps a timestamped `.env` backup, never prints secrets) and restart:
```
cd /opt/monitoring-hub/app
/opt/monitoring-hub/venv/bin/python3 scripts/enable_multicloud_env.py \
    --gcp-billing-table EXPORT_PROJECT.billing_export.gcp_billing_export_v1_XXXXXX_XXXXXX_XXXXXX
sudo systemctl restart monitoring-hub
```
   The first refresh then runs by itself within about 30 minutes of the account being onboarded; no clicking needed.
4. Check: `python3 scripts/cloud_stack_check.py` section [8] shows the table and, after the first refresh (open the
   Cloud Cost page as an administrator and refresh), the account's status. `permission_missing` means step 2;
   `not_configured` means step 3; 0 rows with status ok means the SKU pattern does not match, so set
   `GCP_CLOUDOPS_SKU_REGEX` to the SKU shown in the page's "Not shown" breakdown.

## Before you onboard: stack check

Run once per server (dev or prod). It makes no call to Azure or Google and writes nothing:

```bash
cd /opt/monitoring-hub/app
/opt/monitoring-hub/venv/bin/python3 scripts/cloud_stack_check.py
```

It checks that the Azure/GCP SDKs import, that the credential-encryption key works (and is backed up), that the
database has every column and the `azure`/`gcp` enum values, that all migrations are applied, that the metric catalogue
is seeded, that the built frontend and API contain the onboarding calls, and, once an account exists, that its stored
secret decrypts and that every enabled metric has a threshold row. Fix every FAIL before onboarding.
