# app/threshold_defaults.py
"""
Shared default alert-threshold values, keyed by CloudWatch metric_name.

Single source of truth used by both:
  - app/api/settings.py        (POST /api/settings/thresholds/seed)
  - app/api/metric_catalog.py  (auto-sync when Metrics to Monitor selection changes)

so the two can never drift apart. Each value is a (warning, critical, comparison)
tuple. comparison is one of ">", "<", ">=" and is evaluated against the metric's
current value: ">" and ">=" mean "alert when value is at/above this number"
(the common case — utilization, error counts, latency); "<" means "alert when
value drops below this number" (balances, credits, free space, healthy-host
counts, and other "lower is worse" metrics).

Values here are sane, conservative starting points intended to be edited per
account/resource in Settings -> Metric Thresholds once real traffic levels are
known -- they intentionally err toward not over-firing on day one.
"""

# metric_name -> (warning_value, critical_value, comparison)
DEFAULT_THRESHOLDS = {
    '4XXError': (1, 5, '>'),
    '4xxErrorRate': (5, 15, '>'),
    '4xxErrors': (1, 5, '>'),
    '5XXError': (1, 5, '>'),
    '5xxErrorRate': (1, 5, '>'),
    '5xxErrors': (1, 5, '>'),
    'ActiveConnectionCount': (1000000, 5000000, '>'),
    'ActiveFlowCount': (1000000, 5000000, '>'),
    'AllRequests': (1000000, 5000000, '>'),
    'AllowedRequests': (1000000, 5000000, '>'),
    'ApproximateAgeOfOldestMessage': (300, 900, '>'),
    'ApproximateNumberOfMessagesNotVisible': (1000, 10000, '>'),
    'ApproximateNumberOfMessagesVisible': (1000, 10000, '>'),
    'BinLogDiskUsage': (1000000, 5000000, '>'),
    # 2026-10-07 (Phase 3 WAF): BlockedRequests was a static (1, 5) -- any 6 blocked requests in a period was CRITICAL, which on
    # an internet-facing ACL is routine scanner noise. Now the placeholder, i.e. ANOMALY-ONLY (see PLACEHOLDER_THRESHOLD):
    # a sustained, confident spike vs this ACL's own baseline, never above WARNING, above the ALERT_MIN_ABSOLUTE floor.
    # db/migrations/084_waf_blocked_requests_anomaly_only.sql moves rows still at the old untouched default.
    'BlockedRequests': (1000000, 5000000, '>'),
    'BlockRatio': (1000000, 5000000, '>'),                # derived %, anomaly-only; floor in ALERT_MIN_ABSOLUTE
    'CaptchaRequests': (1000000, 5000000, '>'),
    'ChallengeRequests': (1000000, 5000000, '>'),
    'RequestsWithValidCaptchaToken': (1000000, 5000000, '>'),
    'RequestsWithValidChallengeToken': (1000000, 5000000, '>'),
    'BucketSizeBytes': (1000000, 5000000, '>'),
    'BufferCacheHitRatio': (80, 50, '<'),
    'BurstBalance': (30, 10, '<'),
    'BurstCreditBalance': (0, 0, '<'),
    'BytesDownloaded': (1000000, 5000000, '>'),
    'BytesIn': (1000000, 5000000, '>'),
    'BytesInFromSource': (1000000, 5000000, '>'),
    'BytesInPerSec': (800000000, 950000000, '>'),
    'BytesOut': (1000000, 5000000, '>'),
    'BytesOutPerSec': (800000000, 950000000, '>'),
    'BytesOutToDestination': (1000000, 5000000, '>'),
    'BytesUploaded': (1000000, 5000000, '>'),
    'CDCLatencySource': (30, 60, '>'),
    'CDCLatencyTarget': (30, 60, '>'),
    'CPUCreditBalance': (50, 10, '<'),
    'CPUCreditUsage': (1000000, 5000000, '>'),
    'CPUUtilization': (70, 90, '>'),
    'CacheHitCount': (1000000, 5000000, '>'),
    'CacheHitRate': (80, 50, '<'),
    'CacheHits': (1000000, 5000000, '>'),
    'CacheMissCount': (1000000, 5000000, '>'),
    'CacheMisses': (1000000, 5000000, '>'),
    'ClientConnections': (1000000, 5000000, '>'),
    'ClusterIndexWritesBlocked': (1, 5, '>'),
    'ClusterStatus.green': (1, 1, '<'),
    'ClusterStatus.red': (1, 1, '>='),
    'ClusterStatus.yellow': (1, 1, '>='),
    'ColdStart': (1000000, 5000000, '>'),
    'ConcurrentExecutions': (1000000, 5000000, '>'),
    'ConditionalCheckFailedRequests': (1, 5, '>'),
    'ConnectionBpsEgress': (800000000, 950000000, '>'),
    'ConnectionBpsIngress': (800000000, 950000000, '>'),
    'ConnectionErrorCount': (1, 5, '>'),
    'ConnectionState': (1, 1, '<'),
    'ConnectionTime': (1000, 3000, '>'),
    'ConsumedReadCapacityUnits': (1000000, 5000000, '>'),
    'ConsumedWriteCapacityUnits': (1000000, 5000000, '>'),
    'Count': (1000000, 5000000, '>'),
    'CountedRequests': (1000000, 5000000, '>'),
    'CpuUser': (70, 90, '>'),
    'CurrConnections': (1000000, 5000000, '>'),
    'DataReadIOBytes': (1000000, 5000000, '>'),
    'DataWriteIOBytes': (1000000, 5000000, '>'),
    'DatabaseConnections': (1000000, 5000000, '>'),
    'DatabaseConnectionsBorrowLatency': (5, 15, '>'),
    'DatabaseMemoryUsagePercentage': (70, 90, '>'),
    'DaysToExpiry': (30, 7, '<'),
    'DeadLetterErrors': (1, 5, '>'),
    'DeliveryErrors': (1, 5, '>'),
    'DeliveryToS3.DataFreshness': (5, 15, '>'),
    'DeliveryToS3.Success': (99, 90, '<'),
    'DiskQueueDepth': (10, 30, '>'),
    'DiskReadBytes': (1000000, 5000000, '>'),
    'DiskWriteBytes': (1000000, 5000000, '>'),
    'Duration': (1000, 3000, '>'),
    'EBSReadBytes': (1000000, 5000000, '>'),
    'EBSReadOps': (1000000, 5000000, '>'),
    'EBSWriteBytes': (1000000, 5000000, '>'),
    'EBSWriteOps': (1000000, 5000000, '>'),
    'ErrorPortAllocation': (1, 5, '>'),
    'Errors': (1, 5, '>'),
    'Evictions': (1, 100, '>'),                       # audit F1: cache evictions mean memory pressure; any is worth a look
    'ExecutionThrottled': (1, 5, '>'),
    'ExecutionTime': (1000, 3000, '>'),
    'ExecutionsFailed': (1, 5, '>'),
    'ExecutionsSucceeded': (1000000, 5000000, '>'),
    'ExecutionsTimedOut': (1, 5, '>'),               # audit F1: a timed-out Step Functions execution is a failure
    'FailedInvocations': (1, 5, '>'),
    'FaultRequestCount': (1, 5, '>'),                 # audit F1: DAX faults are errors
    'FirstByteLatency': (1000, 3000, '>'),
    'FreeStorageSpace': (2147483648, 536870912, '<'),
    'FreeableMemory': (536870912, 209715200, '<'),
    'GetRecords.IteratorAgeMilliseconds': (1000, 3000, '>'),
    'GremlinRequestsPerSec': (800000000, 950000000, '>'),
    'GroupDesiredCapacity': (1000000, 5000000, '>'),
    'GroupInServiceInstances': (1, 0, '<'),
    'GroupMaxSize': (1000000, 5000000, '>'),
    'GroupMinSize': (1000000, 5000000, '>'),
    'GroupPendingInstances': (1000000, 5000000, '>'),
    'GroupTerminatingInstances': (1000000, 5000000, '>'),
    'HTTPCode_ELB_5XX_Count': (1, 5, '>'),
    'HTTPCode_Target_2XX_Count': (1000000, 5000000, '>'),
    'HTTPCode_Target_4XX_Count': (1, 5, '>'),
    'HTTPCode_Target_5XX_Count': (1, 5, '>'),
    'HealthCheckPercentageHealthy': (90, 50, '<'),
    'HealthCheckStatus': (1, 1, '<'),
    'HealthyHostCount': (1, 0, '<'),
    'IncomingBytes': (1000000, 5000000, '>'),
    'IncomingLogEvents': (1000000, 5000000, '>'),
    'IncomingRecords': (1000000, 5000000, '>'),
    'IndexingLatency': (1000, 3000, '>'),
    'IntegrationLatency': (1000, 3000, '>'),
    'Invocations': (1000000, 5000000, '>'),
    'ItemCacheHits': (1000000, 5000000, '>'),
    'ItemCacheMisses': (1000000, 5000000, '>'),
    'IteratorAge': (1000, 3000, '>'),
    'JVMMemoryPressure': (75, 90, '>'),
    'KafkaDataLogsDiskUsed': (75, 90, '>'),
    'Latency': (1000, 3000, '>'),
    'MatchedEvents': (1000000, 5000000, '>'),
    'MemoryUtilization': (70, 90, '>'),
    # EC2 CWAgent's own literal metric name (snake_case, distinct from the
    # PascalCase 'MemoryUtilization' key above used by ECS/other services)
    # -- see apply_add_cwagent_mem_threshold.py.
    'mem_used_percent': (80, 90, '>'),
    # Matches the EC2 chart's own existing threshold indicator for this
    # metric (35.5% shown as healthy in an earlier screenshot) --
    # disk filling up is generally a slower-moving, later-warning signal
    # than memory, so a slightly higher bar is reasonable. See
    # apply_add_cwagent_disk_threshold.py.
    'disk_used_percent': (80, 90, '>'),
    # On-prem network devices and service checks (app/api/onprem.py).
    'net_unreachable_pct': (50, 90, '>'),
    'net_cpu_percent': (80, 90, '>'),
    'net_mem_used_percent': (80, 90, '>'),
    'net_if_down_pct': (50, 90, '>'),
    'net_temp_c': (75, 85, '>'),
    'net_log_errors': (0, 9, '>'),
    'net_config_changed': (0, 1000000, '>'),      # warning only
    'net_fan_fault_pct': (50, 90, '>'),
    'net_psu_fault_pct': (50, 90, '>'),
    'net_sensor_fault_pct': (50, 90, '>'),
    'net_if_in_util_pct': (80, 95, '>'),
    'net_if_out_util_pct': (80, 95, '>'),
    'net_if_errors_per_min': (10, 100, '>'),
    'check_failed_pct': (50, 90, '>'),
    'check_latency_ms': (1000, 3000, '>'),
    'check_packet_loss_pct': (20, 80, '>'),
    'check_cert_expiring': (40, 90, '>'),
    'MetadataNoToken': (1, 5, '>'),
    'NetworkBytesIn': (1000000, 5000000, '>'),
    'NetworkBytesOut': (1000000, 5000000, '>'),
    'NetworkIn': (1000000, 5000000, '>'),
    'NetworkOut': (1000000, 5000000, '>'),
    'NewConnectionCount': (1000000, 5000000, '>'),
    'NewFlowCount': (1000000, 5000000, '>'),
    'Nodes': (1000000, 5000000, '>'),
    'NumberOfBackupJobsCompleted': (1000000, 5000000, '>'),
    'NumberOfBackupJobsFailed': (1, 5, '>'),
    'NumberOfEmptyReceives': (1000000, 5000000, '>'),
    'NumberOfMessagesDeleted': (1000000, 5000000, '>'),
    'NumberOfMessagesPublished': (1000000, 5000000, '>'),
    'NumberOfMessagesReceived': (1000000, 5000000, '>'),
    'NumberOfMessagesSent': (1000000, 5000000, '>'),
    'NumberOfNotificationsDelivered': (1000000, 5000000, '>'),
    'NumberOfNotificationsFailed': (1, 5, '>'),
    'NumberOfObjects': (1000000, 5000000, '>'),
    'NumberOfRestoreJobsFailed': (1, 5, '>'),
    'OfflinePartitionsCount': (1, 5, '>'),
    'OriginLatency': (1000, 3000, '>'),
    'PacketDropCountBlackhole': (1, 5, '>'),
    'PacketDropCountNoRoute': (1, 5, '>'),
    'PacketsDropCount': (1, 5, '>'),
    'PassedRequests': (1000000, 5000000, '>'),
    'PendingTaskCount': (1000000, 5000000, '>'),
    'PercentIOLimit': (80, 95, '>'),
    'PercentageDiskSpaceUsed': (75, 90, '>'),
    'ProcessedBytes': (1000000, 5000000, '>'),
    'ProcessedBytesIn': (1000000, 5000000, '>'),
    'ProcessedBytesOut': (1000000, 5000000, '>'),
    'PublishSize': (1000000, 5000000, '>'),
    'QueryDuration': (100000, 500000, '>'),
    'ReadIOPS': (800000000, 950000000, '>'),
    'ReadLatency': (5, 15, '>'),
    'ReadProvisionedThroughputExceeded': (1, 5, '>'),   # audit F1: throttled reads are lost reads
    'ReadThrottleEvents': (1, 5, '>'),
    'RejectedConnectionCount': (1, 5, '>'),
    'ReplicaLag': (30, 60, '>'),
    'ReplicationLag': (30, 60, '>'),
    'RequestCount': (1000000, 5000000, '>'),
    'Requests': (1000000, 5000000, '>'),
    'RunningTaskCount': (1000000, 5000000, '>'),
    'SearchLatency': (1000, 3000, '>'),
    'SecondsUntilKeyMaterialExpiration': (5, 15, '>'),
    'SignInSuccesses': (1000000, 5000000, '>'),
    'SignUpSuccesses': (1000000, 5000000, '>'),
    'SparqlRequestsPerSec': (800000000, 950000000, '>'),
    'StatusCheckFailed': (1, 1, '>='),
    'StatusCheckFailed_Instance': (1, 1, '>='),
    'StatusCheckFailed_System': (1, 1, '>='),
    'StorageBytes': (1000000, 5000000, '>'),
    'SuccessfulRequestLatency': (1000, 3000, '>'),
    'SwapUsage': (1000000, 5000000, '>'),
    'SystemErrors': (1, 5, '>'),
    'TCP_Client_Reset_Count': (1000000, 5000000, '>'),
    'TargetConnectionErrorCount': (1, 5, '>'),
    'TargetResponseTime': (5, 15, '>'),
    'ThrottledEvents': (1, 5, '>'),
    'ThrottledRequests': (1, 5, '>'),
    'ThrottledRules': (1, 5, '>'),
    'Throttles': (1, 5, '>'),
    'TotalErrorRate': (1, 5, '>'),
    'TotalRequestLatency': (1000, 3000, '>'),
    'TransactionLogsDiskUsage': (1000000, 5000000, '>'),
    'TunnelDataIn': (1000000, 5000000, '>'),
    'TunnelDataOut': (1000000, 5000000, '>'),
    'TunnelState': (1, 1, '<'),
    'UnHealthyHostCount': (1, 3, '>'),
    'UnderReplicatedPartitions': (1, 5, '>'),
    'UserErrors': (1, 5, '>'),
    'VolumeBytesUsed': (1000000, 5000000, '>'),
    'VolumeConsumedReadWriteOps': (1000000, 5000000, '>'),
    'VolumeIdleTime': (5, 15, '>'),
    'VolumeQueueLength': (10, 30, '>'),
    'VolumeReadBytes': (1000000, 5000000, '>'),
    'VolumeReadOps': (1000000, 5000000, '>'),
    'VolumeThroughputPercentage': (80, 95, '>'),
    'VolumeTotalReadTime': (5, 15, '>'),
    'VolumeTotalWriteTime': (5, 15, '>'),
    'VolumeWriteBytes': (1000000, 5000000, '>'),
    'VolumeWriteOps': (1000000, 5000000, '>'),
    'WLMQueueLength': (10, 30, '>'),
    'WriteIOPS': (800000000, 950000000, '>'),
    'WriteLatency': (5, 15, '>'),
    'WriteProvisionedThroughputExceeded': (1, 5, '>'),  # audit F1: throttled writes are lost writes
    'WriteThrottleEvents': (1, 5, '>'),
    'cluster_failed_node_count': (1, 3, '>'),
    'cluster_node_count': (1000000, 5000000, '>'),
    # Host agent (app/hostagents/catalog.py). Same convention as the rows above: a real starting line where one is universal,
    # the blank placeholder (anomaly-only, see PLACEHOLDER_THRESHOLD) for throughput, which has no universal limit.
    # Load averages are per-run-queue, so the right line depends on the core count; 4 / 8 is conservative for a small
    # (2-4 vCPU) server and is meant to be edited in Settings.
    'host_cpu_percent': (85, 95, '>'),
    'host_load1': (4, 8, '>'),
    'host_load5': (4, 8, '>'),
    'host_load15': (4, 8, '>'),
    'host_mem_available_bytes': (524288000, 209715200, '<'),   # 500 MB / 200 MB left
    'host_swap_used_percent': (50, 80, '>'),
    'host_disk_inodes_used_percent': (80, 90, '>'),
    'host_disk_read_bytes_per_s': (1000000, 5000000, '>'),
    'host_disk_write_bytes_per_s': (1000000, 5000000, '>'),
    'host_net_rx_bytes_per_s': (1000000, 5000000, '>'),
    'host_net_tx_bytes_per_s': (1000000, 5000000, '>'),
    'host_proc_count': (600, 1000, '>'),
    'host_uptime_seconds': (300, 60, '<'),                      # a reboot in the last 5 min / last minute

    # ── Azure (2026-12, Azure readiness audit) ──────────────────────────────────────────────────────────────────────
    # Before this block 96 of the 102 curated Azure metrics had NO entry here, so every Azure alert row was seeded
    # with the placeholder (1,000,000 / 5,000,000 / '>') = anomaly-only: an Azure VM at 100% CPU, a SQL database at
    # 99% storage or an Application Gateway with every backend unhealthy would never raise a static alert. AWS has a
    # real line for 140 of its 244 metrics. Same conventions as the AWS entries above: conservative starting points,
    # editable per account in Settings; volume / byte-count metrics are deliberately left WITHOUT a line (they fall
    # to FALLBACK_THRESHOLD = anomaly-only, exactly like AWS NetworkIn/Out). Units are the STORED units (the
    # catalogue's own: Percent, Count, Seconds, MilliSeconds). Keys are the exact catalogue metric names.
    # Compute
    'Percentage CPU': (80, 95, '>'),                              # VM + VM Scale Set
    'VmAvailabilityMetric': (0.99, 0.5, '<'),                     # REST name (display name is 'VM Availability Metric'); 1 = available, 0 = unavailable (Average over the window)
    'CPU Credits Remaining': (20, 5, '<'),                        # B-series burst credits
    'OS Disk Queue Depth': (10, 30, '>'),                         # same line as AWS VolumeQueueLength
    # Storage
    'Availability': (99, 95, '<'),                                # Storage Account + Key Vault, % successful requests
    'SuccessServerLatency': (500, 2000, '>'),                     # ms
    'SuccessE2ELatency': (1000, 5000, '>'),                       # ms
    # Azure SQL Database
    'cpu_percent': (80, 95, '>'),
    'dtu_consumption_percent': (80, 95, '>'),
    'storage_percent': (80, 90, '>'),
    'connection_failed': (5, 20, '>'),
    'deadlock': (1, 5, '>'),
    # App Service + Functions (Http5xx is shared; same line as AWS 5XXError)
    'Http5xx': (1, 5, '>'),
    'AverageResponseTime': (1, 3, '>'),                           # seconds
    # AKS
    'node_cpu_usage_percentage': (80, 95, '>'),
    'node_memory_working_set_percentage': (80, 90, '>'),
    'node_disk_usage_percentage': (80, 90, '>'),
    'kube_pod_status_phase': (5, 20, '>'),                        # pods in Failed/Pending/Unknown (collector sums these)
    # Cosmos DB
    'NormalizedRUConsumption': (80, 95, '>'),
    'ServerSideLatency': (100, 500, '>'),                         # ms
    # Cache for Redis
    'PercentProcessorTime': (80, 95, '>'),
    'UsedMemoryPercentage': (80, 95, '>'),
    'serverLoad': (70, 90, '>'),
    # Service Bus / Event Hubs (ThrottledRequests already defined above and is shared)
    'ServerErrors': (1, 5, '>'),
    'ActiveMessages': (1000, 10000, '>'),                         # same line as AWS SQS visible messages
    # Load Balancer / Application Gateway
    'VipAvailability': (99, 90, '<'),
    'DipAvailability': (99, 90, '<'),
    'UnhealthyHostCount': (1, 3, '>'),                            # Azure spelling; AWS's 'UnHealthyHostCount' differs in case
    # Key Vault / CDN / Data Factory
    'ServiceApiLatency': (500, 2000, '>'),                        # ms
    'SaturationShoebox': (75, 90, '>'),
    'TotalLatency': (1000, 3000, '>'),                            # ms (Front Door / CDN)
    'PipelineFailedRuns': (1, 3, '>'),
    'ActivityFailedRuns': (1, 5, '>'),

    # ── GCP (2026-12, GCP readiness audit) ──────────────────────────────────────────────────────────────────────────
    # Before this block none of the 84 curated GCP metrics had an entry, so every GCP alert row was seeded with the
    # placeholder (anomaly-only): a Cloud SQL disk at 99% or a Pub/Sub subscription with a day-old backlog would never
    # raise a static alert. Same conventions as Azure above: conservative starting points, editable per account;
    # volume / byte-count metrics (network, disk ops, storage size, request counts, BigQuery, Firestore) are left
    # WITHOUT a line and fall to the anomaly-only fallback. Units are the STORED units: the collector multiplies every
    # catalogue "Percent" metric by 100 (GCP reports 0-1 fractions), converts Cloud Functions ns -> ms, and the
    # catalogue's Seconds / MilliSeconds are used as written. Keys are the exact catalogue metric names (several are
    # shared by two services -- cpu/utilization by Compute Engine + Cloud SQL, request_latencies only by Cloud Run --
    # and mean the same thing in both).
    # Compute Engine / Cloud SQL
    'cpu/utilization': (80, 95, '>'),
    'memory/utilization': (85, 95, '>'),                           # Cloud SQL
    'disk/utilization': (80, 90, '>'),                             # Cloud SQL storage used
    'up': (0.99, 0.5, '<'),                                        # Cloud SQL; 1 = up (Average over the window)
    'mysql/replication/seconds_behind_master': (30, 300, '>'),
    'postgresql/replication/replica_byte_lag': (104857600, 1073741824, '>'),   # 100 MB / 1 GB
    # Cloud Run
    'container/cpu/utilizations': (80, 95, '>'),
    'container/memory/utilizations': (80, 90, '>'),
    'request_latencies': (1000, 5000, '>'),                        # ms
    'container/startup_latencies': (5000, 15000, '>'),             # ms
    # GKE cluster + nodes
    'cpu/limit_utilization': (80, 95, '>'),
    'memory/limit_utilization': (85, 95, '>'),
    'restart_count': (1, 5, '>'),                                  # restarts in the 1-minute window, summed over the cluster
    'cpu/allocatable_utilization': (80, 95, '>'),
    'memory/allocatable_utilization': (85, 95, '>'),
    # Pub/Sub
    'num_undelivered_messages': (1000, 10000, '>'),                # same line as AWS SQS visible messages
    'oldest_unacked_message_age': (300, 900, '>'),                 # seconds; same line as AWS ApproximateAgeOfOldestMessage
    # Cloud Load Balancing
    'total_latencies': (1000, 5000, '>'),                          # ms
    'backend_latencies': (1000, 5000, '>'),                        # ms
    # Memorystore for Redis
    'stats/memory/usage_ratio': (80, 90, '>'),
    'stats/cpu_utilization': (70, 90, '>'),                        # % of one core
    # Cloud Spanner
    'instance/cpu/utilization': (65, 90, '>'),                     # Google's own recommended 65% ceiling for a regional instance
    'api/request_latencies': (1, 5, '>'),                          # seconds
    # Cloud NAT
    'nat_allocation_failed': (1, 10, '>'),
    'dropped_sent_packets_count': (100, 1000, '>'),
}

# PLACEHOLDER thresholds (2026-09-20 alerts audit)
# ------------------------------------------------
# (1,000,000 / 5,000,000 / '>') is not a health limit, it is a stand-in used
# for ~90 volume/throughput/capacity metrics (BucketSizeBytes, NumberOfObjects,
# NetworkIn/Out, Invocations, RequestCount, ...) AND for FALLBACK_THRESHOLD
# below, i.e. every unknown "directory" metric. Read literally it means "a
# bucket over 5 MB is CRITICAL" and "an instance moving > 5 MB per 5 minutes is
# CRITICAL" -- which is how nearly every S3 bucket in production went red.
# Volume is not failure. A row still carrying exactly this triple was never
# deliberately configured by a human, so alert_evaluator.py treats it as
# ANOMALY-ONLY: it may alert only when the resource has a confident baseline
# and is sustainedly far outside its OWN normal range, never above WARNING,
# and never on cold start. The moment someone edits either number in
# Settings the row stops matching and becomes an ordinary static threshold.
# ALERT SIZE FLOOR (2026-09-30). A reading is only worth an alert if it is also big in ABSOLUTE terms.
# Anomaly-only and adaptive lines are built from each resource's own baseline, so for a near-idle resource
# they are near-zero numbers: 57 operations in 5 minutes (0.2 per second) raised an EBS WARNING against a
# "threshold" of 26; 19.5 KB/minute on a jump server raised a Network Out WARNING against 18.4 KB; two
# blocked WAF requests raised one against a static 1. The floor applies in EVERY threshold mode (static,
# adaptive, anomaly-only) to metrics compared with ">" / ">=": a reading at or below it is never a breach.
# Severity still comes from the configured lines, and the threshold SHOWN on an alert is lifted to the floor.
# Units are the STORED units:
#   EBS volume ops / bytes   Sum over one 5-minute period       (1,000 ops ~ 3.3 IOPS; 50 MB ~ 170 KB/s)
#   EC2 network in / out     Average bytes per MINUTE            (1 MB/min ~ 17 KB/s)
#   WAF blocked requests     requests per collection period
#   ALB target 4xx count     requests per collection period (5 min)
# Busy resources are unaffected (their own lines are far above the floor). Adjust here.
ALERT_MIN_ABSOLUTE = {
    "volumereadops": 1000.0,
    "volumewriteops": 1000.0,
    "volumereadbytes": 50_000_000.0,
    "volumewritebytes": 50_000_000.0,
    "networkin": 1_000_000.0,
    "networkout": 1_000_000.0,
    "blockedrequests": 10.0,
    # AWS WAF (Phase 3, 2026-10-07). Units: requests per 1-MINUTE point (the WAF fast path stores Period=60 sums); blockratio
    # is a percentage (the collector also refuses to emit a ratio below WAF_RATIO_MIN_REQUESTS requests in the minute).
    # Allowed: 100/min is ~1.7 req/s -- below that an ACL is effectively idle and "3x normal" means nothing.
    "allowedrequests": 100.0,
    "countedrequests": 10.0,
    "captcharequests": 10.0,
    "challengerequests": 10.0,
    "blockratio": 25.0,
    # ALB target 4xx (client error) count. PROD 2026-10-03, 7 days, value at trigger time: of 356 alerts
    # 207 fired at <=5 requests and 49 more at 6-10 (72% at or below 10; alert 9160 fired at 3 requests
    # against a dynamic line of 1.77). A handful of client errors per 5 minutes is background noise on
    # any public endpoint. Deliberately NOT applied to 5xx counts: a server error is worth an alert at
    # any volume.
    "httpcode_target_4xx_count": 10.0,
}


def alert_floor(metric_name):
    """Smallest absolute value at which this stored metric may raise an alert (0 = no floor)."""
    return ALERT_MIN_ABSOLUTE.get((metric_name or "").lower(), 0.0)


PLACEHOLDER_THRESHOLD = (1000000.0, 5000000.0, ">")


def is_placeholder_threshold(warning, critical, comparison):
    try:
        return (float(warning), float(critical), comparison) == PLACEHOLDER_THRESHOLD
    except (TypeError, ValueError):
        return False


# CAPACITY-PERCENT metrics (disk/memory *used* %) must never run in dynamic mode.
# Found live in prod 2026-09-29: the tuner switched account 10's
# disk_used_percent row to dynamic because ONE instance (i-0424...,
# ~83% full) sat above the 80 static line, and that account-wide flip
# then made every other disk flap: a slowly growing disk trails its own
# hour-of-day baseline, and a bucket with stddev ~0.002 gives a band only
# ~0.004 wide, so a healthy 65.2% disk "breached" a 65.04% line, resolved
# a few cycles later, and re-alerted, ~65 times in 4 days per instance.
# For these metrics the absolute level IS the signal (a disk at 65% is
# fine and at 83% is not, whatever its history says), so they alert on
# the static line only.
CAPACITY_PERCENT_METRICS = ("mem_used_percent", "disk_used_percent")


def is_capacity_percent_metric(metric_name):
    """True for mem_used_percent, disk_used_percent and the per-mount
    disk_used_percent__<slug> variants (app/collector/disk_mounts.py)."""
    name = (metric_name or "").lower()
    return any(name == base or name.startswith(base + "__")
               for base in CAPACITY_PERCENT_METRICS)


# Audit A5 (2026-10-03): the auto-tuner switched availability / absolute-limit
# metrics to a learned band because they "typically run" at a bad value --
# HealthyHostCount on a target group that has had zero healthy hosts for days
# was reclassified as normal, and the alert then kept showing the old static
# line. For these metrics the bad value IS the incident, whatever the history
# says: they alert on the static line only (same treatment as the capacity
# percent metrics above). Matched on the lower-cased DB or catalog name by
# prefix, so StatusCheckFailed_System, healthyhosts_describe, etc. all hit.
STATIC_ONLY_METRIC_PREFIXES = (
    "healthyhost", "unhealthyhost", "healthcheckpercentagehealthy",
    "statuscheckfailed",
    "daystoexpiry",
    "numberofbackupjobsfailed", "numberofrestorejobsfailed",
    "numberofnotificationsfailed",
    "errorportallocation",
    "freestorage",
    # Audit A6 (2026-10-19) -- cert-expiry alerts were still tagged "Auto-tuning / likely noise" in the UI
    # (the flapping query only excluded disk/mem), and the A5 list above covered little of the catalog.
    # Same rule for every cloud: the absolute value IS the signal.
    #   expiry / countdown (a countdown has a huge baseline stddev, so it always LOOKS like noise):
    "secondsuntil",                                    # KMS SecondsUntilKeyMaterialExpiration
    #   state / health / availability (0 or "red" is the incident, not a new normal):
    "healthcheckstatus",                               # Route53, Azure App Service
    "clusterstatus",                                   # OpenSearch ClusterStatus.green/yellow/red
    "tunnelstate", "connectionstate",                  # VPN tunnel, Direct Connect
    "groupinserviceinstances",                         # Auto Scaling group in-service count
    #   capacity / credit / saturation meters against a hard ceiling:
    "freeablememory", "burstbalance", "burstcreditbalance",
    "cpucreditbalance", "cpusurpluscreditbalance",
    "percentagediskspaceused", "kafkadatalogsdiskused",
    "databasememoryusagepercentage", "jvmmemorypressure", "memoryutilization",
    "percentiolimit", "volumethroughputpercentage",
    #   failure counters where any non-zero reading is a defect:
    "executionsfailed", "executionstimedout", "failedinvocations",
    "offlinepartitionscount", "underreplicatedpartitions", "clusterindexwritesblocked",
    "cluster_failed_node_count", "deadlettererrors", "deliveryerrors", "deliverytos3.success",
    "pipelinefailedruns", "activityfailedruns",
)

# Exact (lower-cased) names for Azure / GCP metrics whose names are too short or generic to match by prefix
# (e.g. GCP "up", Azure "Availability"). Same rule as above: state / availability, capacity %, saturation.
STATIC_ONLY_METRIC_NAMES = frozenset({
    # Azure
    "vm availability metric", "vmavailabilitymetric", "cpu credits remaining", "availability", "vipavailability", "dipavailability",
    "storage_percent", "dtu_consumption_percent", "normalizedruconsumption", "usedmemorypercentage",
    "node_disk_usage_percentage", "node_memory_working_set_percentage",
    "kube_pod_status_phase", "kube_node_status_condition", "saturationshoebox",
    # GCP
    "uptime", "up", "replication/role",
    "disk/utilization", "memory/utilization", "memory/utilizations",
    "memory/limit_utilization", "memory/allocatable_utilization", "stats/memory/usage_ratio",
    "nat_allocation_failed", "port_usage",
    "container/memory/utilizations",            # Cloud Run memory (renamed from memory/utilizations, kept above)
})


def is_static_only_metric(metric_name):
    """True when a metric must never use a learned/dynamic band: capacity
    percentages (disk/mem used %) plus availability, expiry and absolute-limit
    metrics on every cloud (see STATIC_ONLY_METRIC_PREFIXES / _NAMES)."""
    if is_capacity_percent_metric(metric_name):
        return True
    name = (metric_name or "").lower()
    return name in STATIC_ONLY_METRIC_NAMES or any(name.startswith(prefix) for prefix in STATIC_ONLY_METRIC_PREFIXES)


# Used when a metric_name has no explicit entry above (e.g. a "directory"
# metric discovered live via ListMetrics that isn't in the curated catalog).
FALLBACK_THRESHOLD = (1000000, 5000000, ">")

# metric_catalog.service ("alb", "nlb") is the correct catalog/display value
# for those two ALB/NLB metric_catalog entries -- this map is NOT about
# changing that. It exists because app/collector/discovery/runner.py stores
# ALL Elastic Load Balancing v2 resources (both ALB and NLB; this codebase
# doesn't distinguish them at discovery time) under resources.resource_type
# = "elb" uniformly, while thresholds.resource_type needs to match THAT
# value for app/collector/alert_evaluator.py's scheduled JOIN
# (`t.resource_type = r.resource_type`) to ever succeed -- it has no
# service-name fallback, unlike check_and_write_alerts()'s own separate
# LOCAL_RESOURCE_TYPE map for the same translation.
#
# Lives HERE, not duplicated in settings.py/metric_catalog.py separately,
# for the exact reason this module's own docstring already states above:
# so the various places that write thresholds.resource_type can never
# drift apart. Originally fixed only in app/api/settings.py
# (apply_fix_alb_nlb_threshold_resource_type.py) -- that missed
# app/api/metric_catalog.py's OWN separate INSERT INTO thresholds in
# _sync_thresholds_for_selection(), which onboarding auto-detect, "Apply
# Default Template", and every Settings -> Metrics to Monitor checkbox
# change all funnel through. Moved here and both call sites updated to
# use it, closing that gap for good. See
# apply_fix_threshold_resource_type_everywhere.py.
THRESHOLD_RESOURCE_TYPE_ALIASES = {"alb": "elb", "nlb": "elb"}


def normalize_threshold_resource_type(value):
    return THRESHOLD_RESOURCE_TYPE_ALIASES.get(value, value)


# Same drift risk as THRESHOLD_RESOURCE_TYPE_ALIASES above, one layer
# earlier: mapping a `resources` row to the metric_catalog.service key
# it should be counted/grouped under for "is this service actually
# present on this account" purposes. `resource_type` alone can't do
# this for ELB -- discovery (runner.py's _discover_elb) stores every
# load balancer under the single generic resource_type 'elb', but
# metric_catalog_data.py has SEPARATE 'alb'/'nlb' entries (ALB and NLB
# have different CloudWatch namespaces/metrics) -- only the resource_id
# (ARN) can tell them apart.
#
# Added here, not duplicated a third time, because that's exactly how
# ALB/NLB ended up invisible on the Services page (ServiceList.jsx)
# while working fine on the Metric Selector / Settings -> Metrics to
# Monitor: app/api/metric_catalog.py's present_core_services already
# had this exact elb->alb/nlb split inline; live_resource_counts in
# app/api/live_data.py -- a DIFFERENT resource-count source the
# Services page reads instead -- never did, so it always reported 0
# ALB/NLB resources and the tile got hidden as a zero-resource service,
# even for an account (U4RAD) that has 3 real ALBs. Audited against
# every resource_type discovery actually writes (runner.py's core 8 +
# extended.py's 33 services) vs. every metric_catalog_data.py service
# key: this ELB split is the ONLY one-resource_type-to-many-catalog-
# keys case that exists today for AWS.
def normalize_service_key(resource_type, resource_id=""):
    resource_id = resource_id or ""
    if resource_type == "elb":
        if "loadbalancer/app/" in resource_id:
            return "alb"
        if "loadbalancer/net/" in resource_id:
            return "nlb"
        return resource_type  # Gateway/Classic LB ARNs -- no catalog split for these (yet)
    if resource_type in ("ecs", "ecs_service"):
        return "ecs"
    return resource_type


# Confirmed by reading app/providers/azure/metrics_collector.py and
# app/providers/gcp/metrics_collector.py directly: both write
# metric_catalog.metric_name into `metrics`/`metric_history` completely
# UNCHANGED (Azure: metric.name, the SDK's own echo of the exact
# requested catalog name; GCP: row["metric_name"], the catalog row
# itself) -- no transform, no abbreviation, for either cloud. A simple
# .lower() comparison on both sides always correctly matches for Azure
# and GCP, and for MOST AWS metrics too (app/collector/metrics/runner.py
# happens to use "cpuutilization" for "CPUUtilization", etc.).
#
# But AWS's db_metric_name convention is a genuinely separate,
# hand-picked abbreviation in several cases -- confirmed by comparing
# every entry in runner.py's EC2_METRICS_*/EBS_METRICS/RDS_METRICS/
# ELB_METRICS/LAMBDA_METRICS_* tuples against metric_catalog's official
# name, catalog_name.lower() != db_metric_name for these specific ones:
#   RDS DatabaseConnections -> dbconnections (not "databaseconnections")
#   RDS FreeStorageSpace    -> freestorage   (not "freestoragespace")
#   ELB HTTPCode_Target_5XX_Count -> errors5xx (not the CW name, lowered)
#   ELB TargetResponseTime  -> responselatency (not "targetresponsetime")
#   ELB HealthyHostCount    -> healthyhosts_describe (different SOURCE
#                              entirely -- see apply_fix_alb_healthy_hosts.py;
#                              CloudWatch-based collection for this metric
#                              never worked at all, describe_polling.py's
#                              free DescribeTargetHealth path is the only
#                              real source)
#   ELB UnHealthyHostCount  -> unhealthyhosts_describe (same as above)
# A blind catalog_name.lower() guess is WRONG for exactly these 6 --
# without this override, has_data-style checks would incorrectly treat
# metrics that genuinely have real, actively-collected data as if they
# never produced anything. This map is checked FIRST; anything not
# listed here (which covers the rest of AWS plus all of Azure/GCP)
# correctly falls back to the plain .lower() comparison.
AWS_METRIC_NAME_TO_DB_NAME = {
    ("rds", "DatabaseConnections"): "dbconnections",
    ("rds", "FreeStorageSpace"): "freestorage",
    ("elb", "HTTPCode_Target_5XX_Count"): "errors5xx",
    ("elb", "TargetResponseTime"): "responselatency",
    ("elb", "HealthyHostCount"): "healthyhosts_describe",
    ("elb", "UnHealthyHostCount"): "unhealthyhosts_describe",
}


def resolve_db_metric_name(resource_type, catalog_metric_name):
    """
    The single source of truth for "given a metric_catalog metric_name
    and its resource_type, what string actually appears in
    metrics.metric_name / metric_history.metric_name?" -- checks the
    explicit AWS override table first (for the handful of AWS metrics
    where the internal abbreviation genuinely diverges from a case-fold
    of the official name), falling back to a plain lowercase compare
    for everything else (correct for Azure, GCP, and most of AWS, which
    all write their metric_name consistent with a simple case-fold).
    """
    override = AWS_METRIC_NAME_TO_DB_NAME.get((resource_type, catalog_metric_name))
    if override is not None:
        return override
    return (catalog_metric_name or "").lower()


# ── Count metrics get whole-number learned limits ───────────────────────────────────────────────
# A dynamic / anomaly line is mean + k*stddev, so it came out as 11.31, 4361.91 or 1717.3 even for metrics that are COUNTS
# (requests, operations, errors, connections): "19 / 11.31" is not a number anybody can act on. Rounded the right way the
# behaviour is IDENTICAL for whole-number readings:
#   '>'  : value > 11.31  <=>  value > 11   (floor)       '>=' : value >= 11.31 <=> value >= 12  (ceil)
#   '<'  : value < 11.31  <=>  value < 12   (ceil)         '<=' : value <= 11.31 <=> value <= 11  (floor)
# so the alert fires on exactly the same readings; only the number shown is whole. Fixed (typed) limits are never touched,
# and gauges that are genuinely fractional averages (credit balance, queue length) keep their decimals.
FRACTIONAL_COUNT_METRICS = frozenset({
    "cpucreditbalance", "cpusurpluscreditbalance", "volumequeuelength", "diskqueuedepth", "wlmqueuelength",
})


def is_integer_metric(unit, metric_name=None) -> bool:
    """True for catalogue unit 'Count' (not 'Count/Second', not Bytes / Percent / time), minus the fractional gauges."""
    if str(unit or "").strip().lower() != "count":
        return False
    return str(metric_name or "").lower() not in FRACTIONAL_COUNT_METRICS


def integerize_limit(value, comparison):
    """Whole-number form of a learned limit with identical behaviour for whole-number readings (see above)."""
    if value is None:
        return None
    import math
    v = float(value)
    if comparison in ("<", ">="):
        return float(math.ceil(v - 1e-9))
    return float(math.floor(v + 1e-9))               # '>' and '<='
