export const KINDS = {
  snmp: { label: "Router / switch / firewall", address: "Management IP or hostname", example: "10.20.0.1" },
  ping: { label: "Ping check", address: "IP or hostname", example: "10.20.0.15" },
  tcp:  { label: "Port check (database, app)", address: "IP or hostname", example: "10.20.0.30" },
  http: { label: "Web / API check", address: "URL", example: "https://intranet.local/health" },
};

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
