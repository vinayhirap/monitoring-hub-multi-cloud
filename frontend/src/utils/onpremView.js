export const KINDS = {
  snmp: { label: "Router / switch / firewall", address: "Management IP or hostname", example: "10.20.0.1" },
  ping: { label: "Ping check", address: "IP or hostname", example: "10.20.0.15" },
  tcp:  { label: "Port check (database, app)", address: "IP or hostname", example: "10.20.0.30" },
  http: { label: "Web / API check", address: "URL", example: "https://intranet.local/health" },
};

export const STATE_LABEL = { up: "Up", down: "Down", stale: "No recent data", waiting: "Waiting for collector", off: "Paused" };

export const STALE_SECONDS = 180;

/** "up" | "down" | "stale" | "waiting" | "off". An old "up" is never shown as up. */
export function targetState(t, now = Date.now()) {
  if (!t.enabled) return "off";
  if (!t.last_checked_at) return "waiting";
  if ((now - Date.parse(t.last_checked_at)) / 1000 > STALE_SECONDS) return "stale";
  return t.last_ok ? "up" : "down";
}

export function formatBps(v) {
  if (v === undefined || v === null) return "-";
  const units = ["bps", "Kbps", "Mbps", "Gbps"];
  let i = 0, n = v;
  while (n >= 1000 && i < units.length - 1) { n /= 1000; i += 1; }
  return `${i ? n.toFixed(1) : Math.round(n)} ${units[i]}`;
}

const shortName = s => String(s || "").trim().toLowerCase().split(/[.(]/)[0];

/** One tree per group of connected devices, from "Connected through" and what devices report (LLDP / CDP).
 *  A reported device that is not monitored appears as a leaf with `target: null`. */
export function buildMap(targets) {
  const nodes = new Map(), links = new Map();
  const node = (key, data) => {
    if (!nodes.has(key)) { nodes.set(key, data); links.set(key, new Map()); }
    return key;
  };
  const link = (a, b, via) => {
    if (a === b) return;
    if (!links.get(a).has(b)) links.get(a).set(b, via);
    if (!links.get(b).has(a)) links.get(b).set(a, via);
  };
  for (const t of targets) node(`t${t.id}`, { name: t.name, address: t.address, project: t.aws_account_id, target: t });
  for (const t of targets) {
    if (t.parent_id && nodes.has(`t${t.parent_id}`)) link(`t${t.id}`, `t${t.parent_id}`, "");
    for (const n of t.neighbors || []) {
      const match = targets.find(o => o.aws_account_id === t.aws_account_id
        && ((n.address && o.address === n.address) || shortName(o.name) === shortName(n.name)));
      const key = match ? `t${match.id}`
        : node(`n${t.aws_account_id}:${shortName(n.name)}`,
          { name: n.name, address: n.address, project: t.aws_account_id, target: null });
      link(`t${t.id}`, key, [n.port, n.remote_port].filter(Boolean).join(" to "));
    }
  }
  const rank = key => [nodes.get(key).target ? 0 : 1, nodes.get(key).target?.parent_id ? 1 : 0, -links.get(key).size];
  const order = [...nodes.keys()].sort((a, b) => {
    const x = rank(a), y = rank(b);
    return x[0] - y[0] || x[1] - y[1] || x[2] - y[2];
  });
  const seen = new Set(), trees = [];
  for (const start of order) {
    if (seen.has(start) || !links.get(start).size) continue;
    const root = { key: start, via: "", ...nodes.get(start), children: [] };
    seen.add(start);
    const queue = [root];
    while (queue.length) {
      const current = queue.shift();
      for (const [key, via] of links.get(current.key)) {
        if (seen.has(key)) continue;
        seen.add(key);
        const child = { key, via, ...nodes.get(key), children: [] };
        current.children.push(child);
        queue.push(child);
      }
    }
    trees.push(root);
  }
  return trees;
}
