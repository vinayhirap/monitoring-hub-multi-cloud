"""Readable names for resource types and regions, and the tags a customer actually set. Pure: no database, no cloud."""
import json
import re

PROVIDERS = {"aws": "AWS", "azure": "Azure", "gcp": "GCP", "onprem": "On-Prem"}

# Rows CloudOps creates for its own monitoring (and network interfaces): not cloud resources, never in a resource report.
INTERNAL_TYPES = ("eni", "host", "host_agent", "netcheck", "netdevice", "synthetic_check", "cloud_cost")

SERVICES = {
    # AWS
    "ec2": ("Amazon EC2", "Instance"), "ebs": ("Amazon EBS", "Volume"), "s3": ("Amazon S3", "Bucket"),
    "logs": ("Amazon CloudWatch", "Log group"), "events": ("Amazon EventBridge", "Rule"), "kms": ("AWS KMS", "Key"),
    "certificatemanager": ("AWS Certificate Manager", "Certificate"), "natgateway": ("Amazon VPC", "NAT gateway"),
    "elb": ("Elastic Load Balancing", "Load balancer"), "backup": ("AWS Backup", "Backup vault"),
    "lambda": ("AWS Lambda", "Function"), "sns": ("Amazon SNS", "Topic"), "sqs": ("Amazon SQS", "Queue"),
    "wafv2": ("AWS WAF", "Web ACL"), "cloudfront": ("Amazon CloudFront", "Distribution"),
    "kinesis": ("Amazon Kinesis", "Data stream"), "firehose": ("Amazon Data Firehose", "Delivery stream"),
    "rds": ("Amazon RDS", "Database instance"), "dynamodb": ("Amazon DynamoDB", "Table"), "efs": ("Amazon EFS", "File system"),
    "elasticache": ("Amazon ElastiCache", "Cache cluster"), "ecs": ("Amazon ECS", "Cluster"),
    "ecs_service": ("Amazon ECS", "Service"), "eks": ("Amazon EKS", "Cluster"), "states": ("AWS Step Functions", "State machine"),
    "autoscaling": ("Amazon EC2 Auto Scaling", "Auto Scaling group"), "cognito": ("Amazon Cognito", "User pool"),
    "apigateway": ("Amazon API Gateway", "API"), "route53": ("Amazon Route 53", "Health check"),
    "opensearch": ("Amazon OpenSearch Service", "Domain"), "redshift": ("Amazon Redshift", "Cluster"),
    "documentdb": ("Amazon DocumentDB", "Cluster"), "neptune": ("Amazon Neptune", "Cluster"),
    "memorydb": ("Amazon MemoryDB", "Cluster"), "dax": ("Amazon DynamoDB", "DAX cluster"), "dms": ("AWS DMS", "Replication instance"),
    "directconnect": ("AWS Direct Connect", "Connection"), "msk": ("Amazon MSK", "Cluster"),
    # Azure
    "vm": ("Azure Virtual Machines", "Virtual machine"), "vmss": ("Azure Virtual Machines", "Scale set"),
    "managed_disk": ("Azure Disk Storage", "Managed disk"), "storage_account": ("Azure Storage", "Storage account"),
    "sql_database": ("Azure SQL", "Database"), "cosmosdb_account": ("Azure Cosmos DB", "Account"),
    "redis_cache": ("Azure Cache for Redis", "Cache"), "key_vault": ("Azure Key Vault", "Key vault"),
    "app_service": ("Azure App Service", "Web app"), "function_app": ("Azure Functions", "Function app"),
    "aks_cluster": ("Azure Kubernetes Service", "Cluster"), "load_balancer": ("Azure Load Balancer", "Load balancer"),
    "application_gateway": ("Azure Application Gateway", "Application gateway"),
    "nat_gateway": ("Azure NAT Gateway", "NAT gateway"), "network_natgateways": ("Azure NAT Gateway", "NAT gateway"),
    "network_bastionhosts": ("Azure Bastion", "Bastion host"), "network_virtualnetworks": ("Azure Virtual Network", "Virtual network"),
    "network_networksecuritygroups": ("Azure Virtual Network", "Network security group"),
    "network_publicipaddresses": ("Azure Virtual Network", "Public IP address"),
    "network_azurefirewalls": ("Azure Firewall", "Firewall"),
    # GCP
    "compute_instance": ("Compute Engine", "VM instance"), "gce_persistent_disk": ("Compute Engine", "Persistent disk"),
    "gcs_bucket": ("Cloud Storage", "Bucket"), "cloudsql_instance": ("Cloud SQL", "Instance"),
    "gke_cluster": ("Google Kubernetes Engine", "Cluster"), "cloud_run_service": ("Cloud Run", "Service"),
    "pubsub_topic": ("Pub/Sub", "Topic"), "pubsub_subscription": ("Pub/Sub", "Subscription"), "cloud_lb": ("Cloud Load Balancing", "Load balancer"),
}

REGIONS = {
    "us-east-1": "US East (N. Virginia)", "us-east-2": "US East (Ohio)", "us-west-1": "US West (N. California)",
    "us-west-2": "US West (Oregon)", "ap-south-1": "Asia Pacific (Mumbai)", "ap-south-2": "Asia Pacific (Hyderabad)",
    "ap-southeast-1": "Asia Pacific (Singapore)", "ap-southeast-2": "Asia Pacific (Sydney)", "ap-northeast-1": "Asia Pacific (Tokyo)",
    "ap-northeast-2": "Asia Pacific (Seoul)", "ap-northeast-3": "Asia Pacific (Osaka)", "ca-central-1": "Canada (Central)",
    "eu-central-1": "Europe (Frankfurt)", "eu-west-1": "Europe (Ireland)", "eu-west-2": "Europe (London)",
    "eu-west-3": "Europe (Paris)", "eu-north-1": "Europe (Stockholm)", "me-south-1": "Middle East (Bahrain)",
    "me-central-1": "Middle East (UAE)", "sa-east-1": "South America (Sao Paulo)", "af-south-1": "Africa (Cape Town)",
    "centralindia": "Central India", "southindia": "South India", "westindia": "West India", "eastus": "East US",
    "eastus2": "East US 2", "westus": "West US", "westus2": "West US 2", "centralus": "Central US",
    "northeurope": "North Europe", "westeurope": "West Europe", "southeastasia": "Southeast Asia", "eastasia": "East Asia",
    "global": "Global",
}

# For these types discovery itself stores the resource's own AWS tags, usable before the details are first collected.
_DISCOVERY_HAS_TAGS = ("ec2", "ebs", "efs", "natgateway")
_NO_STATE = (None, "", "unknown")
_HIDDEN_TAGS = {"lock_token", "acl_metric_name", "waf_rules", "cw_extra_dims", "parent_ec2"}


def service_of(resource_type):
    if resource_type in SERVICES:
        return SERVICES[resource_type]
    text = str(resource_type or "").replace("_", " ")
    if text.startswith("network "):
        return ("Azure Networking", text[8:].capitalize())
    return (text.title(), "Resource")


def region_name(code):
    return REGIONS.get(code or "global", code)


def user_tags(raw) -> dict:
    """The tags someone set in the cloud console, without CloudOps bookkeeping keys and the cloud's own aws:* tags."""
    try:
        tags = json.loads(raw) if isinstance(raw, (str, bytes)) else (raw or {})
    except ValueError:
        return {}
    if not isinstance(tags, dict):
        return {}
    return {k: v for k, v in tags.items()
            if k not in _HIDDEN_TAGS and not str(k).startswith(("_", "aws:", "hidden-")) and isinstance(v, (str, int, float)) and v != ""}


def tag_text(raw) -> str:
    return "; ".join(f"{k}={v}" for k, v in sorted(user_tags(raw).items()))


def owner_of(tags: dict) -> str:
    lowered = {str(k).lower(): v for k, v in tags.items()}
    return next((str(lowered[k]) for k in ("owner", "ownedby", "owned-by", "createdby", "created-by") if lowered.get(k)), "")


def _words(state):
    text = str(state or "").replace("_", " ").replace("-", " ").strip()
    return text[:1].upper() + text[1:].lower()


_KEY_USAGE = {"ENCRYPT_DECRYPT": "encrypt and decrypt", "SIGN_VERIFY": "sign and verify",
              "GENERATE_VERIFY_MAC": "generate and verify MAC", "KEY_AGREEMENT": "key agreement"}


def describe(row, details):
    """One database row (+ what the cloud said) -> the record shown on the page and written to the reports."""
    provider = row["provider"]
    rtype, rid = row["resource_type"], row["resource_id"]
    info = details or {}
    if "tags" in info:
        tags = user_tags(info["tags"])
        tags_known = True
    else:
        tags_known = provider != "aws" or rtype in _DISCOVERY_HAS_TAGS
        tags = user_tags(row.get("tags")) if tags_known else {}
    stored = row.get("instance_state")
    state = info.get("state") or (stored if stored not in _NO_STATE else "Active")
    service, kind = service_of(rtype)
    region = row.get("region") or "global"
    name = info.get("name") or row.get("name") or ""
    if not name or (name == rid and str(rid).startswith(("arn:", "/subscriptions/", "projects/"))):
        name = re.split(r"[/:]", str(rid).rstrip("/"))[-1]
    config = info.get("config") or ""
    for code, words in _KEY_USAGE.items():
        config = config.replace(code, words)
    if not config and provider == "azure":
        group = re.search(r"/resourceGroups/([^/]+)", str(rid), re.IGNORECASE)
        config = f"Resource group {group.group(1)}" if group else ""
    return {
        "account_id": row["account_id"], "account_name": row["account_name"], "account_ref": row.get("account_ref") or "",
        "provider": provider, "cloud": PROVIDERS.get(provider, provider),
        "resource_type": rtype, "service": service, "kind": kind, "name": name, "resource_id": rid,
        "arn": info.get("arn") or (rid if str(rid).startswith("arn:") else ""),
        "region": region, "region_name": region_name(region), "status": _words(state), "config": config,
        "created": info.get("created") or "",
        "tagged": ("Yes" if tags else "No") if tags_known else "",
        "owner": owner_of(tags), "tags": tag_text(tags),
    }
