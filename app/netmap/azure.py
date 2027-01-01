# app/netmap/azure.py
"""Azure network map: VNets, subnets, route tables, NAT gateways, NSGs and what sits in each subnet. Management-plane
list calls only. ARM ids are case-insensitive, so every reference is matched lower-cased."""
from app.netmap.model import finish, new_map, new_vpc, resource


def _low(obj):
    return (getattr(obj, "id", None) or "").lower()


def _tail(rid):
    return str(rid).rstrip("/").split("/")[-1]


def build(cred, subscription_id):
    from azure.mgmt.compute import ComputeManagementClient
    from azure.mgmt.network import NetworkManagementClient
    from azure.mgmt.web import WebSiteManagementClient

    out = new_map()
    out["storage_links"] = []       # VM -> managed disk: for the Application flow view, not drawn on the network map
    net = NetworkManagementClient(cred, subscription_id)

    def safe(label, fn):
        try:
            return list(fn())
        except Exception as e:
            out["warnings"].append(f"{label}: {type(e).__name__}")
            return []

    tables = {_low(t): t for t in safe("Route tables", net.route_tables.list_all)}
    nats = {_low(n): n for n in safe("NAT gateways", net.nat_gateways.list_all)}
    nsgs = {_low(g): g for g in safe("Network security groups", net.network_security_groups.list_all)}
    public_ips = {_low(p): p.ip_address for p in safe("Public IPs", net.public_ip_addresses.list_all)}

    subnet_vpc, ids, internet_facing = {}, {}, set()
    kinds = {"Internet": "igw", "VirtualNetworkGateway": "vgw", "VirtualAppliance": "appliance", "VnetLocal": "local", "None": "blackhole"}
    for v in safe("Virtual networks", net.virtual_networks.list_all):
        space = v.address_space.address_prefixes if v.address_space else []
        vpc = new_vpc(v.id, v.name, ", ".join(space or []))
        out["vpcs"].append(vpc)
        used_tables, used_nsgs = set(), set()
        for s in v.subnets or []:
            subnet_vpc[_low(s)] = v.id
            ids[_low(s)] = s.id
            rt = tables.get(_low(s.route_table)) if s.route_table else None
            nat = nats.get(_low(s.nat_gateway)) if s.nat_gateway else None
            nsg = nsgs.get(_low(s.network_security_group)) if s.network_security_group else None
            if nsg and nsg.id not in used_nsgs:
                used_nsgs.add(nsg.id)
                vpc["security_groups"].append({"id": nsg.id, "name": nsg.name, "rules": [
                    f"{r.direction} {r.access} {r.protocol} {r.destination_port_range or ','.join(r.destination_port_ranges or [])} "
                    f"from {r.source_address_prefix or ','.join(r.source_address_prefixes or [])}" for r in nsg.security_rules or []]})
            # Azure has no explicit table for system routes: a subnet without one gets a per-subnet entry so the NAT
            # gateway (attached to the subnet, not routed) still shows on its path.
            routes = [{"destination": r.address_prefix, "target": r.next_hop_ip_address or r.next_hop_type,
                       "target_kind": kinds.get(r.next_hop_type, "gateway"), "state": None} for r in (rt.routes or [])] if rt else []
            if nat:
                # A custom 0.0.0.0/0 route to an appliance or VPN gateway wins over the subnet's NAT gateway.
                if not any(r["destination"] == "0.0.0.0/0" and r["target_kind"] in ("appliance", "vgw", "blackhole") for r in routes):
                    routes.append({"destination": "0.0.0.0/0", "target": nat.id, "target_kind": "natgw", "state": None})
                if not any(g["id"] == nat.id for g in vpc["gateways"]):
                    addresses = ", ".join(filter(None, (public_ips.get(_low(p)) for p in nat.public_ip_addresses or [])))
                    vpc["gateways"].append({"id": nat.id, "kind": "natgw", "name": nat.name, "subnet_id": None, "detail": addresses})
            table_id = None
            if rt or nat:
                table_id = f"{s.id}#routes"
                if table_id not in used_tables:
                    used_tables.add(table_id)
                    vpc["route_tables"].append({"id": table_id, "name": rt.name if rt else f"{s.name} (NAT)", "main": False, "routes": routes})
            cidr = s.address_prefix or ", ".join(s.address_prefixes or [])
            vpc["subnets"].append({"id": s.id, "name": s.name, "cidr": cidr, "az": None, "route_table_id": table_id, "nacl_id": None,
                                   "exposure": "private" if nat else None, "nsg_id": nsg.id if nsg else None})
        for p in v.virtual_network_peerings or []:
            remote = p.remote_virtual_network.id if p.remote_virtual_network else None
            vpc["gateways"].append({"id": p.id, "kind": "peering", "name": p.name, "subnet_id": None,
                                    "detail": f"to {_tail(remote)} ({p.peering_state})"})

    def place(rid, rtype, name, subnet_refs, sg_refs=(), state=None, detail=None, public=False):
        subnets = [ids.get(s.lower(), s) for s in subnet_refs if s]
        vpc_id = next((subnet_vpc[s.lower()] for s in subnets if s.lower() in subnet_vpc), None)
        subnet_nsgs = [s.get("nsg_id") for v in out["vpcs"] for s in v["subnets"] if s["id"] in subnets]
        out["resources"].append(resource(rid, rtype, name, vpc_id, subnets, list(sg_refs) + subnet_nsgs, state, detail, public))

    nics = safe("Network interfaces", net.network_interfaces.list_all)
    vm_nics, nic_vm, ip_vm = {}, {}, {}
    for n in nics:
        if n.virtual_machine:
            vm_nics.setdefault(n.virtual_machine.id.lower(), []).append(n)
            nic_vm[_low(n)] = n.virtual_machine.id
            for c in n.ip_configurations or []:
                ip_vm[c.private_ip_address] = n.virtual_machine.id
    fqdn_backends = []          # (gateway id, host name): resolved once the web apps are known

    def route(source, ip_configs=(), addresses=()):
        """Load balancer / application gateway -> what its backend pool points at, by NIC, private IP or host name."""
        targets = [nic_vm.get(c.id.lower().split("/ipconfigurations/")[0]) for c in ip_configs or []]
        for a in addresses or []:
            if getattr(a, "ip_address", None):
                targets.append(ip_vm.get(a.ip_address))
            elif getattr(a, "fqdn", None):
                fqdn_backends.append((source, a.fqdn.lower()))
        out["links"] += [{"source": source, "target": t, "label": "routes to"} for t in targets if t]
    for vm in safe("Virtual machines", ComputeManagementClient(cred, subscription_id).virtual_machines.list_all):
        configs = [c for n in vm_nics.get(vm.id.lower(), []) for c in n.ip_configurations or []]
        addresses = [c.private_ip_address for c in configs] + [public_ips.get(_low(c.public_ip_address)) for c in configs if c.public_ip_address]
        internet_facing.update(c.subnet.id.lower() for c in configs if c.subnet and c.public_ip_address)
        profile = getattr(vm, "storage_profile", None)
        disks = [getattr(profile, "os_disk", None)] + list(getattr(profile, "data_disks", None) or [])
        out["storage_links"] += [(vm.id, d.managed_disk.id) for d in disks if getattr(d, "managed_disk", None) and d.managed_disk.id]
        place(vm.id, "vm", vm.name, [c.subnet.id for c in configs if c.subnet],
              [n.network_security_group.id for n in vm_nics.get(vm.id.lower(), []) if n.network_security_group],
              detail=" / ".join(filter(None, addresses)), public=any(c.public_ip_address for c in configs))
    for lb in safe("Load balancers", net.load_balancers.list_all):
        fronts = lb.frontend_ip_configurations or []
        public = any(getattr(f, "public_ip_address", None) for f in fronts)
        place(lb.id, "load_balancer", lb.name, [f.subnet.id for f in fronts if f.subnet],
              detail="internet-facing" if public else "internal", public=public)
        for pool in lb.backend_address_pools or []:
            route(lb.id, pool.backend_ip_configurations, getattr(pool, "load_balancer_backend_addresses", None))
    for gw in safe("Application gateways", net.application_gateways.list_all):
        public = any(getattr(f, "public_ip_address", None) for f in getattr(gw, "frontend_ip_configurations", None) or [])
        place(gw.id, "application_gateway", gw.name, [c.subnet.id for c in gw.gateway_ip_configurations or [] if c.subnet],
              detail="internet-facing" if public else "internal", public=public)
        for pool in getattr(gw, "backend_address_pools", None) or []:
            route(gw.id, getattr(pool, "backend_ip_configurations", None), getattr(pool, "backend_addresses", None))

    def ip_subnets(item):
        return [c.subnet.id for c in item.ip_configurations or [] if c.subnet]

    def ip_addresses(item):
        return ", ".join(filter(None, (public_ips.get(_low(c.public_ip_address)) for c in item.ip_configurations or []
                                       if getattr(c, "public_ip_address", None))))

    for fw in safe("Azure Firewall", lambda: net.azure_firewalls.list_all()):
        place(fw.id, "azure_firewall", fw.name, ip_subnets(fw), detail=ip_addresses(fw) or None, public=bool(ip_addresses(fw)))
    for host in safe("Bastion hosts", lambda: net.bastion_hosts.list()):
        place(host.id, "bastion", host.name, ip_subnets(host), detail=ip_addresses(host) or None, public=True)
    # VPN / ExpressRoute gateways can only be listed per resource group: ask the groups that hold a VNet.
    groups = {v["id"].split("/")[4] for v in out["vpcs"] if v["id"].count("/") >= 4}
    for group in sorted(groups):
        for gateway in safe("VPN gateways", lambda: net.virtual_network_gateways.list(group)):
            for subnet in ip_subnets(gateway):
                vpc_id = subnet_vpc.get(subnet.lower())
                for v in out["vpcs"]:
                    if v["id"] == vpc_id:
                        v["gateways"].append({"id": gateway.id, "kind": "vgw", "name": gateway.name, "subnet_id": ids.get(subnet.lower()),
                                              "detail": f"{gateway.gateway_type}"})
    for endpoint in safe("Private endpoints", lambda: net.private_endpoints.list_by_subscription()):
        connections = list(endpoint.private_link_service_connections or []) + list(
            getattr(endpoint, "manual_private_link_service_connections", None) or [])
        targets = [c.private_link_service_id for c in connections if c.private_link_service_id]
        place(endpoint.id, "private_endpoint", endpoint.name, [endpoint.subnet.id] if endpoint.subnet else [],
              detail=f"to {_tail(targets[0])}" if targets else None)
        for target in targets:
            out["links"].append({"source": endpoint.id, "target": target, "label": "private link to"})
    web = WebSiteManagementClient(cred, subscription_id)
    for app in safe("App Service / Functions", web.web_apps.list):
        subnet = getattr(app, "virtual_network_subnet_id", None)
        place(app.id, "function_app" if "functionapp" in (app.kind or "") else "app_service", app.name, [subnet], state=app.state)
        host = (getattr(app, "default_host_name", None) or "").lower()
        out["links"] += [{"source": source, "target": app.id, "label": "routes to"} for source, fqdn in fqdn_backends if fqdn == host]

    canonical = {r["id"].lower(): r["id"] for r in out["resources"]}
    for link in out["links"]:
        link["target"] = canonical.get(link["target"].lower(), link["target"])
        if link["target"].lower() not in canonical:      # a storage account, database ... reached over Private Link
            parts = link["target"].split("/")
            out["resources"].append(resource(link["target"], parts[-2] if len(parts) > 1 else "external", parts[-1]))
            canonical[link["target"].lower()] = link["target"]
    # Azure gives a subnet outbound access without any route entry, so "no route" must not read as isolated.
    for v in out["vpcs"]:
        tables_by_id = {t["id"]: t for t in v["route_tables"]}
        for s in v["subnets"]:
            routes = tables_by_id.get(s["route_table_id"], {}).get("routes", [])
            if not s["exposure"] and not any(r["destination"] == "0.0.0.0/0" for r in routes):
                s["exposure"] = "public" if s["id"].lower() in internet_facing else "private"
    return finish(out)
