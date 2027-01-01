// Pure layout for the Resource Topology page (all providers).
// Connected resources are stacked together; lane order follows the request path, never the alphabet.

// Order = left to right. shelf:true lanes are not part of the request path: unlinked members are listed below.
export const LANES = [
  { key: "protection", label: "WAF & Firewall", types: ["wafv2", "network_azurefirewalls", "network_applicationgatewaywebapplicationfirewallpolicies", "network_frontdoorwebapplicationfirewallpolicies"] },
  { key: "edge", label: "DNS & CDN", types: ["route53", "cloudfront", "globalaccelerator", "cdn_profile", "network_frontdoors", "network_trafficmanagerprofiles"] },
  { key: "entry", label: "Load balancers & APIs", types: ["elb", "alb", "nlb", "apigateway", "load_balancer", "application_gateway", "cloud_lb"] },
  { key: "connectivity", label: "Network connectivity", shelf: true, types: ["natgateway", "nat_gateway", "transitgateway", "vpn", "directconnect", "vpn_gateway"] },
  { key: "compute", label: "Compute & servers", types: ["ec2", "lambda", "ecs", "ecs_service", "eks", "autoscaling", "states", "vm", "vmss", "app_service", "aks_cluster", "function_app", "container_instance", "compute_instance", "cloud_run_service", "gke_cluster", "gke_node", "cloudfunctions_function", "host", "unknown"] },
  { key: "data", label: "Data & storage", types: ["ebs", "rds", "s3", "dynamodb", "elasticache", "efs", "redshift", "opensearch", "documentdb", "neptune", "memorydb", "dax", "dms", "storage_account", "sql_database", "cosmosdb_account", "redis_cache", "managed_disk", "gce_persistent_disk", "gcs_bucket", "cloudsql_instance", "firestore_database", "bigquery_project", "spanner_instance", "redis_instance"] },
  { key: "messaging", label: "Messaging & events", types: ["sqs", "sns", "kinesis", "firehose", "msk", "events", "service_bus_namespace", "eventhub_namespace", "pubsub_topic", "pubsub_subscription"] },
  { key: "security", label: "Keys, certificates & identity", shelf: true, types: ["kms", "certificatemanager", "cognito", "key_vault"] },
  { key: "governance", label: "Backup, logs & governance", shelf: true, types: ["backup", "logs", "data_factory"] },
];
const index = key => LANES.findIndex(l => l.key === key);

export function laneOf(type) {
  const i = LANES.findIndex(l => l.types.includes(type));
  if (i !== -1) return i;
  // Azure's generic discovery writes many network_* types (bastion, public IP, ...): plumbing, not compute.
  return index(String(type).startsWith("network_") ? "connectivity" : "compute");
}

const label = n => String(n.name || n.resource_id);
const byName = (a, b) =>
  (a.instance_state === "stopped") - (b.instance_state === "stopped")
  || label(a).localeCompare(label(b), undefined, { numeric: true });

// Network plumbing is drawn on the Network map, where its place is visible; here it would only be an unlinked card.
export const NETWORK_MAP_TYPES = new Set(["eni", "natgateway", "nat_gateway", "network_natgateways", "network_virtualnetworks",
  "network_networksecuritygroups", "network_routetables", "network_networkinterfaces"]);

export function buildLayout(allNodes, allEdges) {
  const hidden = new Set(allNodes.filter(n => NETWORK_MAP_TYPES.has(n.resource_type)).map(n => n.resource_id));
  const nodes = allNodes.filter(n => !hidden.has(n.resource_id));
  const edges = allEdges.filter(e => !hidden.has(e.source_resource_id) && !hidden.has(e.target_resource_id));
  const byId = new Map(nodes.map(n => [n.resource_id, n]));
  const next = new Map();
  for (const e of edges) {
    for (const id of [e.source_resource_id, e.target_resource_id]) {
      if (!byId.has(id)) byId.set(id, { resource_id: id, resource_type: "unknown", ghost: true });
      if (!next.has(id)) next.set(id, new Set());
    }
    next.get(e.source_resource_id).add(e.target_resource_id);
    next.get(e.target_resource_id).add(e.source_resource_id);
  }

  // A link inside one lane (server -> server) pushes the target one sub-column right. Bounded, so cycles are safe.
  const depth = new Map([...next.keys()].map(id => [id, 0]));
  for (let pass = 0; pass < 4; pass++) {
    for (const e of edges) {
      const s = e.source_resource_id, t = e.target_resource_id;
      if (laneOf(byId.get(s).resource_type) === laneOf(byId.get(t).resource_type) && depth.get(t) <= depth.get(s)) {
        depth.set(t, Math.min(depth.get(s) + 1, 3));
      }
    }
  }
  const rank = id => laneOf(byId.get(id).resource_type) * 10 + depth.get(id);
  const ranks = [...new Set([...next.keys()].map(rank))].sort((a, b) => a - b);
  const columns = ranks.map(r => ({ rank: r, lane: LANES[Math.floor(r / 10)] }));
  const colOf = id => ranks.indexOf(rank(id));

  // One stack per connected group. A neighbour takes the first free row at or below the node that led to it.
  const seen = new Set();
  const groups = [];
  const order = [...next.keys()].sort((a, b) => rank(a) - rank(b) || next.get(b).size - next.get(a).size || byName(byId.get(a), byId.get(b)));
  for (const root of order) {
    if (seen.has(root)) continue;
    const used = new Set();
    const members = [];
    const visit = (id, minRow) => {
      seen.add(id);
      const col = colOf(id);
      let row = minRow;
      while (used.has(`${col}:${row}`)) row++;
      used.add(`${col}:${row}`);
      members.push({ ...byId.get(id), col, row });
      let bottom = row, cursor = row;
      const near = [...next.get(id)].sort((a, b) => colOf(a) - colOf(b) || byName(byId.get(a), byId.get(b)));
      for (const n of near) {
        if (seen.has(n)) continue;
        const forward = colOf(n) > col;
        const low = visit(n, forward ? cursor : row);
        if (forward) cursor = low + 1;
        bottom = Math.max(bottom, low);
      }
      return bottom;
    };
    const rows = visit(root, 0) + 1;
    groups.push({ members, rows });
  }

  const loose = nodes.filter(n => !next.has(n.resource_id));
  const lanes = shelf => LANES
    .map((lane, i) => ({ lane, items: loose.filter(n => laneOf(n.resource_type) === i).sort(byName) }))
    .filter(g => g.items.length && !!g.lane.shelf === shelf);

  return { nodes, edges, columns, groups, unlinked: lanes(false), shelf: lanes(true) };
}

// Everything on the selected resource's path: all the way upstream (what leads to it) and all the way downstream
// (what it leads to). Siblings are not included: picking one server does not light up the other servers behind the same
// load balancer. A disk -> server attachment (Azure, GCP) is read as server -> disk, like AWS stores it.
export function traceTree(edges, byType, start) {
  const down = new Map(), up = new Map();
  const add = (map, k, v) => { if (!map.has(k)) map.set(k, []); map.get(k).push(v); };
  for (const e of edges) {
    let s = e.source_resource_id, t = e.target_resource_id;
    if (e.relationship_type === "attached_to" && laneOf(byType(s)) > laneOf(byType(t))) [s, t] = [t, s];
    add(down, s, { id: t, edge: e });
    add(up, t, { id: s, edge: e });
  }
  const nodes = new Set([start]), used = new Set();
  for (const map of [up, down]) {
    const queue = [start], seen = new Set([start]);
    while (queue.length) {
      for (const { id, edge } of map.get(queue.shift()) || []) {
        used.add(edge);
        nodes.add(id);
        if (!seen.has(id)) { seen.add(id); queue.push(id); }
      }
    }
  }
  return { nodes, edges: used };
}
