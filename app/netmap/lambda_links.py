# app/netmap/lambda_links.py
"""
What a Lambda function is wired to, beyond event source mappings:
  * triggers -- services allowed to invoke it, from its resource policy (API Gateway, S3, SNS, EventBridge, ALB, ...)
  * uses     -- queues, topics, tables, buckets and databases it names in its environment variables
Environment variable VALUES are only compared against known resources. They are never stored, logged or returned.
"""
import json
import logging

logger = logging.getLogger(__name__)

MAX_POLICY_LOOKUPS = 300
DATA_TYPES = ("sqs", "sns", "dynamodb", "s3", "rds")


def policy_source_arns(policy_text):
    """[(principal service, source ARN)] from a Lambda resource policy document."""
    try:
        statements = json.loads(policy_text).get("Statement", [])
    except (TypeError, ValueError, AttributeError):
        return []
    out = []
    for st in statements:
        if st.get("Effect") != "Allow":
            continue
        principal = st.get("Principal")
        service = principal.get("Service") if isinstance(principal, dict) else None
        for op in (st.get("Condition") or {}).values():
            for key, value in op.items():
                if key.lower() == "aws:sourcearn":
                    for arn in value if isinstance(value, list) else [value]:
                        out.append((service, arn))
    return out


def function_arn(arn):
    """Drop a version / alias qualifier, so 'fn:live' is the same card as 'fn'."""
    parts = str(arn).split(":")
    return ":".join(parts[:7]) if len(parts) > 7 and parts[2] == "lambda" else arn


def source_candidates(arn, api_names=None):
    """Ids CloudOps may have stored for a source ARN: the ARN itself, its parts, or an API's name."""
    parts = str(arn).split(":", 5)
    if len(parts) < 6:
        return [arn]
    service, tail = parts[2], parts[5]
    if service == "execute-api":
        api_id = tail.split("/")[0]
        return [n for n in ((api_names or {}).get(api_id), api_id) if n]
    if service == "dynamodb" and tail.startswith("table/"):     # table or stream ARN
        return [arn, tail.split("/")[1]]
    if service == "events":                       # rule/<bus>/<name> or rule/<name>
        return [arn, tail.split("/")[-1]]
    if service == "elasticloadbalancing":         # the policy names the target group, not the load balancer
        return [arn]
    return [arn, tail, tail.split("/")[0], tail.split(":")[0], tail.split("/")[-1]]


def env_references(env, known):
    """known: {resource_id: resource_type}. -> resource ids this function's environment points at."""
    found = set()
    for value in (env or {}).values():
        value = str(value or "").strip()
        if not value:
            continue
        if value in known and known[value] in DATA_TYPES:
            found.add(value)
        tail = value.rstrip("/").split("/")[-1].split(":")[-1]
        if (value.startswith("https://sqs.") or ":sqs:" in value) and known.get(tail) == "sqs":
            found.add(tail)
        if ":sns:" in value and known.get(tail) == "sns":
            found.add(tail)
        if ":table/" in value:
            table = value.split(":table/", 1)[1].split("/")[0]
            if known.get(table) == "dynamodb":
                found.add(table)
        if ".rds.amazonaws.com" in value:
            host = value.split(".rds.amazonaws.com")[0].split("@")[-1].split("//")[-1]
            identifier = host.split(".")[0]
            if known.get(identifier) == "rds":
                found.add(identifier)
    return sorted(found)


def api_gateway_names(session, region):
    """{api id: name} for REST and HTTP APIs (CloudOps stores APIs by name, policies name them by id)."""
    names = {}
    try:
        for page in session.client("apigateway", region_name=region).get_paginator("get_rest_apis").paginate():
            names.update({a["id"]: a["name"] for a in page.get("items", [])})
    except Exception as e:
        logger.debug(f"REST API names unavailable: {e}")
    try:
        items = session.client("apigatewayv2", region_name=region).get_apis().get("Items", [])
        names.update({a["ApiId"]: a["Name"] for a in items})
    except Exception as e:
        logger.debug(f"HTTP API names unavailable: {e}")
    return names


def collect(session, region, functions, known):
    """functions: list_functions items. -> (trigger pairs, use pairs, complete, denied_message).
    complete is False when a policy lookup failed for a reason other than "this function has no policy"."""
    lmb = session.client("lambda", region_name=region)
    api_names = api_gateway_names(session, region)
    triggers, uses, complete, problem = [], [], True, None
    for i, fn in enumerate(functions):
        arn = fn["FunctionArn"]
        uses += [(arn, rid) for rid in env_references((fn.get("Environment") or {}).get("Variables"), known)]
        if i >= MAX_POLICY_LOOKUPS:
            complete, problem = False, f"Triggers were read for the first {MAX_POLICY_LOOKUPS} Lambda functions only"
            continue
        if problem and "AccessDenied" in problem:
            continue
        try:
            policy = lmb.get_policy(FunctionName=arn)["Policy"]
        except Exception as e:
            code = getattr(e, "response", {}).get("Error", {}).get("Code", type(e).__name__)
            if code != "ResourceNotFoundException":
                complete, problem = False, f"Lambda triggers: {code} on lambda:GetPolicy"
            continue
        for _service, source_arn in policy_source_arns(policy):
            match = next((c for c in source_candidates(source_arn, api_names) if c in known), None)
            if match:
                triggers.append((match, arn))
    return triggers, uses, complete, problem


def sync_lambda_links(session, account, region):
    """Called after AWS discovery: writes 'triggers' and 'uses' edges for the request-path view."""
    from app.db import get_connection
    from app.topology_sync import sync_auto_edges
    try:
        lmb = session.client("lambda", region_name=region)
        functions = [f for p in lmb.get_paginator("list_functions").paginate() for f in p.get("Functions", [])]
        if not functions:
            return
        conn = get_connection(); cur = conn.cursor(dictionary=True)
        try:
            cur.execute("SELECT resource_id, resource_type FROM resources WHERE aws_account_id = %s", (account["id"],))
            known = {r["resource_id"]: r["resource_type"] for r in cur.fetchall()}
        finally:
            cur.close(); conn.close()
        triggers, uses, complete, problem = collect(session, region, functions, known)
        if problem:
            logger.warning(f"  {problem} [{account['account_name']}/{region}]")
        if complete:                              # a partial answer would prune real edges
            sync_auto_edges(account["id"], "triggers", triggers)
        sync_auto_edges(account["id"], "uses", uses)
    except Exception as e:
        logger.warning(f"  Lambda link sync failed [{account['account_name']}/{region}]: {e}")
