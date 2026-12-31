# app/netmap/model.py
"""Shared shape of a network map, so the page draws AWS, Azure and GCP the same way. Pure: no cloud or database imports."""

DEFAULT_ROUTES = ("0.0.0.0/0", "::/0", "Internet")


def new_map(region=None):
    return {"region": region, "vpcs": [], "resources": [], "links": [], "warnings": []}


def new_vpc(vpc_id, name=None, cidr=None, is_default=False):
    return {"id": vpc_id, "name": name or vpc_id, "cidr": cidr, "is_default": is_default,
            "subnets": [], "route_tables": [], "gateways": [], "security_groups": []}


def resource(rid, rtype, name=None, vpc_id=None, subnet_ids=(), sg_ids=(), state=None, detail=None):
    return {"id": rid, "type": rtype, "name": name or str(rid).split("/")[-1], "vpc_id": vpc_id,
            "subnet_ids": sorted({s for s in subnet_ids if s}), "sg_ids": sorted({s for s in sg_ids if s}),
            "state": state, "detail": detail}


def exposure(routes):
    """public = default route to an internet gateway; private = default route elsewhere (NAT, firewall, transit);
    isolated = no default route."""
    defaults = [r for r in routes if r.get("destination") in DEFAULT_ROUTES]
    if any(r.get("target_kind") == "igw" for r in defaults):
        return "public"
    return "private" if defaults else "isolated"


def finish(netmap):
    """Set each subnet's exposure from its route table, drop duplicate links and self-links."""
    for vpc in netmap["vpcs"]:
        tables = {t["id"]: t for t in vpc["route_tables"]}
        for s in vpc["subnets"]:
            if not s.get("exposure"):
                s["exposure"] = exposure(tables.get(s.get("route_table_id"), {}).get("routes", []))
    seen, links = set(), []
    for link in netmap["links"]:
        key = (link["source"], link["target"])
        if link["source"] != link["target"] and key not in seen:
            seen.add(key)
            links.append(link)
    netmap["links"] = links
    netmap["warnings"] = list(dict.fromkeys(netmap["warnings"]))
    return netmap
