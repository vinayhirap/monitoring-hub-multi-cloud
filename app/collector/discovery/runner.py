# app/collector/discovery/runner.py
"""
Runs discovery for all services across all active accounts in parallel.
Called by scheduler every 15 minutes.
"""
import logging
from concurrent.futures import ThreadPoolExecutor, as_completed
from app.db import get_connection
from app.aws.sts import get_boto3_session
import boto3
import json

logger = logging.getLogger(__name__)


def _get_active_accounts():
    conn   = get_connection()
    cursor = conn.cursor(dictionary=True)
    try:
        cursor.execute("""
            SELECT id, account_name, account_id, role_arn, auth_mode,
                   external_id, default_region
            FROM aws_accounts
            WHERE status = 'active' AND provider = 'aws'
        """)
        return cursor.fetchall()
    finally:
        cursor.close()
        conn.close()


def _get_session(account):
    """Return boto3 session — static keys, cross-account AssumeRole, or
    same-account default, resolved by the single choke point in sts.py."""
    try:
        return get_boto3_session(account)
    except Exception as e:
        logger.error(f"Session failed for {account['account_name']}: {e}")
        return None


def _upsert_resource(cursor, aws_account_id, resource_type, resource_id,
                     name, tags, region):
    # last_seen_at = NOW() on every call (insert AND update) is what
    # lets live_resource_counts (app/api/live_data.py) tell "still
    # exists as of the last discovery run" apart from "was seen once,
    # a while ago, and hasn't been checked since" -- see
    # 042_resource_last_seen_tracking.sql for why that distinction
    # only drives filtering for AWS today, not GCP/Azure.
    cursor.execute("""
        INSERT INTO resources
            (aws_account_id, resource_type, resource_id, name, tags, region, last_seen_at)
        VALUES (%s, %s, %s, %s, %s, %s, NOW())
        ON DUPLICATE KEY UPDATE
            name         = VALUES(name),
            tags         = VALUES(tags),
            region       = VALUES(region),
            last_seen_at = NOW()
    """, (
        aws_account_id, resource_type, resource_id,
        name, json.dumps(tags), region
    ))


# ── Per-service discovery functions ──────────────────────────

def _discover_ec2(session, account, region, cursor):
    try:
        ec2 = session.client("ec2", region_name=region)
        paginator = ec2.get_paginator("describe_instances")
        count = 0
        for page in paginator.paginate():
            for reservation in page.get("Reservations", []):
                for inst in reservation.get("Instances", []):
                    iid  = inst["InstanceId"]
                    tags = {t["Key"]: t["Value"] for t in inst.get("Tags", [])}
                    name = tags.get("Name", iid)
                    state = inst["State"]["Name"]

                    # CloudWatch detailed-monitoring status ("enabled" = 1-min
                    # publication, "disabled"/"pending" = 5-min basic) --
                    # describe_instances already returns this on every page,
                    # zero extra API cost to capture. Needed because the
                    # metrics collector polls EC2 CPU/Network on a 2-min
                    # "critical" cadence for every instance uniformly, with
                    # no prior visibility into whether a given instance is
                    # actually publishing at 1-min (detailed) or 5-min
                    # (basic) resolution -- see monitoring-hub-metric-audit.md
                    # §8 flaw #5 and §10 item #7. Stored in tags (no schema
                    # migration) as this app already does for similar
                    # per-resource metadata (parent_ec2, _gcp_numeric_id, etc).
                    tags["_cw_monitoring_state"] = inst.get("Monitoring", {}).get("State", "unknown")
                    # Instance type gates burstable-only metrics (CPUCreditBalance
                    # is published for T-class only) -- polling audit 2026-09-23.
                    tags["_instance_type"] = inst.get("InstanceType", "")

                    _upsert_resource(cursor, account["id"], "ec2", iid, name, tags, region)

                    # Update instance state. Every other write in this
                    # module scopes by (aws_account_id, resource_type,
                    # resource_id) -- the exact composite key migration
                    # 045 added specifically because a resource_id shared
                    # across two different monitored accounts (routine
                    # for stock/default-named resources) let one
                    # account's write silently land on another account's
                    # row with no error (confirmed live, AuroGov/U4RAD,
                    # 2026-09-16). This UPDATE was the one write path
                    # that never got the same account_id scoping when
                    # that fix went in, so it stayed exposed to the same
                    # bug class it was meant to close.
                    cursor.execute(
                        "UPDATE resources SET instance_state=%s "
                        "WHERE resource_id=%s AND resource_type='ec2' AND aws_account_id=%s",
                        (state, iid, account["id"])
                    )

                    # EBS volumes
                    for mapping in inst.get("BlockDeviceMappings", []):
                        ebs = mapping.get("Ebs")
                        if ebs:
                            vol_tags = dict(tags)
                            vol_tags["parent_ec2"] = iid
                            _upsert_resource(cursor, account["id"], "ebs",
                                           ebs["VolumeId"], ebs["VolumeId"], vol_tags, region)

                    # ENI
                    for eni in inst.get("NetworkInterfaces", []):
                        eni_tags = dict(tags)
                        eni_tags["parent_ec2"] = iid
                        _upsert_resource(cursor, account["id"], "eni",
                                       eni["NetworkInterfaceId"], eni["NetworkInterfaceId"], eni_tags, region)
                    count += 1
        logger.info(f"  EC2: {count} instances in {account['account_name']} / {region}")
    except Exception as e:
        logger.error(f"  EC2 discovery failed [{account['account_name']}/{region}]: {e}")


def _discover_ebs(session, account, region, cursor):
    """Registers the EBS volumes EC2 discovery cannot see - unattached ones - so every volume is counted (audit B4).

    _discover_ec2 only sees volumes that appear in an instance's BlockDeviceMappings, so unattached ("available")
    volumes were never stored: U4RAD had 28 volumes in AWS (Overview, which counts live) but 15 in the database
    (Services page). Unattached volumes are also the ones still being billed for nothing, so they must be visible.

    State is kept in tags (`_ebs_state`) like the other per-resource metadata here, so no schema change. The metrics
    collector skips volumes that are `available` (they publish no useful CloudWatch data), which means registering
    them adds no GetMetricData cost.
    """
    try:
        ec2 = session.client("ec2", region_name=region)
        count = 0
        for page in ec2.get_paginator("describe_volumes").paginate():
            for vol in page.get("Volumes", []):
                vid = vol["VolumeId"]
                attachments = vol.get("Attachments") or []
                if vol.get("State") == "in-use" and attachments:
                    # Already stored by _discover_ec2 WITH THE INSTANCE'S TAGS, which is what the alert environment
                    # (Production / Staging ...) is derived from. Overwriting them with the volume's own tags would
                    # silently change that, so only add what EC2 discovery cannot see.
                    continue
                tags = {t["Key"]: t["Value"] for t in vol.get("Tags", [])}
                name = tags.get("Name", vid)
                tags["_ebs_state"] = vol.get("State", "")
                tags["_ebs_size_gib"] = str(vol.get("Size", ""))
                if attachments and attachments[0].get("InstanceId"):
                    tags["parent_ec2"] = attachments[0]["InstanceId"]       # e.g. 'attaching' / 'detaching'
                _upsert_resource(cursor, account["id"], "ebs", vid, name, tags, region)
                count += 1
        logger.info(f"  EBS: {count} volumes in {account['account_name']} / {region}")
    except Exception as e:
        logger.error(f"  EBS discovery failed [{account['account_name']}/{region}]: {e}")


def _discover_rds(session, account, region, cursor):
    try:
        rds = session.client("rds", region_name=region)
        count = 0
        for page in rds.get_paginator("describe_db_instances").paginate():
            for db in page.get("DBInstances", []):
                rid  = db["DBInstanceIdentifier"]
                tags = {}
                try:
                    tag_resp = rds.list_tags_for_resource(ResourceName=db["DBInstanceArn"])
                    tags = {t["Key"]: t["Value"] for t in tag_resp.get("TagList", [])}
                except Exception:
                    pass
                # ReplicaLag is only published for read replicas; gate on it.
                tags["_replica_source"] = db.get("ReadReplicaSourceDBInstanceIdentifier") or ""
                _upsert_resource(cursor, account["id"], "rds", rid, rid, tags, region)
                count += 1
        logger.info(f"  RDS: {count} instances in {account['account_name']} / {region}")
    except Exception as e:
        logger.error(f"  RDS discovery failed [{account['account_name']}/{region}]: {e}")


def _discover_elb(session, account, region, cursor):
    try:
        elb = session.client("elbv2", region_name=region)
        count = 0
        for page in elb.get_paginator("describe_load_balancers").paginate():
            for lb in page.get("LoadBalancers", []):
                rid  = lb["LoadBalancerArn"]
                name = lb["LoadBalancerName"]
                tags = {"type": lb.get("Type", ""), "scheme": lb.get("Scheme", "")}
                _upsert_resource(cursor, account["id"], "elb", rid, name, tags, region)
                count += 1
        logger.info(f"  ELB: {count} load balancers in {account['account_name']} / {region}")
    except Exception as e:
        logger.error(f"  ELB discovery failed [{account['account_name']}/{region}]: {e}")


def _discover_ecs(session, account, region, cursor):
    try:
        ecs = session.client("ecs", region_name=region)
        count = 0
        cluster_arns = ecs.list_clusters().get("clusterArns", [])
        if not cluster_arns:
            return
        clusters = ecs.describe_clusters(clusters=cluster_arns).get("clusters", [])
        for c in clusters:
            cname = c["clusterName"]
            tags  = {"status": c.get("status", "")}
            _upsert_resource(cursor, account["id"], "ecs", c["clusterArn"], cname, tags, region)

            # Also discover services within cluster
            svc_arns = ecs.list_services(cluster=cname).get("serviceArns", [])
            if svc_arns:
                svcs = ecs.describe_services(cluster=cname, services=svc_arns[:10]).get("services", [])
                for s in svcs:
                    svc_tags = {"cluster": cname, "status": s.get("status", "")}
                    _upsert_resource(cursor, account["id"], "ecs_service",
                                   s["serviceArn"], s["serviceName"], svc_tags, region)
            count += 1
        logger.info(f"  ECS: {count} clusters in {account['account_name']} / {region}")
    except Exception as e:
        logger.error(f"  ECS discovery failed [{account['account_name']}/{region}]: {e}")


def _discover_lambda(session, account, region, cursor):
    try:
        lmb = session.client("lambda", region_name=region)
        count = 0
        for page in lmb.get_paginator("list_functions").paginate():
            for fn in page.get("Functions", []):
                rid  = fn["FunctionArn"]
                name = fn["FunctionName"]
                tags = {"runtime": fn.get("Runtime", ""), "memory": str(fn.get("MemorySize", ""))}
                _upsert_resource(cursor, account["id"], "lambda", rid, name, tags, region)
                count += 1
        logger.info(f"  Lambda: {count} functions in {account['account_name']} / {region}")

        # Event-source mappings (roadmap phase 4/7 follow-up, 2026-09-13):
        # ListEventSourceMappings with no FunctionName filter returns
        # EVERY mapping in this account/region in one paginated call --
        # not one call per function -- and each one is an exact,
        # unambiguous "this Lambda consumes this SQS queue/DynamoDB
        # stream/Kinesis stream" edge, unlike inferring relationships
        # from IAM policies or VPC config (which is only ever a guess).
        # Zero extra API calls beyond the one call itself; this info was
        # never being fetched before at all (unlike the EC2<->EBS case,
        # where the data was already being pulled for something else).
        try:
            pairs = []
            for page in lmb.get_paginator("list_event_source_mappings").paginate():
                for m in page.get("EventSourceMappings", []):
                    arn = m.get("EventSourceArn")
                    tgt = m.get("FunctionArn")
                    src = _event_source_resource_id(arn) if arn else None
                    if src and tgt:
                        pairs.append((src, tgt))
            if pairs:
                from app.topology_sync import sync_auto_edges
                sync_auto_edges(account["id"], "invokes", pairs)
        except Exception as e:
            logger.warning(f"  Lambda event-source-mapping sync failed [{account['account_name']}/{region}]: {e}")
    except Exception as e:
        logger.error(f"  Lambda discovery failed [{account['account_name']}/{region}]: {e}")


def _event_source_resource_id(arn: str) -> str | None:
    """
    EventSourceArn is a full ARN, but resources.resource_id for the
    three source types ListEventSourceMappings can return is stored as
    a bare name, NOT the ARN (see _discover_sqs/_discover_dynamodb/
    _discover_kinesis above -- each upserts the plain queue/table/
    stream name). Using the raw ARN as source_resource_id would never
    match a real row and every single edge would render as a ghost/
    unresolved node instead of resolving properly. Normalizes each
    service's ARN shape to the same bare name discovery already stores:
      SQS      arn:aws:sqs:region:acct:queue-name           -> queue-name
      Kinesis  arn:aws:kinesis:region:acct:stream/name       -> name
      DynamoDB arn:aws:dynamodb:region:acct:table/name/...   -> name
    Returns None for any other/unrecognized event source type (e.g.
    MSK, self-managed Kafka) rather than guessing -- those aren't
    tracked resource types in this app at all yet, so there'd be
    nothing for the edge to resolve against regardless.
    """
    try:
        service = arn.split(":")[2]
        tail = arn.split(":", 5)[-1]  # everything after the 5th colon
        if service in ("sqs", "kinesis"):
            return tail.rsplit("/", 1)[-1]
        if service == "dynamodb" and tail.startswith("table/"):
            return tail.split("/")[1]
    except (IndexError, AttributeError):
        pass
    return None


# ── Continuous metric auto-enable ───────────────────────────────
#
# Closes the "new service type shows up, nobody flips it on" gap: every
# discovery cycle (15 min), sweep for services the account has started
# using since the last cycle and turn on their default metrics — additive
# only, never touches a selection a person set manually (see
# enable_metrics_for_services in app/api/metric_catalog.py).
#
# NOTE this only keeps the *metric selection* current. The generated YACE
# config still has to be re-fetched and redeployed to the regional
# monitoring server for a brand-new namespace to actually start getting
# scraped — this app generates config, it doesn't push it (see
# generate_yace_config's docstring). That redeploy step is a real gap
# that's out of this module's scope; flagging rather than silently
# implying full automation.

def _reconcile_service_metrics(session, account, region):
    try:
        from app.aws.resource_discovery import discover_all_service_keys
        from app.api.metric_catalog import enable_metrics_for_services

        detected = discover_all_service_keys(session, region)

        # Union in whatever this very discovery cycle actually wrote to
        # `resources` for this account -- the tagging-API sweep above
        # is blind to any resource with zero tags (its own docstring
        # says so), and WAF WebACLs / Backup vaults are exactly the
        # kind of resource that routinely goes untagged. discovery's
        # dedicated per-service discoverers (_discover_wafv2,
        # _discover_backup, etc., called earlier in this same
        # per-account cycle, above this function's call site) don't
        # depend on tags at all, so `resources` is the authoritative
        # answer to "does this account actually have this service" --
        # confirmed live on 2026-09-18: U4RAD's WAFv2 WebACL and
        # AuroGov's + U4RAD's backup vault were sitting in `resources`
        # from correct, tag-independent discovery, yet the tagging
        # sweep alone never once surfaced 'wafv2' or 'backup' for
        # U4RAD, so their non-failure default metrics (AllowedRequests,
        # NumberOfBackupJobsCompleted) never got auto-enabled despite
        # the resources being fully known and visible everywhere else
        # in the app.
        # This connection was previously opened with no try/finally, so
        # any exception here (deadlock, dropped connection, etc.) leaked
        # it from the 10-connection pool instead of returning it -- this
        # function runs every 15-min discovery cycle for every account,
        # so a recurring failure here would exhaust the pool over time
        # (the exact bug class this repo's history flags: unreleased
        # connections -> 500s on login).
        conn = get_connection(); cur = conn.cursor()
        try:
            cur.execute(
                "SELECT DISTINCT resource_type FROM resources WHERE aws_account_id = %s",
                (account["id"],),
            )
            detected |= {r[0] for r in cur.fetchall()}
        finally:
            cur.close(); conn.close()

        result = enable_metrics_for_services(account["id"], detected, provider="aws", source="discovered")
        if result["added"]:
            logger.info(
                f"  Auto-enabled {result['added']} new metric(s) for "
                f"{account['account_name']} across services={result['services']}"
            )
    except Exception as e:
        logger.error(f"  Metric auto-enable failed [{account['account_name']}]: {e}")


# ── Per-account discovery ─────────────────────────────────────

def _discover_account(account):
    region = account.get("default_region")
    if not region:
        logger.warning(f"Skipping {account['account_name']} — no region set")
        return

    logger.info(f"Discovering account: {account['account_name']} / {region}")
    session = _get_session(account)
    if not session:
        return

    import time
    max_retries = 3
    for attempt in range(max_retries):
        conn   = get_connection()
        cursor = conn.cursor(dictionary=True)
        try:
            _discover_ec2(session, account, region, cursor)
            _discover_ebs(session, account, region, cursor)   # after EC2: adds unattached volumes, keeps parent_ec2 for attached
            _discover_rds(session, account, region, cursor)
            _discover_elb(session, account, region, cursor)
            _discover_ecs(session, account, region, cursor)
            _discover_lambda(session, account, region, cursor)
            # Extended-tier services (DynamoDB, SQS, SNS, CloudFront,
            # and 29 others) -- see apply_add_extended_service_discovery.py.
            # Each of the 33 is individually try/except-wrapped inside
            # discover_extended_services() itself, so one missing IAM
            # permission or unavailable service can never block the
            # core discoverers above or any other extended service.
            from app.collector.discovery.extended import discover_extended_services
            discover_extended_services(session, account, region, cursor)
            cursor.execute(
                "UPDATE aws_accounts SET last_discovered_at = NOW() WHERE id = %s",
                (account["id"],)
            )
            conn.commit()
            break  # success -- resource inventory succeeded; metric
            # auto-enable runs after the loop below, using its own
            # connection, so a failure there can't roll back inventory
        except Exception as e:
            conn.rollback()
            if "Deadlock" in str(e) and attempt < max_retries - 1:
                logger.warning(f"Deadlock [{account['account_name']}] retry {attempt+1}")
                time.sleep(1 + attempt)
            else:
                logger.error(f"Discovery error [{account['account_name']}]: {e}")
                try:
                    from app.collector.op_log import log_event
                    # This exact spot is the RCA-relevant one (roadmap
                    # phase 5, 2026-09-13): the 2026-08-26 incident's
                    # root cause was a discovery failure exactly like
                    # this one going unrecorded anywhere searchable,
                    # discovered only by manual investigation days later.
                    log_event(
                        "discovery_failed",
                        f"Discovery error [{account['account_name']}]: {e}",
                        severity="ERROR",
                        account_id=account["id"],
                        detail={"region": region, "attempt": attempt + 1},
                    )
                except Exception:
                    pass  # op_log's own failures are already swallowed; this is belt-and-suspenders
                break
        finally:
            cursor.close()
            conn.close()

    # After the inventory is committed: what each Lambda is triggered by and uses.
    from app.netmap.lambda_links import sync_lambda_links
    sync_lambda_links(session, account, region)

    # Status, size, creation date and real tags of each resource, for the Resources page and its reports.
    from app.inventory_details import sync_details
    sync_details(session, account, region)

    _reconcile_service_metrics(session, account, region)


# ── Main entry point ──────────────────────────────────────────

def run_discovery():
    accounts = _get_active_accounts()
    logger.info(f"Starting discovery for {len(accounts)} accounts")

    # Sequential discovery avoids DB deadlocks from concurrent upserts
    # Discovery runs every 15min so sequential is fine
    for acc in accounts:
        try:
            _discover_account(acc)
        except Exception as e:
            logger.error(f"Discovery failed [{acc['account_name']}]: {e}")

    logger.info("Discovery complete")

    # Runs after every discovery cycle, for all accounts, automatically --
    # see app.collector.integrity_check module docstring for why this
    # exists (2026-09-16 U4RAD/AuroGov Mumbai incident: a symptom-level
    # safety net for this entire bug class, not tied to any one root
    # cause). Never allowed to affect discovery's own success/failure.
    try:
        from app.collector.integrity_check import run_integrity_check
        run_integrity_check()
    except Exception as e:
        logger.error(f"Post-discovery integrity check failed: {e}")