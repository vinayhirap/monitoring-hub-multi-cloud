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
  const dead = r => r.state === "blackhole" || r.target_kind === "blackhole";
  const outbound = subnetId => {
    const s = subnets.get(subnetId);
    if (!s) return;
    hit.add(s.id); hit.add(s.vpc);
    const t = tables.get(s.route_table_id);
    if (!t) return;
    hit.add(t.id);
    for (const r of t.routes) {
      if (dead(r)) continue;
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
    const exits = (t?.routes || []).filter(x => x.target_kind !== "local" && x.target && x.state !== "blackhole")
      .map(x => {
        const g = gateways.get(x.target);
        const next = g?.subnet_id && tables.get(subnets.get(g.subnet_id)?.route_table_id)?.routes.find(y => y.target_kind === "igw");
        return `${x.destination} via ${g ? `${g.kind.toUpperCase()} ${g.name}` : x.target}${next ? ` then ${next.target}` : ""}`;
      });
    if (!t) { lines.push(`Subnet ${s.name} (${s.exposure || "no default route"}) → system routes`); continue; }
    lines.push(`Subnet ${s.name} (${s.exposure || "no default route"}) → route table ${t.name} → ${exits.join("; ") || "no route out"}`);
  }
  if (!r.subnet_ids.length) lines.push("Not attached to any VPC subnet.");
  // [phrase when this resource is the target, phrase when it is the source]
  const PHRASES = { "event source": ["Triggered by", "Triggers"], triggers: ["Triggered by", "Triggers"], uses: ["Used by", "Uses"],
    "routes to": ["Receives traffic from", "Sends traffic to"], "private link to": ["Reached privately through", "Private link to"] };
  for (const l of map.links) {
    const [into, outOf] = PHRASES[l.label] || [`${l.label} from`, l.label];
    if (l.target === id) lines.push(`${into} ${name(l.source)}`);
    if (l.source === id) lines.push(`${outOf} ${name(l.target)}`);
  }
  return lines;
}

const DEFAULTS = ["0.0.0.0/0", "::/0"];
export const INTERNET = vpcId => `internet:${vpcId}`;

// The live default route of a subnet, if any.
const defaultRoute = (tables, subnet) => (tables.get(subnet?.route_table_id)?.routes || [])
  .find(r => DEFAULTS.includes(r.destination) && r.state !== "blackhole" && r.target_kind !== "blackhole");

// Arrows drawn for the selected resource, subnet or gateway: how traffic comes in, how it goes out, and what calls what.
// Each edge is {from, to, kind: "in" | "out" | "link", label}. Ids match the data-nm / data-inst attributes on the map.
export function flowEdges(map, id) {
  const { subnets, tables, gateways, resources } = index(map);
  const edges = new Map();
  const add = (from, to, kind, label = "") => { if (from && to && from !== to) edges.set(`${from}>${to}`, { from, to, kind, label }); };
  const igwOf = vpcId => [...gateways.values()].find(g => g.vpc === vpcId && g.kind === "igw");

  const exit = (from, subnet) => {
    const route = defaultRoute(tables, subnet);
    if (!route) return;
    const vpc = subnet.vpc;
    const g = gateways.get(route.target);
    if (route.target_kind === "igw") {
      if (g) { add(from, g.id, "out"); add(g.id, INTERNET(vpc), "out", "outbound"); }
      else add(from, INTERNET(vpc), "out", "outbound");
    } else if (g) {
      add(from, g.id, "out");
      if (g.kind === "natgw") {
        const igw = igwOf(vpc);
        if (igw) { add(g.id, igw.id, "out"); add(igw.id, INTERNET(vpc), "out", "outbound"); }
        else add(g.id, INTERNET(vpc), "out", "outbound");
      }
    }
  };
  const entrance = r => {
    if (!r.public || !r.vpc_id) return;
    const inPublic = r.subnet_ids.map(s => subnets.get(s)).find(s => s?.exposure === "public");
    if (!inPublic) return;
    const to = `${r.id}@${inPublic.id}`;
    const igw = igwOf(r.vpc_id);
    if (igw) { add(INTERNET(r.vpc_id), igw.id, "in", "inbound"); add(igw.id, to, "in"); }
    else add(INTERNET(r.vpc_id), to, "in", "inbound");
  };

  const r = resources.get(id);
  if (r) {
    entrance(r);
    for (const sid of r.subnet_ids) { const s = subnets.get(sid); if (s) exit(`${r.id}@${sid}`, s); }
    const seen = new Set([id]);
    for (const [from, to] of [["source", "target"], ["target", "source"]]) {
      const queue = [id];
      while (queue.length) {
        const current = queue.shift();
        for (const l of map.links) {
          if (l[from] !== current) continue;
          add(l.source, l.target, "link", l.label);
          if (!seen.has(l[to])) {
            seen.add(l[to]); queue.push(l[to]);
            const other = resources.get(l[to]);
            if (other && from === "target") entrance(other);
          }
        }
      }
    }
  } else if (subnets.has(id)) {
    exit(id, subnets.get(id));
  } else if (gateways.has(id)) {
    const g = gateways.get(id);
    for (const s of subnets.values()) if (defaultRoute(tables, s)?.target === id) exit(s.id, s);
    if (g.kind === "igw") add(g.id, INTERNET(g.vpc), "out", "internet");
  }
  return [...edges.values()];
}

// Things an architect would point out about one VPC, read straight from its configuration.
export function observations(map, vpc) {
  const out = [];
  const tables = new Map(vpc.route_tables.map(t => [t.id, t]));
  for (const t of vpc.route_tables) {
    const dead = t.routes.filter(r => r.state === "blackhole");
    if (dead.length) out.push({ id: t.id, level: "warn", text: `Route table ${t.name} has a dead route (${dead.map(r => r.destination).join(", ")}): its target was deleted.` });
  }
  const nats = vpc.gateways.filter(g => g.kind === "natgw");
  const behindNat = vpc.subnets.filter(s => nats.some(n => defaultRoute(tables, s)?.target === n.id));
  const zones = new Set(behindNat.map(s => s.az).filter(Boolean));
  if (nats.length === 1 && zones.size > 1) out.push({ id: nats[0].id, level: "warn", text: `One NAT gateway serves ${zones.size} zones: if its zone fails, the others lose outbound access.` });
  const publicIds = new Set(vpc.subnets.filter(s => s.exposure === "public").map(s => s.id));
  for (const r of map.resources) {
    if (["rds", "elasticache"].includes(r.type) && r.subnet_ids.some(s => publicIds.has(s))) {
      out.push({ id: r.id, level: "warn", text: `${r.name} (database) can be placed in a public subnet.` });
    }
  }
  return out;
}
