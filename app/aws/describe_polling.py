# app/aws/describe_polling.py
"""
Free, zero-CloudWatch-billing status signals via AWS Describe APIs.

DescribeInstanceStatus and DescribeTargetHealth are plain EC2/ELB API calls,
NOT CloudWatch — they cost nothing and return sub-second-fresh state,
compared to CloudWatch's own ~1-5 min publish delay for the equivalent
StatusCheckFailed / HealthyHostCount metrics. This module polls them on its
own fast, free cadence and pushes results straight into VictoriaMetrics via
its Prometheus text-format import endpoint, so the rest of the app (Grafana,
FastAPI reads) can query them exactly like any YACE-scraped series.

This REPLACES the need to CloudWatch-poll EC2 StatusCheckFailed at all —
once this is running, you can disable/unselect that metric in the Metric
Catalog for accounts using it, cutting one more CloudWatch job entirely.
ALB HealthyHostCount/UnHealthyHostCount can stay dual-sourced (YACE keeps
them for historical trend data at 60s per the "critical" tier override in
seed_metric_catalog.py; this module gives the live/current-second view for
list pages) or you can drop them from YACE too once you trust this path.

Metric names pushed:
  aws_ec2_status_check_failed_describe{dimension_InstanceId="..."}   0|1
  aws_alb_healthy_host_count_describe{dimension_TargetGroup="..."}   int
  aws_alb_unhealthy_host_count_describe{dimension_TargetGroup="..."} int

EC2 StatusCheckFailed is ALSO written into the local `metrics` table
(see poll_ec2_status() below) -- so check_and_write_alerts() (Settings'
"Check Thresholds Now") can read it locally instead of falling through
to a real, billed CloudWatch call. Fixed a real bug found while
investigating this file for Phase 5 -- see apply_final_cleanup.py.
ALB target-group health stays VM-only: no "target_group" resource type
exists in `resources` to write against, and this module's external-
Grafana-compatible push (see above) is the only known consumer for it.
"""
import re
import time
import logging
import requests
from botocore.exceptions import ClientError

from app.db import get_connection
from datetime import datetime
from app.collector.metrics_writer import write_metrics_batch, write_metric_history_batch
from app.aws.collector_direct import get_session
from app.clients.vm_client import VM_URL

logger = logging.getLogger(__name__)

# VictoriaMetrics is intentionally stopped (monitoring-hub-metric-audit.md
# §8 flaw #4). This loop runs every 30s -- with VM stopped, every single
# cycle was spending a real network round-trip (up to the 5s timeout below)
# attempting and failing a POST to a dead host, purely to feed an external-
# Grafana-compatible VM series that has no other consumer in this app (the
# local DB write a few lines below is unaffected and is the only path the
# app itself reads from). Disabled at the call site only -- _push_to_vm()
# itself is untouched, per instruction, pending a later full VM-code cleanup
# pass. Flip back to True if/when VM is intentionally restarted.
_VM_PUSH_ENABLED = False


def _push_to_vm(lines: list) -> None:
    if not lines or not _VM_PUSH_ENABLED:
        return
    try:
        r = requests.post(
            f"{VM_URL}/api/v1/import/prometheus",
            data="\n".join(lines).encode(),
            timeout=5,
        )
        r.raise_for_status()
    except Exception as e:
        logger.warning(f"describe_polling: VM push failed: {e}")


def _get_ec2_instances_by_region():
    """{(account_row): [instance_id, ...]} grouped by account+region, active accounts only."""
    conn = get_connection()
    cur = conn.cursor(dictionary=True)
    try:
        cur.execute("""
            SELECT a.id AS account_db_id, a.role_arn, a.external_id, a.auth_mode, a.default_region,
                   r.id AS resource_db_id, r.resource_id
            FROM resources r
            JOIN aws_accounts a ON a.id = r.aws_account_id
            WHERE r.resource_type = 'ec2'
              AND r.instance_state = 'running'
              AND a.status = 'active'
        """)
        rows = cur.fetchall()
    finally:
        cur.close(); conn.close()

    grouped = {}
    for row in rows:
        key = (row["account_db_id"], row["role_arn"], row["external_id"], row["auth_mode"], row["default_region"])
        grouped.setdefault(key, []).append((row["resource_id"], row["resource_db_id"]))
    return grouped


def _session_for(account_db_id, role_arn, external_id, auth_mode, region):
    """
    Single credential resolver for every poller in this module. Routes
    through app.aws.sts.get_boto3_session() -- the same real choke point
    discovery and (as of the live-data fix) collector_direct.py already
    use -- instead of this module's own role_arn-only branch, which
    silently fell back to plain get_session(region) (ambient/self
    credentials) for any static-key account, same defect class as the
    2026-09-16 U4RAD incident. Confirmed live: account 10 (U4RAD,
    auth_mode='static_keys') was polling DescribeInstanceStatus with
    AuroGov Mumbai's ambient credentials, so U4RAD's own real instance
    IDs came back as InvalidInstanceID.NotFound (they don't exist in
    AuroGov's account).
    """
    from app.aws.sts import get_boto3_session
    return get_boto3_session({
        "id": account_db_id, "auth_mode": auth_mode,
        "role_arn": role_arn, "external_id": external_id,
    })


_INVALID_INSTANCE_ID_RE = re.compile(r"i-[0-9a-f]{8,}")


def _describe_instance_status_chunk(ec2, chunk):
    """
    DescribeInstanceStatus for one <=100-id chunk, tolerant of stale DB
    state: if the DB still shows an instance as 'running' (see
    _get_ec2_instances_by_region()'s WHERE clause) after AWS has fully
    purged it from the status API -- not merely terminated-but-still-
    tracked, which IncludeAllInstances=True already covers, but truly
    gone -- the whole call fails with InvalidInstanceID.NotFound and,
    before this fix, took every OTHER valid instance in the same
    100-id chunk down with it every single poll cycle until discovery
    happened to correct the DB. Bug fix: on that specific error, drop
    the instance ids AWS names as invalid from the chunk and retry
    once -- self-heals every cycle instead of blacking out real,
    running instances' status data indefinitely.
    """
    try:
        return ec2.describe_instance_status(InstanceIds=chunk, IncludeAllInstances=True)
    except ClientError as e:
        if e.response.get("Error", {}).get("Code") != "InvalidInstanceID.NotFound":
            raise
        bad_ids = set(_INVALID_INSTANCE_ID_RE.findall(e.response.get("Error", {}).get("Message", "")))
        remaining = [iid for iid in chunk if iid not in bad_ids]
        logger.warning(f"describe_polling: dropping stale/invalid instance id(s) {sorted(bad_ids) or chunk}")
        if not remaining:
            return {"InstanceStatuses": []}
        # One retry only -- if this still fails (a second, different bad
        # id, or an unrelated error) let it propagate to the per-account
        # handler in poll_ec2_status() rather than looping indefinitely.
        return ec2.describe_instance_status(InstanceIds=remaining, IncludeAllInstances=True)


def poll_ec2_status() -> int:
    """
    DescribeInstanceStatus for every running EC2 instance across all active
    accounts — free, not CloudWatch-billed. Call on a fast loop (30-60s);
    it costs nothing extra to run often. Returns count of instances polled.
    """
    total = 0
    for (account_db_id, role_arn, external_id, auth_mode, region), instance_pairs in _get_ec2_instances_by_region().items():
        if not region or not instance_pairs:
            continue
        instance_ids = [iid for iid, _rdid in instance_pairs]
        resource_db_id_by_iid = dict(instance_pairs)
        try:
            session = _session_for(account_db_id, role_arn, external_id, auth_mode, region)
            ec2 = session.client("ec2", region_name=region)
            ts = int(time.time() * 1000)
            lines = []
            local_rows = []  # (resource_db_id, "statuscheckfailed", value) for the `metrics` table
            polled = 0
            # DescribeInstanceStatus accepts up to 100 IDs per call — chunk defensively.
            for i in range(0, len(instance_ids), 100):
                chunk = instance_ids[i:i + 100]
                try:
                    resp = _describe_instance_status_chunk(ec2, chunk)
                except Exception as e:
                    # Don't let one bad chunk take the rest of this
                    # account's chunks down with it.
                    logger.warning(f"describe_polling: EC2 status chunk [{region}, account {account_db_id}]: {e}")
                    continue
                for s in resp.get("InstanceStatuses", []):
                    iid = s["InstanceId"]
                    sys_ok = s.get("SystemStatus", {}).get("Status") == "ok"
                    inst_ok = s.get("InstanceStatus", {}).get("Status") == "ok"
                    # Attached-EBS status check (Nitro): only an explicit
                    # "impaired" counts -- "not-applicable"/missing on older
                    # instance types must not fail the combined check.
                    ebs_bad = s.get("AttachedEbsStatus", {}).get("Status") == "impaired"
                    failed = 0 if (sys_ok and inst_ok and not ebs_bad) else 1
                    lines.append(
                        f'aws_ec2_status_check_failed_describe{{dimension_InstanceId="{iid}",dimension_AccountId="{account_db_id}"}} {failed} {ts}'
                    )
                    resource_db_id = resource_db_id_by_iid.get(iid)
                    if resource_db_id is not None:
                        local_rows.append((resource_db_id, "statuscheckfailed", float(failed)))
                polled += len(chunk)
            _push_to_vm(lines)
            if local_rows:
                write_metrics_batch(local_rows)
            total += polled
        except Exception as e:
            logger.warning(f"describe_polling: EC2 status [{region}, account {account_db_id}]: {e}")
    return total


def _get_target_groups_by_region():
    """
    {(account_db_id, role_arn, external_id, region): [(tg_arn, [lb_arn, ...]), ...]}
    LoadBalancerArns is captured now (describe_target_groups already
    returns it -- it was just being discarded before) so
    poll_alb_target_health() can aggregate healthy/unhealthy counts up
    to the load-balancer level, not just per target group. See
    apply_fix_alb_healthy_hosts.py.
    """
    conn = get_connection()
    cur = conn.cursor(dictionary=True)
    try:
        cur.execute("""
            SELECT id AS account_db_id, role_arn, external_id, auth_mode, default_region
            FROM aws_accounts WHERE status = 'active' AND provider = 'aws'
        """)
        accounts = cur.fetchall()
    finally:
        cur.close(); conn.close()

    grouped = {}
    for a in accounts:
        region = a["default_region"]
        if not region:
            continue
        try:
            session = _session_for(a["account_db_id"], a["role_arn"], a["external_id"], a["auth_mode"], region)
            elbv2 = session.client("elbv2", region_name=region)
            tgs = elbv2.describe_target_groups().get("TargetGroups", [])
            pairs = [(tg["TargetGroupArn"], tg.get("LoadBalancerArns") or []) for tg in tgs]
            if pairs:
                grouped[(a["account_db_id"], a["role_arn"], a["external_id"], a["auth_mode"], region)] = pairs
        except Exception as e:
            logger.warning(f"describe_polling: list target groups [{region}]: {e}")
    return grouped


def _elb_resource_db_ids_by_arn(account_db_id):
    """{lb_arn: resource_db_id} for this account's discovered load balancers."""
    conn = get_connection(); cur = conn.cursor(dictionary=True)
    try:
        cur.execute("""
            SELECT id, resource_id FROM resources
            WHERE aws_account_id = %s AND resource_type = 'elb'
        """, (account_db_id,))
        return {row["resource_id"]: row["id"] for row in cur.fetchall()}
    finally:
        cur.close(); conn.close()


def _sync_topology_edges(account_db_id, lb_targets: dict) -> None:
    """
    Upserts ALB -> EC2 'routes_to' edges into resource_relationships
    (db/migrations/021_resource_relationships.sql) from data
    poll_alb_target_health() already fetched -- no new AWS calls.

    Only writes 'auto' edges here; 'manual' edges (added via
    app/api/topology.py) are never touched by this sync, so a
    resync never clobbers something an operator added by hand.
    Also removes 'auto' edges for LB/target pairs no longer observed
    (target deregistered, LB deleted) so the graph doesn't accumulate
    stale routes forever.
    """
    conn = get_connection(); cur = conn.cursor()
    try:
        seen_pairs = []
        for lb_arn, target_ids in lb_targets.items():
            for target_id in target_ids:
                cur.execute("""
                    INSERT INTO resource_relationships
                        (aws_account_id, source_resource_id, target_resource_id,
                         relationship_type, source)
                    VALUES (%s, %s, %s, 'routes_to', 'auto')
                    ON DUPLICATE KEY UPDATE source_resource_id = VALUES(source_resource_id)
                """, (account_db_id, lb_arn, target_id))
                seen_pairs.append((lb_arn, target_id))

        # Prune stale auto edges for this account's ALBs that are no
        # longer observed in this poll (deregistered target / deleted LB).
        #
        # Bug fix: previously scoped this SELECT to
        # "source_resource_id IN (lb_arns seen in THIS poll)" -- which
        # meant an ALB deleted entirely (so it no longer appears in
        # lb_targets at all) never had its old edges reconciled here,
        # contradicting this function's own docstring ("removes ...
        # deleted LB"). Scoped to the whole account instead, matching
        # _sync_ebs_attachment_edges()'s pattern just below -- accounts
        # have a single default_region (see aws_accounts.default_region),
        # so this poll already covers every 'routes_to' edge that could
        # exist for this account, not just a region-scoped subset.
        if seen_pairs:
            cur.execute("""
                SELECT id, source_resource_id, target_resource_id
                FROM resource_relationships
                WHERE aws_account_id = %s AND relationship_type = 'routes_to'
                  AND source = 'auto'
            """, (account_db_id,))
            existing = cur.fetchall()
            stale_ids = [
                row[0] for row in existing
                if (row[1], row[2]) not in seen_pairs
            ]
            if stale_ids:
                fmt2 = ",".join(["%s"] * len(stale_ids))
                cur.execute(f"DELETE FROM resource_relationships WHERE id IN ({fmt2})", stale_ids)
        conn.commit()
    finally:
        cur.close(); conn.close()


def _get_active_accounts_for_ebs():
    """
    [(account_db_id, role_arn, external_id, region), ...] for every active
    account with a default region set. Unlike ALB target health,
    describe_volumes() returns every volume for an account/region in ONE
    call with no per-resource list-then-fetch step needed first, so this
    is a plain account list, not a grouped-by-target-group structure.
    """
    conn = get_connection(); cur = conn.cursor(dictionary=True)
    try:
        cur.execute("""
            SELECT id AS account_db_id, role_arn, external_id, auth_mode, default_region
            FROM aws_accounts WHERE status = 'active' AND provider = 'aws'
        """)
        return [
            (a["account_db_id"], a["role_arn"], a["external_id"], a["auth_mode"], a["default_region"])
            for a in cur.fetchall() if a["default_region"]
        ]
    finally:
        cur.close(); conn.close()


def _sync_ebs_attachment_edges(account_db_id, attachments: dict) -> None:
    """
    Upserts EC2 -> EBS 'attached_to' edges into resource_relationships
    from data poll_ebs_attachments() already fetched -- no extra AWS
    calls beyond the one describe_volumes() that function already makes.

    Deliberately a near-duplicate of _sync_topology_edges() above rather
    than a shared/generalized helper: same shape (upsert 'auto' edges,
    prune ones no longer observed, never touch 'manual' edges), but kept
    separate so ALB-edge and EBS-edge pruning can never accidentally
    cross-match on relationship_type or interfere with each other's
    upsert/prune cycle if one of the two poll functions is disabled or
    changed independently later.

    attachments: {instance_id: {volume_id, ...}}
    """
    conn = get_connection(); cur = conn.cursor()
    try:
        seen_pairs = []
        for instance_id, volume_ids in attachments.items():
            for volume_id in volume_ids:
                cur.execute("""
                    INSERT INTO resource_relationships
                        (aws_account_id, source_resource_id, target_resource_id,
                         relationship_type, source)
                    VALUES (%s, %s, %s, 'attached_to', 'auto')
                    ON DUPLICATE KEY UPDATE source_resource_id = VALUES(source_resource_id)
                """, (account_db_id, instance_id, volume_id))
                seen_pairs.append((instance_id, volume_id))

        if seen_pairs:
            cur.execute("""
                SELECT id, source_resource_id, target_resource_id
                FROM resource_relationships
                WHERE aws_account_id = %s AND relationship_type = 'attached_to' AND source = 'auto'
            """, (account_db_id,))
            existing = cur.fetchall()
            stale_ids = [row[0] for row in existing if (row[1], row[2]) not in seen_pairs]
            if stale_ids:
                fmt = ",".join(["%s"] * len(stale_ids))
                cur.execute(f"DELETE FROM resource_relationships WHERE id IN ({fmt})", stale_ids)
        conn.commit()
    finally:
        cur.close(); conn.close()


def poll_ebs_attachments() -> int:
    """
    DescribeVolumes for every active account/region -- one free API call
    per account/region returns every volume AND its attachment in the
    same response (Volumes[].Attachments[].InstanceId), so this needs no
    separate per-volume call the way ALB target health needs one call
    per target group. Returns count of volumes polled.

    This is the "major resources should get topology automatically"
    follow-up to the ALB->EC2 auto-sync: EC2<->EBS attachment is the
    single most common relationship in any account's inventory and
    costs nothing extra to derive, same principle as
    poll_alb_target_health() above.

    Only feeds the topology graph (resource_relationships) -- unlike
    poll_ec2_status()/poll_alb_target_health(), this doesn't also push
    a metric anywhere; EBS metrics are already fully covered by the
    existing YACE/GetMetricData path, this call's only job is the
    attachment edge.
    """
    total = 0
    for account_db_id, role_arn, external_id, auth_mode, region in _get_active_accounts_for_ebs():
        try:
            session = _session_for(account_db_id, role_arn, external_id, auth_mode, region)
            ec2 = session.client("ec2", region_name=region)
            vols = ec2.describe_volumes().get("Volumes", [])
            attachments = {}
            for v in vols:
                for a in v.get("Attachments", []):
                    iid = a.get("InstanceId")
                    if iid:
                        attachments.setdefault(iid, set()).add(v["VolumeId"])
            total += len(vols)
            if attachments:
                _sync_ebs_attachment_edges(account_db_id, attachments)
        except Exception as e:
            logger.warning(f"describe_polling: EBS attachments [{region}, account {account_db_id}]: {e}")
    return total


def poll_alb_target_health() -> int:
    """
    DescribeTargetHealth for every target group across all active accounts —
    free, not CloudWatch-billed, sub-second-fresh. Returns count of target
    groups polled.

    ALSO writes healthy/unhealthy counts into the local `metrics` table,
    aggregated PER LOAD BALANCER (summed across every target group
    attached to that LB) -- this is the only working source for these
    two metrics in this entire app. CloudWatch's HealthyHostCount/
    UnHealthyHostCount require BOTH LoadBalancer and TargetGroup
    dimensions together; neither Phase 1's collector nor its boto3
    fallback ever supplied TargetGroup, so those paths have never once
    returned data. See apply_fix_alb_healthy_hosts.py. VM push is
    unchanged (still per-target-group, for any external Grafana
    consumer -- this is a dual-write, not a replacement).
    """
    total = 0
    for (account_db_id, role_arn, external_id, auth_mode, region), tg_pairs in _get_target_groups_by_region().items():
        try:
            session = _session_for(account_db_id, role_arn, external_id, auth_mode, region)
            elbv2 = session.client("elbv2", region_name=region)
            ts = int(time.time() * 1000)
            lines = []
            lb_totals = {}    # lb_arn -> [healthy, unhealthy]
            lb_targets = {}   # lb_arn -> set of target Ids (topology edges)
            for tg_arn, lb_arns in tg_pairs:
                try:
                    health = elbv2.describe_target_health(TargetGroupArn=tg_arn)
                except Exception as e:
                    # Bug fix: this used to swallow every error (deleted
                    # target group, throttling, permission issue) with
                    # zero logging, making a failing target group
                    # invisible instead of just skipped.
                    logger.warning(f"describe_polling: target health [{tg_arn}]: {e}")
                    continue
                descs = health.get("TargetHealthDescriptions", [])
                healthy = sum(1 for t in descs if t.get("TargetHealth", {}).get("State") == "healthy")
                unhealthy = len(descs) - healthy
                tg_id = tg_arn.split("targetgroup/")[-1]
                lines.append(
                    f'aws_alb_healthy_host_count_describe{{dimension_TargetGroup="{tg_id}",dimension_AccountId="{account_db_id}"}} {healthy} {ts}'
                )
                lines.append(
                    f'aws_alb_unhealthy_host_count_describe{{dimension_TargetGroup="{tg_id}",dimension_AccountId="{account_db_id}"}} {unhealthy} {ts}'
                )
                total += 1
                # target["Id"] is the EC2 instance ID for instance-type
                # target groups (IP for ip-type -- those are skipped below,
                # since resources.resource_id for EC2 is the instance ID,
                # not an IP, so an IP target wouldn't resolve to a node
                # anyway). This is the SAME `descs` payload the
                # healthy/unhealthy counts above already came from -- zero
                # additional AWS API calls to also capture topology edges
                # here (roadmap phase 4/7, 2026-09-13).
                target_ids = {
                    t["Target"]["Id"] for t in descs
                    if t.get("Target", {}).get("Id", "").startswith("i-")
                }
                for lb_arn in lb_arns:
                    acc = lb_totals.setdefault(lb_arn, [0, 0])
                    acc[0] += healthy
                    acc[1] += unhealthy
                    lb_targets.setdefault(lb_arn, set()).update(target_ids)
            _push_to_vm(lines)

            if lb_targets:
                try:
                    _sync_topology_edges(account_db_id, lb_targets)
                except Exception as e:
                    logger.warning(f"describe_polling: topology edge sync failed [account {account_db_id}]: {e}")

            if lb_totals:
                resource_ids_by_arn = _elb_resource_db_ids_by_arn(account_db_id)
                local_rows = []
                history_rows = []
                now = datetime.utcnow()
                for lb_arn, (healthy_sum, unhealthy_sum) in lb_totals.items():
                    resource_db_id = resource_ids_by_arn.get(lb_arn)
                    if resource_db_id is None:
                        continue
                    local_rows.append((resource_db_id, "healthyhosts_describe", float(healthy_sum)))
                    local_rows.append((resource_db_id, "unhealthyhosts_describe", float(unhealthy_sum)))
                    # Bug fix (apply_fix_alb_healthy_hosts_history.py):
                    # write_metrics_batch() alone only updates the `metrics`
                    # last-value cache -- the Services page chart reads from
                    # `metric_history` instead (_metric_history_query_range),
                    # which never received these rows before this fix, so
                    # the chart kept showing "No data" despite the DB write
                    # being genuinely correct. This is a real dual-write, not
                    # a replacement -- `metrics` still gets updated the same
                    # way for alert-checking.
                    history_rows.append((resource_db_id, "healthyhosts_describe", float(healthy_sum), now))
                    history_rows.append((resource_db_id, "unhealthyhosts_describe", float(unhealthy_sum), now))
                if local_rows:
                    write_metrics_batch(local_rows)
                if history_rows:
                    write_metric_history_batch(history_rows)
        except Exception as e:
            logger.warning(f"describe_polling: ALB health [{region}, account {account_db_id}]: {e}")
    return total


def poll_all() -> dict:
    """Run all free pollers once. Safe to call on any cadence — zero AWS cost either way."""
    ec2_count = poll_ec2_status()
    alb_count = poll_alb_target_health()
    ebs_count = poll_ebs_attachments()
    logger.info(f"describe_polling: {ec2_count} EC2 instances, {alb_count} target groups, {ebs_count} EBS volumes (free, 0 GetMetricData calls)")
    return {"ec2_instances": ec2_count, "target_groups": alb_count, "ebs_volumes": ebs_count}
