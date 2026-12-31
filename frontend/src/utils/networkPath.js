// What lights up when something on the network map is selected: the full route from it to the edge of the network, plus
// everything that leads to it or that it leads to (triggers, load balancer targets, queues and databases it uses).

function index(map) {
  const subnets = new Map(), tables = new Map(), gateways = new Map(), resources = new Map();
  for (const v of map.vpcs) {
    for (const s of v.subnets) subnets.set(s.id, { ...s, vpc: v.id });
    for (const t of v.route_tables) tables.set(t.id, { ...t, vpc: v.id });
    for (const g of v.gateways) gateways.set(g.id, { ...g, vpc: v.id });
  }
  for (const r of map.resources) resources.set(r.id, r);
  return { subnets, tables, gateways, resources };
}

export function tracePath(map, start) {
  const { subnets, tables, gateways, resources } = index(map);
  const hit = new Set([start]);

  // subnet -> route table -> gateways; a NAT gateway carries on through its own subnet to the internet gateway.
  const outbound = subnetId => {
    const s = subnets.get(subnetId);
    if (!s) return;
    hit.add(s.id); hit.add(s.vpc);
    const t = tables.get(s.route_table_id);
    if (!t) return;
    hit.add(t.id);
    for (const r of t.routes) {
      const g = gateways.get(r.target);
      if (!g || hit.has(g.id)) continue;
      hit.add(g.id);
      if (g.subnet_id) outbound(g.subnet_id);
    }
  };
  const place = r => {
    hit.add(r.id);
    if (r.vpc_id) hit.add(r.vpc_id);
    r.subnet_ids.forEach(outbound);
  };
  const chain = (id, from, to) => {
    const queue = [id], seen = new Set([id]);
    while (queue.length) {
      const current = queue.shift();
      for (const l of map.links) {
        if (l[from] !== current || seen.has(l[to])) continue;
        seen.add(l[to]); queue.push(l[to]);
        const r = resources.get(l[to]);
        if (r) place(r); else hit.add(l[to]);
      }
    }
  };
  const select = r => {
    place(r);
    r.sg_ids.forEach(g => hit.add(g));
    chain(r.id, "source", "target");
    chain(r.id, "target", "source");
  };
  const inSubnets = ids => map.resources.filter(r => r.subnet_ids.some(s => ids.has(s))).forEach(place);
  const throughTables = tableIds => {
    const ids = new Set();
    for (const s of subnets.values()) if (tableIds.has(s.route_table_id)) { ids.add(s.id); outbound(s.id); }
    inSubnets(ids);
  };

  if (resources.has(start)) select(resources.get(start));
  else if (subnets.has(start)) { outbound(start); inSubnets(new Set([start])); }
  else if (tables.has(start)) throughTables(new Set([start]));
  else if (gateways.has(start)) {
    const g = gateways.get(start);
    hit.add(g.vpc);
    if (g.subnet_id) outbound(g.subnet_id);
    const routing = [...tables.values()].filter(t => t.routes.some(r => r.target === start));
    routing.forEach(t => hit.add(t.id));
    throughTables(new Set(routing.map(t => t.id)));
  } else {
    map.resources.filter(r => r.sg_ids.includes(start)).forEach(place);
  }
  return hit;
}

// Plain-language lines for the selected resource: where it sits, how it gets out, what it is connected to.
export function describePath(map, id) {
  const { subnets, tables, gateways, resources } = index(map);
  const r = resources.get(id);
  if (!r) return [];
  const name = x => resources.get(x)?.name || String(x).split("/").pop();
  const lines = [];
  for (const sid of r.subnet_ids) {
    const s = subnets.get(sid);
    if (!s) continue;
    const t = tables.get(s.route_table_id);
    const exits = (t?.routes || []).filter(x => x.target_kind !== "local" && x.target)
      .map(x => {
        const g = gateways.get(x.target);
        const next = g?.subnet_id && tables.get(subnets.get(g.subnet_id)?.route_table_id)?.routes.find(y => y.target_kind === "igw");
        return `${x.destination} via ${g ? `${g.kind.toUpperCase()} ${g.name}` : x.target}${next ? ` then ${next.target}` : ""}`;
      });
    lines.push(`Subnet ${s.name} (${s.exposure || "unknown"}) → ${t ? `route table ${t.name}` : "system routes"} → ${exits.join("; ") || "no route out"}`);
  }
  if (!r.subnet_ids.length) lines.push("Not attached to any VPC subnet.");
  for (const l of map.links) {
    if (l.target === id) lines.push(`${name(l.source)} ${l.label} this`);
    if (l.source === id) lines.push(`This ${l.label} ${name(l.target)}`);
  }
  return lines;
}
