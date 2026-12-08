# Azure onboarding: readiness runbook

## 1. One-time, per server (dev, then prod)
```
cd /opt/monitoring-hub/app
/opt/monitoring-hub/venv/bin/python3 migrate.py apply --all-pending
/opt/monitoring-hub/venv/bin/python3 scripts/seed_multicloud_metric_catalog.py   # NOT run by setup.sh / update.sh
cd frontend && npm install --silent && npm run build && cd ..
sudo systemctl restart monitoring-hub
```
Re-run the seed after every pull that touches `app/providers/*/metric_catalog_data.py`.
The seed now also removes legacy Azure directory rows keyed `microsoft` that no account has selected.

## 2. Azure side (per subscription)
Create an app registration / service principal, then assign on the subscription:
- **Reader** (discovery, Resource Graph)
- **Monitoring Reader** (metric definitions and metric values)
- **Cost Management Reader** (only if Azure cost is wanted)

`Microsoft.Insights` must be *Registered* in the subscription (Subscriptions > Resource providers).

## 3. Onboard
Accounts > Add > Azure > Test Connection. Any "Warning:" text lists a missing catalog seed, an unregistered provider,
or missing Monitoring Reader. Resolve warnings before saving.

## 4. Verify (live)
```
/opt/monitoring-hub/venv/bin/python3 scripts/azure_readiness_check.py
```
Checks catalog seed, directory keys, provider registration, stale rows, every catalog metric name against Azure Monitor's
metric definitions for one real resource per service, and regional endpoint resolution. Exit 1 = not ready.
Then: `journalctl -u monitoring-hub --since "20 min ago" | grep -i -E "azure|multicloud"` (expect a
`[multicloud:azure:discovery] cycle complete` line within 15 min; tune with `AZURE_DISCOVERY_INTERVAL_SECONDS`, min 300).

## 5. Known limits
- `HealthCheckStatus` shares one default line with AWS Route53 ((1,1,'<'); Azure reports 0-100), so it only fires near 0%.
- Azure `Network In/Out Total` has no anomaly floor (the floor table is a pinned agreement); idle VMs may be noisy.
- Front Door / CDN profiles use the per-resource ARM metrics API (global resources have no regional endpoint).
- Azure cost and CSPM have not been verified against a live subscription.

## Cost setup (Azure), do once per subscription

Optional, but it is what fills the Azure side of the Cloud Cost page. Reading costs is free.

1. Give the CloudOps service principal the Cost Management Reader role (replace the ids):
```
az role assignment create --assignee APP_CLIENT_ID --role "Cost Management Reader" --scope /subscriptions/SUBSCRIPTION_ID
```
2. On prod turn billed cost on (idempotent, keeps a `.env` backup; says "no restart needed" if it was already on):
```
cd /opt/monitoring-hub/app
/opt/monitoring-hub/venv/bin/python3 scripts/enable_multicloud_env.py
sudo systemctl restart monitoring-hub
```
   The first refresh then runs by itself within about 30 minutes of the account being onboarded; no clicking needed.
3. Check: `python3 scripts/cloud_stack_check.py` section [8] shows the account's status after the first refresh (open the
   Cloud Cost page as an administrator and refresh). `permission_missing` means step 1. A subscription billed in a
   local currency without USD columns is refused with a message. 0 rows with status ok next to a non-zero "Not shown"
   total means Microsoft's meter name differs: set `AZURE_CLOUDOPS_METER_REGEX` to the meter shown there.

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
