"""
What AWS itself says about each resource: status, size / configuration, creation date, ARN and real resource tags.

Discovery only records that a resource exists, so reports had nothing truthful to print for most of them. After each
discovery run this reads the same resources again with Describe / List / Get calls (none of them billed per call apart
from a negligible number of S3 tag reads) and stores one JSON row per resource in resource_details (migration 154).

A service the role may not read is skipped and logged; the others are still recorded. Security groups are stored too
(type "security_group"): they are not inventory rows, but Security Findings uses their names.
"""
import json
import logging
from datetime import datetime, timezone

logger = logging.getLogger(__name__)


def _day(value):
    """AWS returns datetimes, epoch seconds / milliseconds or ISO strings; the report wants YYYY-MM-DD."""
    if value in (None, ""):
        return None
    if isinstance(value, datetime):
        return value.strftime("%Y-%m-%d")
    if isinstance(value, str) and not value.replace(".", "", 1).isdigit():
        return value[:10]
    number = float(value)
    return datetime.fromtimestamp(number / 1000 if number > 1e11 else number, timezone.utc).strftime("%Y-%m-%d")


def _join(*parts):
    return ", ".join(str(p) for p in parts if p not in (None, ""))


def _size(num):
    if num is None:
        return None
    for unit in ("B", "KB", "MB", "GB"):
        if num < 1024:
            return f"{num:.0f} {unit}" if unit == "B" else f"{num:.1f} {unit}"
        num /= 1024
    return f"{num:.1f} TB"


def _tags(items):
    """[{Key, Value}] or [{key, value}] or {k: v} -> {k: v}"""
    if isinstance(items, dict):
        return dict(items)
    return {t.get("Key", t.get("key")): t.get("Value", t.get("value")) for t in items or []}


def _pages(client, operation, key, **kwargs):
    if client.can_paginate(operation):
        return [x for page in client.get_paginator(operation).paginate(**kwargs) for x in page.get(key, [])]
    return getattr(client, operation)(**kwargs).get(key, [])


class _Collector:
    def __init__(self, session, region, owner):
        self.session, self.region, self.owner = session, region, owner
        self.rows: dict = {}

    def client(self, service, region=None):
        return self.session.client(service, region_name=region or self.region)

    def add(self, rtype, rid, state=None, config=None, created=None, arn=None, tags=None, name=None):
        row = {"state": state, "config": config or None, "created": _day(created), "arn": arn, "name": name}
        if tags is not None:
            row["tags"] = _tags(tags)
        self.rows[(rtype, rid)] = {k: v for k, v in row.items() if v is not None}

    def arn(self, service, resource):
        return f"arn:aws:{service}:{self.region}:{self.owner}:{resource}" if self.owner else None

    # -- one method per service ------------------------------------------------------------------------------------
    def ec2(self):
        for r in _pages(self.client("ec2"), "describe_instances", "Reservations"):
            for i in r.get("Instances", []):
                platform = i.get("PlatformDetails")
                ips = _join(i.get("PrivateIpAddress"), i.get("PublicIpAddress"))
                tags = _tags(i.get("Tags"))
                self.add("ec2", i["InstanceId"], (i.get("State") or {}).get("Name"),
                         _join(i.get("InstanceType"), platform, ips and f"IP {ips}"), i.get("LaunchTime"),
                         self.arn("ec2", f"instance/{i['InstanceId']}"), tags, tags.get("Name"))

    def ebs(self):
        for v in _pages(self.client("ec2"), "describe_volumes", "Volumes"):
            attached = next((a.get("InstanceId") for a in v.get("Attachments", []) if a.get("InstanceId")), None)
            tags = _tags(v.get("Tags"))
            self.add("ebs", v["VolumeId"], v.get("State"),
                     _join(v.get("VolumeType"), f"{v.get('Size')} GiB", "encrypted" if v.get("Encrypted") else "not encrypted",
                           attached and f"on {attached}"),
                     v.get("CreateTime"), self.arn("ec2", f"volume/{v['VolumeId']}"), tags, tags.get("Name"))

    def security_groups(self):
        for g in _pages(self.client("ec2"), "describe_security_groups", "SecurityGroups"):
            self.add("security_group", g["GroupId"], name=g.get("GroupName"), tags=g.get("Tags") or [])

    def natgateway(self):
        for g in _pages(self.client("ec2"), "describe_nat_gateways", "NatGateways"):
            ip = _join(*(a.get("PublicIp") for a in g.get("NatGatewayAddresses", [])))
            tags = _tags(g.get("Tags"))
            self.add("natgateway", g["NatGatewayId"], g.get("State"),
                     _join(g.get("ConnectivityType"), ip and f"IP {ip}", g.get("VpcId")), g.get("CreateTime"),
                     self.arn("ec2", f"natgateway/{g['NatGatewayId']}"), tags, tags.get("Name"))

    def rds(self):
        for d in _pages(self.client("rds"), "describe_db_instances", "DBInstances"):
            self.add("rds", d["DBInstanceIdentifier"], d.get("DBInstanceStatus"),
                     _join(d.get("DBInstanceClass"), f"{d.get('Engine')} {d.get('EngineVersion') or ''}".strip(),
                           d.get("AllocatedStorage") and f"{d['AllocatedStorage']} GiB", d.get("MultiAZ") and "Multi-AZ"),
                     d.get("InstanceCreateTime"), d.get("DBInstanceArn"), d.get("TagList") or [])

    def elb(self):
        for lb in _pages(self.client("elbv2"), "describe_load_balancers", "LoadBalancers"):
            self.add("elb", lb["LoadBalancerArn"], (lb.get("State") or {}).get("Code"),
                     _join(lb.get("Type"), lb.get("Scheme"), lb.get("VpcId")), lb.get("CreatedTime"), lb["LoadBalancerArn"])

    def lambda_(self):
        for f in _pages(self.client("lambda"), "list_functions", "Functions"):
            self.add("lambda", f["FunctionArn"], f.get("State") or "Active",
                     _join(f.get("Runtime") or f.get("PackageType"), f.get("MemorySize") and f"{f['MemorySize']} MB",
                           f.get("Timeout") and f"timeout {f['Timeout']}s", (f.get("VpcConfig") or {}).get("VpcId")),
                     None, f["FunctionArn"])

    def s3(self):
        s3 = self.client("s3")
        for b in s3.list_buckets().get("Buckets", []):
            try:
                tags = s3.get_bucket_tagging(Bucket=b["Name"]).get("TagSet", [])
            except Exception as e:     # an untagged bucket raises NoSuchTagSet; a denied one just has no tag column
                code = getattr(e, "response", {}).get("Error", {}).get("Code")
                tags = [] if code == "NoSuchTagSet" else None
            self.add("s3", b["Name"], "Available", None, b.get("CreationDate"), f"arn:aws:s3:::{b['Name']}", tags)

    def logs(self):
        for g in _pages(self.client("logs"), "describe_log_groups", "logGroups"):
            keep = g.get("retentionInDays")
            stored = _size(g.get("storedBytes"))
            self.add("logs", g["logGroupName"], "Active",
                     _join(f"retention {keep} days" if keep else "never expires", stored and f"{stored} stored"),
                     g.get("creationTime"), str(g.get("arn") or "").removesuffix(":*") or None)

    def kms(self):
        kms = self.client("kms")
        aliases = {a["TargetKeyId"]: a["AliasName"].removeprefix("alias/")
                   for a in _pages(kms, "list_aliases", "Aliases") if a.get("TargetKeyId")}
        for k in _pages(kms, "list_keys", "Keys"):
            try:
                m = kms.describe_key(KeyId=k["KeyId"])["KeyMetadata"]
            except Exception:
                continue
            manager = "AWS managed" if m.get("KeyManager") == "AWS" else "Customer managed"
            self.add("kms", k["KeyId"], m.get("KeyState"), _join(manager, m.get("KeyUsage")), m.get("CreationDate"),
                     m.get("Arn"), name=aliases.get(k["KeyId"]))

    def events(self):
        for r in _pages(self.client("events"), "list_rules", "Rules"):
            self.add("events", r["Name"], r.get("State"), r.get("ScheduleExpression") or "event pattern", None, r.get("Arn"))

    def certificatemanager(self):
        acm = self.client("acm")
        for c in _pages(acm, "list_certificates", "CertificateSummaryList"):
            expires = _day(c.get("NotAfter"))
            self.add("certificatemanager", c["CertificateArn"], c.get("Status"),
                     _join(c.get("Type") and c["Type"].replace("_", " ").title(), expires and f"expires {expires}",
                           None if c.get("InUse") is None else ("in use" if c["InUse"] else "not in use")),
                     c.get("CreatedAt"), c["CertificateArn"], name=c.get("DomainName"))

    def backup(self):
        for v in _pages(self.client("backup"), "list_backup_vaults", "BackupVaultList"):
            self.add("backup", v["BackupVaultName"], "Available", f"{v.get('NumberOfRecoveryPoints', 0)} recovery points",
                     v.get("CreationDate"), v.get("BackupVaultArn"))

    def sns(self):
        for t in _pages(self.client("sns"), "list_topics", "Topics"):
            arn = t["TopicArn"]
            self.add("sns", arn.split(":")[-1], "Active", None, None, arn)

    def sqs(self):
        sqs = self.client("sqs")
        for url in _pages(sqs, "list_queues", "QueueUrls"):
            try:
                a = sqs.get_queue_attributes(QueueUrl=url, AttributeNames=["All"])["Attributes"]
            except Exception:
                a = {}
            name = url.rstrip("/").split("/")[-1]
            self.add("sqs", name, "Active",
                     _join("FIFO" if name.endswith(".fifo") else "Standard",
                           a.get("MessageRetentionPeriod") and f"retention {int(a['MessageRetentionPeriod']) // 86400} days"),
                     a.get("CreatedTimestamp"), a.get("QueueArn"))

    def wafv2(self):
        for scope, region in (("REGIONAL", self.region), ("CLOUDFRONT", "us-east-1")):
            client = self.client("wafv2", region)
            for acl in client.list_web_acls(Scope=scope).get("WebACLs", []):
                self.add("wafv2", acl["Name"], "Active", f"{scope.lower()} scope", None, acl.get("ARN"))

    def cloudfront(self):
        listing = self.client("cloudfront").list_distributions().get("DistributionList", {})
        for d in listing.get("Items", []):
            self.add("cloudfront", d["Id"], d.get("Status") if d.get("Enabled") else "Disabled",
                     _join(d.get("DomainName"), d.get("PriceClass", "").replace("PriceClass_", "price class ")),
                     None, d.get("ARN"), name=_join(*(d.get("Aliases", {}).get("Items") or [])) or None)

    def kinesis(self):
        kinesis = self.client("kinesis")
        for name in _pages(kinesis, "list_streams", "StreamNames"):
            d = kinesis.describe_stream_summary(StreamName=name)["StreamDescriptionSummary"]
            self.add("kinesis", name, d.get("StreamStatus"),
                     _join(f"{d.get('OpenShardCount')} shards", f"retention {d.get('RetentionPeriodHours')} h"),
                     d.get("StreamCreationTimestamp"), d.get("StreamARN"))

    def dynamodb(self):
        ddb = self.client("dynamodb")
        for name in _pages(ddb, "list_tables", "TableNames"):
            t = ddb.describe_table(TableName=name)["Table"]
            billing = (t.get("BillingModeSummary") or {}).get("BillingMode", "PROVISIONED")
            self.add("dynamodb", name, t.get("TableStatus"),
                     _join(billing.replace("_", " ").lower(), _size(t.get("TableSizeBytes")), f"{t.get('ItemCount', 0)} items"),
                     t.get("CreationDateTime"), t.get("TableArn"))

    def efs(self):
        for f in _pages(self.client("efs"), "describe_file_systems", "FileSystems"):
            self.add("efs", f["FileSystemId"], f.get("LifeCycleState"),
                     _join(f.get("PerformanceMode"), _size((f.get("SizeInBytes") or {}).get("Value"))),
                     f.get("CreationTime"), f.get("FileSystemArn"), f.get("Tags") or [], f.get("Name"))

    def elasticache(self):
        for c in _pages(self.client("elasticache"), "describe_cache_clusters", "CacheClusters"):
            self.add("elasticache", c["CacheClusterId"], c.get("CacheClusterStatus"),
                     _join(c.get("CacheNodeType"), f"{c.get('Engine')} {c.get('EngineVersion') or ''}".strip()),
                     c.get("CacheClusterCreateTime"), c.get("ARN"))

    def eks(self):
        eks = self.client("eks")
        for name in _pages(eks, "list_clusters", "clusters"):
            c = eks.describe_cluster(name=name)["cluster"]
            self.add("eks", name, c.get("status"), _join(c.get("version") and f"Kubernetes {c['version']}"),
                     c.get("createdAt"), c.get("arn"), c.get("tags") or {})

    def ecs(self):
        ecs = self.client("ecs")
        clusters = _pages(ecs, "list_clusters", "clusterArns")
        for i in range(0, len(clusters), 100):
            for c in ecs.describe_clusters(clusters=clusters[i:i + 100]).get("clusters", []):
                self.add("ecs", c["clusterArn"], c.get("status"),
                         _join(f"{c.get('activeServicesCount', 0)} services", f"{c.get('runningTasksCount', 0)} running tasks"),
                         None, c["clusterArn"])
        for cluster in clusters:
            services = _pages(ecs, "list_services", "serviceArns", cluster=cluster)
            for i in range(0, len(services), 10):
                for s in ecs.describe_services(cluster=cluster, services=services[i:i + 10]).get("services", []):
                    self.add("ecs_service", s["serviceArn"], s.get("status"),
                             _join(s.get("launchType"), f"{s.get('runningCount', 0)} of {s.get('desiredCount', 0)} tasks running"),
                             s.get("createdAt"), s["serviceArn"])

    def autoscaling(self):
        for g in _pages(self.client("autoscaling"), "describe_auto_scaling_groups", "AutoScalingGroups"):
            self.add("autoscaling", g["AutoScalingGroupName"], "Active",
                     f"min {g.get('MinSize')}, desired {g.get('DesiredCapacity')}, max {g.get('MaxSize')}",
                     g.get("CreatedTime"), g.get("AutoScalingGroupARN"), g.get("Tags") or [])

    def states(self):
        for m in _pages(self.client("stepfunctions"), "list_state_machines", "stateMachines"):
            self.add("states", m["stateMachineArn"], "Active", str(m.get("type", "")).title(), m.get("creationDate"), m["stateMachineArn"])

    def tagging(self):
        """One call for the tags of everything else in the region, matched on ARN."""
        by_arn = {m["ResourceARN"]: m.get("Tags", [])
                  for m in _pages(self.client("resourcegroupstaggingapi"), "get_resources", "ResourceTagMappingList")}
        for row in self.rows.values():
            arn = row.get("arn")
            if arn and "tags" not in row and arn.startswith(("arn:aws:sns", "arn:aws:sqs", "arn:aws:lambda", "arn:aws:logs",
                    "arn:aws:elasticloadbalancing", "arn:aws:kms", "arn:aws:events", "arn:aws:acm", "arn:aws:backup",
                    "arn:aws:kinesis", "arn:aws:dynamodb", "arn:aws:elasticache", "arn:aws:ecs", "arn:aws:states",
                    "arn:aws:wafv2")) and f":{self.region}:" in arn:
                row["tags"] = _tags(by_arn.get(arn, []))


SERVICES = ("ec2", "ebs", "security_groups", "natgateway", "rds", "elb", "lambda_", "s3", "logs", "kms", "events",
            "certificatemanager", "backup", "sns", "sqs", "wafv2", "cloudfront", "kinesis", "dynamodb", "efs",
            "elasticache", "eks", "ecs", "autoscaling", "states", "tagging")


def collect(session, region, owner=None):
    """{(resource_type, resource_id): details} for one account and region, plus the services that could not be read."""
    c = _Collector(session, region, owner)
    failed = []
    for name in SERVICES:
        try:
            getattr(c, name)()
        except Exception as e:
            code = getattr(e, "response", {}).get("Error", {}).get("Code", type(e).__name__)
            failed.append(f"{name.rstrip('_')}: {code}")
    return c.rows, failed


def sync_details(session, account, region):
    """Collect and store. Never raises: a missing table or a denied call must not affect discovery."""
    try:
        from app.db import get_connection
        rows, failed = collect(session, region, account.get("account_id"))
        if failed:
            logger.info("Resource details not read for %s / %s: %s", account.get("account_name"), region, ", ".join(failed))
        conn = get_connection(); cur = conn.cursor()
        try:
            for (rtype, rid), details in rows.items():
                cur.execute("""
                    INSERT INTO resource_details (aws_account_id, resource_type, resource_id, details, updated_at)
                    VALUES (%s, %s, %s, %s, UTC_TIMESTAMP())
                    ON DUPLICATE KEY UPDATE details = VALUES(details), updated_at = VALUES(updated_at)
                """, (account["id"], rtype, rid[:500], json.dumps(details, default=str)))
            cur.execute("DELETE FROM resource_details WHERE aws_account_id = %s AND updated_at < UTC_TIMESTAMP() - INTERVAL 3 DAY",
                        (account["id"],))
            conn.commit()
        finally:
            cur.close(); conn.close()
        return len(rows), failed
    except Exception as e:
        logger.warning("Resource details sync failed for %s: %s", account.get("account_name"), e)
        return 0, [str(e)]
