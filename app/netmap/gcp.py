# app/netmap/gcp.py
"""GCP network map. Routes and firewall rules belong to the whole VPC network (not a subnet), so each network has one
route table that all its subnets use. Cloud NAT appears as a gateway on the network."""
from app.netmap.model import finish, new_map, new_vpc, resource


def _tail(url):
    return str(url or "").rstrip("/").split("/")[-1]


def build(creds, project_id):
    from google.cloud import compute_v1, container_v1

    out = new_map()

    def safe(label, fn):
        try:
            return list(fn())
        except Exception as e:
            out["warnings"].append(f"{label}: {type(e).__name__}")
            return []

    def aggregated(client_class, field):
        client = client_class(credentials=creds)
        return [x for _scope, resp in client.aggregated_list(project=project_id) for x in getattr(resp, field)]

    nets = {n.name: new_vpc(f"projects/{project_id}/global/networks/{n.name}", n.name, n.I_pv4_range or None)
            for n in safe("Networks", lambda: compute_v1.NetworksClient(credentials=creds).list(project=project_id))}
    out["vpcs"] = list(nets.values())
    subnet_net, internet_facing = {}, set()
    for name, vpc in nets.items():
        vpc["route_tables"].append({"id": f"{vpc['id']}#routes", "name": f"{name} routes", "main": True, "routes": []})
    for s in safe("Subnetworks", lambda: aggregated(compute_v1.SubnetworksClient, "subnetworks")):
        vpc = nets.get(_tail(s.network))
        if vpc:
            sid = f"{_tail(s.region)}/{s.name}"
            subnet_net[sid] = vpc["id"]
            vpc["subnets"].append({"id": sid, "name": s.name, "cidr": s.ip_cidr_range, "az": _tail(s.region),
                                   "route_table_id": f"{vpc['id']}#routes", "nacl_id": None, "exposure": None})
    for r in safe("Routes", lambda: compute_v1.RoutesClient(credentials=creds).list(project=project_id)):
        vpc = nets.get(_tail(r.network))
        if not vpc:
            continue
        if r.next_hop_gateway.endswith("default-internet-gateway"):
            target, kind = f"{vpc['id']}#internet", "igw"
            if not any(g["id"] == target for g in vpc["gateways"]):
                vpc["gateways"].append({"id": target, "kind": "igw", "name": "default-internet-gateway", "subnet_id": None, "detail": None})
        elif r.next_hop_peering:
            target, kind = r.next_hop_peering, "peering"
        elif r.next_hop_vpn_tunnel:
            target, kind = _tail(r.next_hop_vpn_tunnel), "vgw"
        elif r.next_hop_instance or r.next_hop_ip:
            target, kind = _tail(r.next_hop_instance) or r.next_hop_ip, "appliance"
        else:
            target, kind = "local", "local"
        vpc["route_tables"][0]["routes"].append({"destination": r.dest_range, "target": target, "target_kind": kind, "state": None})
    for router in safe("Cloud Routers / NAT", lambda: aggregated(compute_v1.RoutersClient, "routers")):
        vpc = nets.get(_tail(router.network))
        for nat in router.nats if vpc else []:
            gid = f"{router.name}/{nat.name}"
            vpc["gateways"].append({"id": gid, "kind": "natgw", "name": nat.name, "subnet_id": None, "detail": _tail(router.region)})
            vpc["route_tables"][0]["routes"].append({"destination": "Cloud NAT", "target": gid, "target_kind": "natgw", "state": None})
    for f in safe("Firewall rules", lambda: compute_v1.FirewallsClient(credentials=creds).list(project=project_id)):
        vpc = nets.get(_tail(f.network))
        if vpc and not f.disabled:
            allowed = ", ".join(f"{a.I_p_protocol} {','.join(a.ports)}".strip() for a in f.allowed) or "deny rule"
            vpc["security_groups"].append({"id": f"{vpc['id']}#fw/{f.name}", "name": f.name,
                                           "rules": [f"{f.direction} {allowed} from {', '.join(f.source_ranges) or 'tags'}"]})
    for i in safe("Instances", lambda: aggregated(compute_v1.InstancesClient, "instances")):
        subnets = [f"{_tail(n.subnetwork.split('/subnetworks/')[0])}/{_tail(n.subnetwork)}" for n in i.network_interfaces if n.subnetwork]
        addresses = [n.network_i_p for n in i.network_interfaces] + [a.nat_i_p for n in i.network_interfaces for a in n.access_configs]
        if any(a.nat_i_p for n in i.network_interfaces for a in n.access_configs):
            internet_facing.update(subnets)
        out["resources"].append(resource(f"projects/{project_id}/zones/{_tail(i.zone)}/instances/{i.name}", "compute_instance", i.name,
                                         next((subnet_net[s] for s in subnets if s in subnet_net), None), subnets, [], i.status,
                                         " / ".join(filter(None, addresses))))
    for c in safe("GKE clusters", lambda: container_v1.ClusterManagerClient(credentials=creds)
                  .list_clusters(parent=f"projects/{project_id}/locations/-").clusters):
        sid = next((s for s in subnet_net if s.endswith("/" + c.subnetwork) and c.location.startswith(s.split("/")[0])), None)
        out["resources"].append(resource(f"projects/{project_id}/locations/{c.location}/clusters/{c.name}", "gke_cluster", c.name,
                                         subnet_net.get(sid), [sid], [], c.status.name))
    finish(out)
    for vpc in out["vpcs"]:                       # public only where something in the subnet has an external IP
        for s in vpc["subnets"]:
            s["exposure"] = "public" if s["id"] in internet_facing else "private"
    return out
