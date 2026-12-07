# app/providers/gcp/metric_catalog_data.py
"""
Curated GCP Cloud Monitoring metric catalog, same shape as
app.aws.metric_catalog_data.CURATED. `namespace` here is the Cloud
Monitoring metric-prefix (compute.googleapis.com/..., etc) — see
https://cloud.google.com/monitoring/api/metrics_gcp

Two tiers, mirroring the AWS file:

  CURATED   — services with a hand-enumerated metric list (name, unit,
              statistic, whether it's part of the recommended onboarding
              default, short description). 'core' = already collected by
              this app's resource collectors (Compute Engine, Cloud
              Storage, Cloud SQL, Cloud Run); 'extended' = the next tier
              of commonly-monitored GCP services.

  DIRECTORY — remaining GCP services that publish Cloud Monitoring
              metrics, registered by metric-prefix only. Individual
              metric types are fetched on demand per project via the
              Cloud Monitoring ListMetricDescriptors API ("Discover" in
              the UI) rather than hand-typed here.

Run `python scripts/seed_multicloud_metric_catalog.py` after editing
this file to push changes into the `metric_catalog` table.
"""

# UNITS: a catalogue unit of "Percent" means the STORED value is 0-100. Cloud Monitoring reports utilization / ratio metrics
# as a 0-1 fraction (unit "1" or "10^2.%"), so the collector multiplies every "Percent" metric by 100 before storing it
# (app/providers/gcp/metrics_collector.py::_scale_for). Never mark a metric "Percent" here unless it is such a fraction.
#
# NAMES: metric type = namespace + "/" + metric_name and must be a real Cloud Monitoring metric type (verified against
# https://docs.cloud.google.com/monitoring/api/metrics_gcp_*). scripts/gcp_readiness_check.py re-checks every one of
# them against the live metricDescriptors API.

# service key -> (display name, metric-prefix, category, [ (metric_type_suffix, unit, statistic, is_default, description), ... ])
CURATED = {

    # ── Core (already collected today) ───────────────────────────
    "compute_instance": ("Compute Engine", "compute.googleapis.com/instance", "core", [
        ("cpu/utilization",              "Percent",      "Average", True,  "% CPU used"),
        ("network/received_bytes_count",  "Bytes",        "Total",   True,  "Inbound network traffic"),
        ("network/sent_bytes_count",      "Bytes",        "Total",   True,  "Outbound network traffic"),
        ("disk/read_bytes_count",         "Bytes",        "Total",   False, "Disk read throughput"),
        ("disk/write_bytes_count",        "Bytes",        "Total",   False, "Disk write throughput"),
        ("disk/read_ops_count",           "Count",        "Total",   False, "Disk read IOPS"),
        ("disk/write_ops_count",          "Count",        "Total",   False, "Disk write IOPS"),
        ("uptime",                        "Seconds",      "Total",   True,  "Instance uptime"),
    ]),
    # The namespace is storage.googleapis.com/storage, so total_bytes / object_count / total_byte_seconds are the real
    # types .../storage/total_bytes etc. The other two live in DIFFERENT families (storage.googleapis.com/api/request_count,
    # storage.googleapis.com/network/sent_bytes_count) and cannot be expressed as namespace + name here; the collector maps
    # them through metrics_collector._METRIC_TYPE_OVERRIDES. (Renaming them would also rename the pinned names in
    # tests/test_polling_audit_guards.py.) total_bytes / object_count are reported once per storage class, so they are
    # SUMMED across classes ("Total"), not averaged.
    "gcs_bucket": ("Cloud Storage", "storage.googleapis.com/storage", "core", [
        ("total_bytes",             "Bytes", "Total",   True,  "Total bytes stored (all storage classes)"),
        ("object_count",            "Count", "Total",   True,  "Number of objects (all storage classes)"),
        ("api/request_count",       "Count", "Total",   True,  "Total API requests"),
        ("network/sent_bytes_count", "Bytes", "Total",  False, "Egress traffic served"),
        ("total_byte_seconds",      "Bytes", "Total",   False, "Byte-seconds of storage (billing input)"),
    ]),
    "cloudsql_instance": ("Cloud SQL", "cloudsql.googleapis.com/database", "core", [
        ("cpu/utilization",           "Percent", "Average", True,  "% CPU used"),
        ("memory/utilization",        "Percent", "Average", True,  "% memory used"),
        ("disk/utilization",          "Percent", "Average", True,  "% storage used"),
        ("disk/read_ops_count",       "Count",   "Total",   False, "Disk read IOPS"),
        ("disk/write_ops_count",      "Count",   "Total",   False, "Disk write IOPS"),
        ("network/connections",       "Count",   "Average", True,  "Active connections"),
        ("mysql/replication/seconds_behind_master", "Seconds", "Average", False, "Replica lag (MySQL)"),
        ("postgresql/replication/replica_byte_lag", "Bytes",   "Average", False, "Replica lag (PostgreSQL)"),
        ("up",                        "Count",   "Average", True,  "Instance up/down health signal"),
    ]),
    # request_count / request_latencies are service-level types (run.googleapis.com/request_count); the rest live under
    # run.googleapis.com/container/. They used to share the "/container" namespace, which made request_count
    # "run.googleapis.com/container/request_count" -- not a real metric. instance_count is reported per state
    # (active / idle), so it is summed to the total number of instances.
    "cloud_run_service": ("Cloud Run", "run.googleapis.com", "core", [
        ("container/cpu/utilizations",    "Percent",      "Average", True,  "% CPU used (per container instance)"),
        ("container/memory/utilizations", "Percent",      "Average", True,  "% memory used (per container instance)"),
        ("request_count",                 "Count",        "Total",   True,  "Total requests served"),
        ("request_latencies",             "MilliSeconds", "Average", True,  "Request latency"),
        ("container/instance_count",      "Count",        "Total",   True,  "Container instances (active + idle)"),
        ("container/billable_instance_time", "Seconds",   "Total",   False, "Billable instance-time"),
        ("container/startup_latencies",   "MilliSeconds", "Average", False, "Cold-start latency"),
    ]),

    # ── Extended (common GCP services) ────────────────────────────
    "gke_cluster": ("Google Kubernetes Engine", "kubernetes.io/container", "extended", [
        ("cpu/core_usage_time",              "Seconds", "Total",   True,  "CPU core-seconds consumed per container"),
        ("cpu/limit_utilization",            "Percent", "Average", True,  "% of CPU limit used"),
        ("cpu/request_utilization",          "Percent", "Average", False, "% of CPU request used"),
        ("memory/used_bytes",                "Bytes",   "Average", True,  "Memory used per container"),
        ("memory/limit_utilization",         "Percent", "Average", True,  "% of memory limit used"),
        ("restart_count",                    "Count",   "Total",   True,  "Container restart count"),
        ("uptime",                           "Seconds", "Total",   False, "Container uptime"),
    ]),
    "gke_node": ("GKE Nodes", "kubernetes.io/node", "extended", [
        ("cpu/allocatable_utilization", "Percent", "Average", True,  "% of allocatable CPU used"),
        ("cpu/core_usage_time",         "Seconds", "Total",   False, "CPU core-seconds consumed per node"),
        ("memory/allocatable_utilization", "Percent", "Average", True, "% of allocatable memory used"),
        ("ephemeral_storage/used_bytes", "Bytes",  "Average", False, "Ephemeral storage used"),
    ]),
    "cloudfunctions_function": ("Cloud Functions", "cloudfunctions.googleapis.com/function", "extended", [
        ("execution_count",       "Count",        "Total",   True,  "Function invocations"),
        # Cloud Monitoring reports this in NANOseconds; the collector converts to the catalogue's ms (_VALUE_SCALE).
        ("execution_times",       "MilliSeconds", "Average", True,  "Function execution duration"),
        ("active_instances",      "Count",        "Average", False, "Concurrently active instances"),
        ("user_memory_bytes",     "Bytes",        "Average", False, "Memory used by the function"),
        ("network_egress",        "Bytes",        "Total",   False, "Network egress from the function"),
    ]),
    "pubsub_topic": ("Pub/Sub", "pubsub.googleapis.com/topic", "extended", [
        # send_message_operation_count is DEPRECATED by Google; send_request_count (publish requests) replaces it.
        ("send_request_count",           "Count", "Total",   True,  "Publish requests"),
        ("message_sizes",                "Bytes", "Average", False, "Published message size"),
        ("byte_cost",                    "Bytes", "Total",   False, "Billable message bytes"),
    ]),
    "pubsub_subscription": ("Pub/Sub Subscriptions", "pubsub.googleapis.com/subscription", "extended", [
        ("num_undelivered_messages",     "Count",   "Average", True,  "Backlog — undelivered messages"),
        ("oldest_unacked_message_age",   "Seconds", "Average", True,  "Age of oldest unacked message"),
        ("ack_message_count",            "Count",   "Total",   True,  "Messages acknowledged"),
        # pull_ack_message_operation_count is DEPRECATED by Google; pull_ack_request_count replaces it.
        ("pull_ack_request_count",       "Count",   "Total",   False, "Pull-ack requests"),
        ("unacked_bytes_by_region",      "Bytes",   "Average", False, "Backlog bytes"),
    ]),
    "cloud_lb": ("Cloud Load Balancing", "loadbalancing.googleapis.com/https", "extended", [
        ("request_count",              "Count",        "Total",   True,  "Requests handled by the load balancer"),
        ("total_latencies",            "MilliSeconds", "Average", True,  "End-to-end request latency"),
        ("backend_latencies",          "MilliSeconds", "Average", True,  "Backend response latency"),
        ("backend_request_count",      "Count",        "Total",   False, "Requests forwarded to backends"),
    ]),
    "redis_instance": ("Memorystore for Redis", "redis.googleapis.com", "extended", [
        ("stats/memory/usage_ratio",   "Percent", "Average", True,  "% of memory used"),
        # DELTA, unit s{CPU}: CPU-seconds used per second = cores busy. The collector takes its per-second RATE (see
        # _choose_aligner) and the x100 "Percent" scaling then gives % of one core, which is how Memorystore Redis
        # (a single-threaded main loop) is normally read.
        ("stats/cpu_utilization",      "Percent", "Average", True,  "% CPU used (of one core)"),
        ("clients/connected",          "Count",   "Average", True,  "Connected clients"),
        ("stats/cache_hit_ratio",      "Percent", "Average", False, "Cache hit ratio"),
        ("keyspace/avg_ttl",           "Seconds", "Average", False, "Average key TTL"),
        ("replication/role",           "Count",   "Average", False, "Primary/replica role signal"),
    ]),
    "bigquery_project": ("BigQuery", "bigquery.googleapis.com", "extended", [
        ("query/count",                     "Count",        "Total",   True,  "In-flight queries"),
        ("query/execution_times",           "Seconds",      "Average", True,  "Query execution duration"),
        ("storage/stored_bytes",            "Bytes",        "Average", True,  "Bytes stored across datasets"),
        ("slots/allocated_for_project",     "Count",        "Average", False, "Slots allocated (reservations)"),
    ]),
    "spanner_instance": ("Cloud Spanner", "spanner.googleapis.com", "extended", [
        # api/request_count is a GAUGE in requests PER SECOND (unit 1/s); api/request_latencies is reported in seconds.
        ("api/request_count",          "Count/Second", "Total",   True,  "API request rate"),
        ("api/request_latencies",      "Seconds",      "Average", True,  "API request latency"),
        ("instance/cpu/utilization",   "Percent",      "Average", True,  "% CPU used"),
        ("instance/storage/used_bytes", "Bytes",       "Average", False, "Storage used"),
    ]),
    "firestore_database": ("Firestore", "firestore.googleapis.com", "extended", [
        # document/{read,write,delete}_count are the legacy firestore_instance metrics; the *_ops_count types below are the
        # current ones on the firestore.googleapis.com/Database resource (labels: resource_container, location,
        # database_id). Both resource types are grouped on the database_id label by the collector.
        ("document/read_ops_count",   "Count", "Total", True,  "Document reads"),
        ("document/write_ops_count",  "Count", "Total", True,  "Document writes"),
        ("document/delete_ops_count", "Count", "Total", False, "Document deletes"),
        ("network/active_connections", "Count", "Total", False, "Active connections"),
    ]),
    "nat_gateway": ("Cloud NAT", "router.googleapis.com/nat", "extended", [
        ("sent_bytes_count",         "Bytes", "Total",   True,  "Bytes sent through NAT"),
        ("received_bytes_count",     "Bytes", "Total",   True,  "Bytes received through NAT"),
        ("nat_allocation_failed",    "Count", "Total",   True,  "NAT port allocation failures"),
        ("port_usage",               "Count", "Average", False, "Allocated NAT ports in use"),
        ("dropped_sent_packets_count", "Count", "Total", False, "Packets dropped on send"),
    ]),
    "gce_persistent_disk": ("Persistent Disk", "compute.googleapis.com/instance/disk", "extended", [
        ("read_bytes_count",   "Bytes", "Total", True,  "Disk read throughput"),
        ("write_bytes_count",  "Bytes", "Total", True,  "Disk write throughput"),
        ("read_ops_count",     "Count", "Total", False, "Read IOPS"),
        ("write_ops_count",    "Count", "Total", False, "Write IOPS"),
    ]),
}

DIRECTORY = [
    ("Google Kubernetes Engine (control plane)", "kubernetes.io/anthos"),
    # Bug fix: this used to be
    #   ("Cloud CDN", "loadbalancing.googleapis.com/https/backend_request_bytes_count")
    # -- every other DIRECTORY entry is a service-domain PREFIX (fetched
    # on demand via ListMetricDescriptors' starts_with() filter, see
    # app/api/metric_catalog.py::_discover_gcp_metrics), but this one was
    # one single, fully-qualified metric TYPE. starts_with() on a full
    # string still "works" -- it just matches nothing except that exact
    # metric -- so clicking "Cloud CDN" to discover its available metrics
    # silently surfaced only backend_request_bytes_count and hid every
    # other real CDN metric (cache_hit_count, cache_fill_bytes_count,
    # etc). GCP doesn't publish CDN metrics under a separate namespace at
    # all -- they live under the same "loadbalancing.googleapis.com/https"
    # prefix CURATED's cloud_lb entry already owns above, so there is no
    # correct standalone DIRECTORY prefix to put here; removed rather
    # than left pointing at one metric or guessed at without live-API
    # verification. CDN-specific metric names can be added to CURATED's
    # cloud_lb list directly if wanted.
    ("Cloud DNS",              "dns.googleapis.com"),
    ("Cloud Interconnect",     "interconnect.googleapis.com"),
    ("Vertex AI",              "aiplatform.googleapis.com"),
    ("Cloud Tasks",            "cloudtasks.googleapis.com"),
    ("Cloud Composer",         "composer.googleapis.com"),
    ("Filestore",              "file.googleapis.com"),
    ("Dataflow",               "dataflow.googleapis.com"),
    ("Dataproc",               "dataproc.googleapis.com"),
    ("App Engine",             "appengine.googleapis.com"),
    ("Cloud Armor",            "networksecurity.googleapis.com"),
    ("Artifact Registry",      "artifactregistry.googleapis.com"),
    ("Cloud KMS",              "cloudkms.googleapis.com"),
    ("VPC Service Controls",   "vpcaccess.googleapis.com"),
    ("Cloud Trace",            "trace.googleapis.com"),
    ("Secret Manager",         "secretmanager.googleapis.com"),
    ("Cloud Scheduler",        "cloudscheduler.googleapis.com"),
    ("Cloud Bigtable",         "bigtable.googleapis.com"),
    ("Cloud Monitoring uptime checks", "monitoring.googleapis.com/uptime_check"),
]


def directory_service_key(namespace: str) -> str:
    """Service key of a directory (non-curated) GCP namespace, e.g. "dns.googleapis.com/..." -> "dns" and
    "kubernetes.io/..." -> "kubernetes". Single definition shared by the seed script, discovery's namespace maps and
    scripts/gcp_readiness_check.py (it used to be an inline expression in the seed script only)."""
    return namespace.split(".")[0].split("/")[-1].lower().replace(" ", "-")
