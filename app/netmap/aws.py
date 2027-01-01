# app/netmap/aws.py
"""AWS network map for one account/region. Describe/List calls only (not billed). A denied call becomes a warning on the
page and the rest of the map is still drawn."""
from app.netmap import lambda_links
from app.netmap.model import finish, new_map, new_vpc, resource


def _name(item, fallback=None):
    return next((t["Value"] for t in item.get("Tags") or [] if t["Key"] == "Name" and t["Value"]), fallback)


def _pages(client, operation, key, **kwargs):
    if client.can_paginate(operation):
        return [x for page in client.get_paginator(operation).paginate(**kwargs) for x in page.get(key, [])]
    return getattr(client, operation)(**kwargs).get(key, [])


_ROUTE_TARGETS = (("NatGatewayId", "natgw"), ("TransitGatewayId", "tgw"), ("VpcPeeringConnectionId", "peering"),
                  ("EgressOnlyInternetGatewayId", "eigw"), ("InstanceId", "instance"), ("NetworkInterfaceId", "eni"),
                  ("CarrierGatewayId", "carrier"), ("LocalGatewayId", "local_gateway"), ("CoreNetworkArn", "core_network"))


def parse_route(r):
    destination = r.get("DestinationCidrBlock") or r.get("DestinationIpv6CidrBlock") or r.get("DestinationPrefixListId")
    target, kind = next(((r[k], kind) for k, kind in _ROUTE_TARGETS if r.get(k)), (None, None))
    gateway = r.get("GatewayId")
    if not target and gateway:
        kind = "local" if gateway == "local" else {"igw": "igw", "vgw": "vgw", "vpce": "endpoint"}.get(gateway.split("-")[0], "gateway")
        target = gateway
    return {"destination": destination, "target": target, "target_kind": kind, "state": r.get("State")}


def _rule_text(rule):
    proto = rule.get("IpProtocol")
    lo, hi = rule.get("FromPort"), rule.get("ToPort")
    ports = "all traffic" if proto == "-1" else f"{proto} {lo}" + (f"-{hi}" if hi != lo else "")
    sources = [x["CidrIp"] for x in rule.get("IpRanges", [])] + [x["CidrIpv6"] for x in rule.get("Ipv6Ranges", [])] \
        + [x["GroupId"] for x in rule.get("UserIdGroupPairs", [])] + [x["PrefixListId"] for x in rule.get("PrefixListIds", [])]
    return f"{ports} from {', '.join(sources) or 'nowhere'}"


def build(session, region, known):
    """known: {resource_id: (type, name)} from CloudOps' inventory, used to name link ends that are not in a VPC."""
    out = new_map(region)

    def safe(label, fn, default=None):
        try:
            return fn()
        except Exception as e:
            code = getattr(e, "response", {}).get("Error", {}).get("Code", type(e).__name__)
            out["warnings"].append(f"{label}: {code}")
            return [] if default is None else default

    ec2 = session.client("ec2", region_name=region)
    vpcs = {v["VpcId"]: new_vpc(v["VpcId"], _name(v), v.get("CidrBlock"), v.get("IsDefault", False))
            for v in safe("VPCs", lambda: _pages(ec2, "describe_vpcs", "Vpcs"))}
    subnet_vpc = {}
    for s in safe("Subnets", lambda: _pages(ec2, "describe_subnets", "Subnets")):
        if s["VpcId"] in vpcs:
            subnet_vpc[s["SubnetId"]] = s["VpcId"]
            vpcs[s["VpcId"]]["subnets"].append({"id": s["SubnetId"], "name": _name(s, s["SubnetId"]), "cidr": s.get("CidrBlock"),
                                                "az": s.get("AvailabilityZone"), "route_table_id": None, "nacl_id": None,
                                                "exposure": None})
    explicit, main = {}, {}
    for t in safe("Route tables", lambda: _pages(ec2, "describe_route_tables", "RouteTables")):
        if t["VpcId"] not in vpcs:
            continue
        is_main = False
        for a in t.get("Associations", []):
            if a.get("Main"):
                is_main, main[t["VpcId"]] = True, t["RouteTableId"]
            if a.get("SubnetId"):
                explicit[a["SubnetId"]] = t["RouteTableId"]
        vpcs[t["VpcId"]]["route_tables"].append({"id": t["RouteTableId"], "name": _name(t, t["RouteTableId"]), "main": is_main,
                                                 "routes": [parse_route(r) for r in t.get("Routes", [])]})
    nacls = {a["SubnetId"]: n["NetworkAclId"] for n in safe("Network ACLs", lambda: _pages(ec2, "describe_network_acls", "NetworkAcls"))
             for a in n.get("Associations", [])}
    for vpc_id, vpc in vpcs.items():
        for s in vpc["subnets"]:
            s["route_table_id"] = explicit.get(s["id"]) or main.get(vpc_id)
            s["nacl_id"] = nacls.get(s["id"])

    def gateway(vpc_id, gid, kind, name=None, subnet_id=None, detail=None):
        if vpc_id in vpcs:
            vpcs[vpc_id]["gateways"].append({"id": gid, "kind": kind, "name": name or gid, "subnet_id": subnet_id, "detail": detail})

    for g in safe("Internet gateways", lambda: _pages(ec2, "describe_internet_gateways", "InternetGateways")):
        for a in g.get("Attachments", []):
            gateway(a.get("VpcId"), g["InternetGatewayId"], "igw", _name(g))
    for g in safe("Egress-only gateways", lambda: _pages(ec2, "describe_egress_only_internet_gateways", "EgressOnlyInternetGateways")):
        for a in g.get("Attachments", []):
            gateway(a.get("VpcId"), g["EgressOnlyInternetGatewayId"], "eigw", _name(g))
    for g in safe("NAT gateways", lambda: _pages(ec2, "describe_nat_gateways", "NatGateways")):
        if g.get("State") != "deleted":
            ips = ", ".join(a["PublicIp"] for a in g.get("NatGatewayAddresses", []) if a.get("PublicIp"))
            gateway(g.get("VpcId"), g["NatGatewayId"], "natgw", _name(g), g.get("SubnetId"), ips or g.get("ConnectivityType"))
    for g in safe("VPN gateways", lambda: _pages(ec2, "describe_vpn_gateways", "VpnGateways")):
        for a in g.get("VpcAttachments", []):
            if a.get("State") == "attached":
                gateway(a.get("VpcId"), g["VpnGatewayId"], "vgw", _name(g))
    for p in safe("VPC peering", lambda: _pages(ec2, "describe_vpc_peering_connections", "VpcPeeringConnections")):
        if (p.get("Status") or {}).get("Code") == "active":
            a, b = p.get("AccepterVpcInfo", {}), p.get("RequesterVpcInfo", {})
            gateway(a.get("VpcId"), p["VpcPeeringConnectionId"], "peering", _name(p), None, f"to {b.get('VpcId')} {b.get('CidrBlock') or ''}")
            gateway(b.get("VpcId"), p["VpcPeeringConnectionId"], "peering", _name(p), None, f"to {a.get('VpcId')} {a.get('CidrBlock') or ''}")
    for t in safe("Transit gateway attachments", lambda: _pages(ec2, "describe_transit_gateway_vpc_attachments", "TransitGatewayVpcAttachments")):
        if t.get("State") == "available":
            gateway(t.get("VpcId"), t["TransitGatewayId"], "tgw", _name(t))
    for e in safe("VPC endpoints", lambda: _pages(ec2, "describe_vpc_endpoints", "VpcEndpoints")):
        gateway(e.get("VpcId"), e["VpcEndpointId"], "endpoint", str(e.get("ServiceName", "")).split(".")[-1], None, e.get("VpcEndpointType"))
    for g in safe("Security groups", lambda: _pages(ec2, "describe_security_groups", "SecurityGroups")):
        if g.get("VpcId") in vpcs:
            vpcs[g["VpcId"]]["security_groups"].append({"id": g["GroupId"], "name": g.get("GroupName"),
                                                        "rules": [_rule_text(r) for r in g.get("IpPermissions", [])]})
    out["vpcs"] = list(vpcs.values())
    res, links = out["resources"], out["links"]

    def vpc_of(subnet_ids):
        return next((subnet_vpc[s] for s in subnet_ids if s in subnet_vpc), None)

    for r in safe("EC2 instances", lambda: _pages(ec2, "describe_instances", "Reservations")):
        for i in r.get("Instances", []):
            state = (i.get("State") or {}).get("Name")
            if state != "terminated":
                res.append(resource(i["InstanceId"], "ec2", _name(i), i.get("VpcId"), [i.get("SubnetId")],
                                    [g["GroupId"] for g in i.get("SecurityGroups", [])], state,
                                    " / ".join(x for x in (i.get("PrivateIpAddress"), i.get("PublicIpAddress")) if x),
                                    public=i.get("PublicIpAddress")))

    elbv2 = session.client("elbv2", region_name=region)
    groups = safe("Target groups", lambda: _pages(elbv2, "describe_target_groups", "TargetGroups"))
    for lb in safe("Load balancers", lambda: _pages(elbv2, "describe_load_balancers", "LoadBalancers")):
        subnets = [z.get("SubnetId") for z in lb.get("AvailabilityZones", [])]
        res.append(resource(lb["LoadBalancerArn"], "elb", lb["LoadBalancerName"], lb.get("VpcId"), subnets,
                            lb.get("SecurityGroups", []), (lb.get("State") or {}).get("Code"),
                            f"{lb.get('Type')} {lb.get('Scheme')}", public=lb.get("Scheme") == "internet-facing"))
    group_lbs = {}
    for tg in groups:
        arns = tg.get("LoadBalancerArns", [])
        group_lbs[tg["TargetGroupArn"]] = arns
        if not arns:
            continue
        health = safe("Target health", lambda: _pages(elbv2, "describe_target_health", "TargetHealthDescriptions",
                                                      TargetGroupArn=tg["TargetGroupArn"]))
        for h in health:
            for arn in arns:
                if tg.get("TargetType") in ("instance", "lambda"):
                    links.append({"source": arn, "target": lambda_links.function_arn(h["Target"]["Id"]), "label": "routes to"})

    lmb = session.client("lambda", region_name=region)
    functions = safe("Lambda functions", lambda: _pages(lmb, "list_functions", "Functions"))
    for f in functions:
        cfg = f.get("VpcConfig") or {}
        res.append(resource(f["FunctionArn"], "lambda", f["FunctionName"], cfg.get("VpcId") or None, cfg.get("SubnetIds", []),
                            cfg.get("SecurityGroupIds", []), None, f.get("Runtime")))
    for m in safe("Lambda event sources", lambda: _pages(lmb, "list_event_source_mappings", "EventSourceMappings")):
        arn, target = m.get("EventSourceArn"), m.get("FunctionArn")
        if arn and target:
            source = next((c for c in lambda_links.source_candidates(arn) if c in known), arn)
            links.append({"source": source, "target": lambda_links.function_arn(target), "label": "event source"})

    rds = session.client("rds", region_name=region)
    for db in safe("RDS", lambda: _pages(rds, "describe_db_instances", "DBInstances")):
        group = db.get("DBSubnetGroup") or {}
        res.append(resource(db["DBInstanceIdentifier"], "rds", db["DBInstanceIdentifier"], group.get("VpcId"),
                            [s["SubnetIdentifier"] for s in group.get("Subnets", [])],
                            [g["VpcSecurityGroupId"] for g in db.get("VpcSecurityGroups", [])],
                            db.get("DBInstanceStatus"), db.get("Engine"), public=db.get("PubliclyAccessible")))

    cache = session.client("elasticache", region_name=region)
    cache_groups = {g["CacheSubnetGroupName"]: g for g in
                    safe("ElastiCache subnet groups", lambda: _pages(cache, "describe_cache_subnet_groups", "CacheSubnetGroups"))}
    for c in safe("ElastiCache", lambda: _pages(cache, "describe_cache_clusters", "CacheClusters")):
        group = cache_groups.get(c.get("CacheSubnetGroupName"), {})
        res.append(resource(c["CacheClusterId"], "elasticache", c["CacheClusterId"], group.get("VpcId"),
                            [s["SubnetIdentifier"] for s in group.get("Subnets", [])],
                            [g["SecurityGroupId"] for g in c.get("SecurityGroups", [])], c.get("CacheClusterStatus"), c.get("Engine")))

    efs = session.client("efs", region_name=region)
    for fs in safe("EFS", lambda: _pages(efs, "describe_file_systems", "FileSystems")):
        mounts = safe("EFS mount targets", lambda: _pages(efs, "describe_mount_targets", "MountTargets", FileSystemId=fs["FileSystemId"]))
        res.append(resource(fs["FileSystemId"], "efs", fs.get("Name"), next((m.get("VpcId") for m in mounts), None),
                            [m.get("SubnetId") for m in mounts], [], fs.get("LifeCycleState")))

    ecs = session.client("ecs", region_name=region)
    for cluster in safe("ECS clusters", lambda: _pages(ecs, "list_clusters", "clusterArns")):
        arns = safe("ECS services", lambda: _pages(ecs, "list_services", "serviceArns", cluster=cluster))
        for i in range(0, len(arns), 10):
            chunk = arns[i:i + 10]
            for s in safe("ECS service detail", lambda: ecs.describe_services(cluster=cluster, services=chunk).get("services", [])):
                cfg = (s.get("networkConfiguration") or {}).get("awsvpcConfiguration") or {}
                res.append(resource(s["serviceArn"], "ecs_service", s["serviceName"], vpc_of(cfg.get("subnets", [])),
                                    cfg.get("subnets", []), cfg.get("securityGroups", []), s.get("status")))
                for lb in s.get("loadBalancers", []):
                    for arn in group_lbs.get(lb.get("targetGroupArn"), []):
                        links.append({"source": arn, "target": s["serviceArn"], "label": "routes to"})

    eks = session.client("eks", region_name=region)
    for name in safe("EKS", lambda: _pages(eks, "list_clusters", "clusters")):
        c = safe("EKS detail", lambda: eks.describe_cluster(name=name)["cluster"], default={})
        cfg = c.get("resourcesVpcConfig") or {}
        res.append(resource(name, "eks", name, cfg.get("vpcId"), cfg.get("subnetIds", []), cfg.get("securityGroupIds", []), c.get("status")))

    ids = {r["id"] for r in res}
    lookup = dict(known)
    lookup.update({r["id"]: (r["type"], r["name"]) for r in res})
    types = {rid: t for rid, (t, _n) in lookup.items()}
    triggers, uses, _complete, problem = safe("Lambda links", lambda: lambda_links.collect(session, region, functions, types),
                                              default=([], [], False, None))
    if problem:
        out["warnings"].append(problem)
    links += [{"source": s, "target": t, "label": "triggers"} for s, t in triggers]
    links += [{"source": s, "target": t, "label": "uses"} for s, t in uses]
    for link in list(links):                      # link ends outside any VPC (queues, buckets, APIs) still get a card
        for rid in (link["source"], link["target"]):
            if rid not in ids:
                rtype, name = lookup.get(rid, ("external", None))
                res.append(resource(rid, rtype, name))
                ids.add(rid)
    return finish(out)
