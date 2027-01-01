// Network map for one account. Each VPC / VNet is drawn as a boundary: the internet and internet gateway on top, then
// public, private and isolated tiers laid out by availability zone, then private connectivity and route / firewall detail.
// Selecting anything highlights its path and draws animated arrows for inbound, outbound and dependency traffic.
import { useState, useEffect, useLayoutEffect, useMemo, useRef } from "react";
import { getNetworkMap } from "../api/api";
import { describePath, flowEdges, observations, tracePath, INTERNET } from "../utils/networkPath";
import { CloudServiceIcon } from "./cloud-icons";
import { AlertTriangleIcon, ExternalLinkIcon, XIcon } from "./icons";
import "./NetworkMap.css";

const GATEWAY_LABEL = { igw: "Internet gateway", eigw: "Egress-only gateway", natgw: "NAT gateway", vgw: "VPN / ExpressRoute gateway",
  peering: "Peering", tgw: "Transit gateway", endpoint: "VPC endpoint" };
const TYPE_LABEL = { ec2: "Instance", vm: "Virtual machine", elb: "Load balancer", load_balancer: "Load balancer",
  application_gateway: "Application gateway", lambda: "Lambda function", function_app: "Function app", app_service: "Web app",
  rds: "Database", elasticache: "Cache", efs: "File system", ecs_service: "ECS service", eks: "EKS cluster", sqs: "Queue",
  sns: "Topic", s3: "Bucket", dynamodb: "Table", azure_firewall: "Firewall", bastion: "Bastion host",
  private_endpoint: "Private endpoint", storageAccounts: "Storage account", apigateway: "API", external: "External source" };
const GATEWAY_ICON = { igw: "internetgateway", eigw: "internetgateway", natgw: "natgateway", vgw: "vpngateway",
  peering: "vpcpeering", tgw: "transitgateway", endpoint: "vpcendpoint" };
const TIERS = [
  ["public", "Public tier", "Reachable from the internet through the internet gateway"],
  ["private", "Private tier", "Not reachable from the internet; outbound through NAT or a private route"],
  ["isolated", "Isolated tier", "No route out of the network"],
];
const PROVIDER_WORDS = { azure: { network: "VNet", tierNote: { public: "Holds a resource with a public IP, or routes to the internet", private: "Subnet is not exposed to the internet. A resource marked Public, such as Bastion, has its own public IP" } } };

// Arrows are written straight into the SVG after layout: their positions come from the drawn boxes.
function useFlowLines(canvas, svg, edges) {
  useLayoutEffect(() => {
    const root = canvas.current, layer = svg.current;
    if (!root || !layer) return undefined;
    const find = key => root.querySelector(`[data-inst="${CSS.escape(key)}"]`)
      || root.querySelector(`[data-nm="${CSS.escape(key.split("@")[0])}"]`);
    const draw = () => {
      const base = root.getBoundingClientRect();
      layer.setAttribute("width", root.scrollWidth);
      layer.setAttribute("height", root.scrollHeight);
      const parts = [];
      for (const e of edges) {
        const a = find(e.from)?.getBoundingClientRect(), b = find(e.to)?.getBoundingClientRect();
        if (!a || !b || !a.width || !b.width) continue;
        const box = r => ({ x: r.left - base.left, y: r.top - base.top, w: r.width, h: r.height });
        const s = box(a), t = box(b);
        const vertical = Math.abs((t.y + t.h / 2) - (s.y + s.h / 2)) > (s.h + t.h) / 2 + 6;
        let d;
        if (vertical) {
          const down = t.y > s.y;
          const x1 = s.x + s.w / 2, y1 = down ? s.y + s.h : s.y, x2 = t.x + t.w / 2, y2 = down ? t.y : t.y + t.h;
          d = `M${x1},${y1} C${x1},${(y1 + y2) / 2} ${x2},${(y1 + y2) / 2} ${x2},${y2}`;
        } else {
          const right = t.x > s.x;
          const x1 = right ? s.x + s.w : s.x, y1 = s.y + s.h / 2, x2 = right ? t.x : t.x + t.w, y2 = t.y + t.h / 2;
          d = `M${x1},${y1} C${(x1 + x2) / 2},${y1} ${(x1 + x2) / 2},${y2} ${x2},${y2}`;
        }
        parts.push(`<path class="nm-line nm-line-${e.kind}" d="${d}" marker-end="url(#nm-head-${e.kind})"/>`);
        parts.push(`<circle class="nm-packet nm-packet-${e.kind}" r="3.5"><animateMotion dur="1.8s" repeatCount="indefinite" path="${d}"/></circle>`);
      }
      layer.querySelector("g").innerHTML = parts.join("");
    };
    draw();
    const watcher = new ResizeObserver(draw);
    watcher.observe(root);
    return () => watcher.disconnect();
  });
}

export default function NetworkMap({ accountId, provider, onOpen }) {
  const [map, setMap] = useState(null);
  const [error, setError] = useState(null);
  const [busy, setBusy] = useState(true);
  const [selected, setSelected] = useState(null);
  const [request, setRequest] = useState({ n: 0, refresh: false });
  const canvas = useRef(null), svg = useRef(null);

  // A big account can take longer than one request allows: the server answers "collecting" and we ask again.
  useEffect(() => {      // the parent keys this component by account, so state starts clean
    let current = true, timer;
    const ask = refresh => getNetworkMap(accountId, refresh)
      .then(d => {
        if (!current) return;
        if (d.status === "collecting") { timer = setTimeout(() => ask(false), 3000); return; }
        setMap(d); setError(null); setBusy(false);
      })
      .catch(e => { if (current) { setError(e.message); setBusy(false); } });
    ask(request.refresh);
    return () => { current = false; clearTimeout(timer); };
  }, [accountId, request]);
  const refresh = () => { setBusy(true); setRequest(r => ({ n: r.n + 1, refresh: true })); };

  const hit = useMemo(() => (map && selected ? tracePath(map, selected) : null), [map, selected]);
  const edges = useMemo(() => (map && selected ? flowEdges(map, selected) : []), [map, selected]);
  const byId = useMemo(() => new Map((map?.resources || []).map(r => [r.id, r])), [map]);
  useFlowLines(canvas, svg, edges);

  if (error) return <div className="topo-error"><AlertTriangleIcon size={14} /> Failed to load the network map: {error}</div>;
  if (!map) return <div className="topo-loading">Reading the network from the cloud account… this can take a minute.</div>;

  const words = PROVIDER_WORDS[provider] || { network: "VPC", tierNote: {} };
  const state = id => (!hit ? "" : hit.has(id) ? (id === selected ? " nm-on nm-picked" : " nm-on") : " nm-off");
  const toggle = id => setSelected(s => (s === id ? null : id));
  const pick = id => ({
    role: "button", tabIndex: 0, "aria-pressed": selected === id, "data-nm": id,
    onClick: e => { e.stopPropagation(); toggle(id); },
    onKeyDown: e => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); e.stopPropagation(); toggle(id); } },
  });
  const tile = (r, subnetId) => (
    <div key={r.id} className={`nm-res${state(r.id)}`} title={r.id} data-inst={subnetId ? `${r.id}@${subnetId}` : undefined} {...pick(r.id)}>
      <CloudServiceIcon provider={provider} service={r.type} size={22} />
      <span className="nm-res-text">
        <b>{r.name}</b>
        <small>{TYPE_LABEL[r.type] || r.type}{r.state ? ` · ${r.state}` : ""}{r.subnet_ids.length > 1 ? ` · spans ${r.subnet_ids.length} subnets` : ""}</small>
      </span>
      {r.public && <span className="nm-badge">public</span>}
    </div>
  );
  const gatewayCard = (g, inSubnet) => (
    <div key={g.id} className={`nm-gw nm-gw-${g.kind}${inSubnet ? " nm-gw-small" : ""}${state(g.id)}`} title={g.id} {...pick(g.id)}>
      <CloudServiceIcon provider={provider} service={GATEWAY_ICON[g.kind] || g.kind} size={18} />
      <span className="nm-res-text"><b>{GATEWAY_LABEL[g.kind] || g.kind}</b><small>{g.name}{g.detail ? ` · ${g.detail}` : ""}</small></span>
    </div>
  );

  const inVpc = v => map.resources.filter(r => r.vpc_id === v.id);
  const vpcs = [...map.vpcs].sort((a, b) => inVpc(b).length - inVpc(a).length || a.name.localeCompare(b.name));
  const busyVpcs = vpcs.filter(v => inVpc(v).length || v.gateways.some(g => g.kind !== "igw"));
  const quietVpcs = vpcs.filter(v => !busyVpcs.includes(v));
  const picked = selected && byId.get(selected);
  const outside = map.resources.filter(r => !r.subnet_ids.length && !map.vpcs.some(v => v.id === r.vpc_id));

  const subnetBox = (v, s) => {
    const table = v.route_tables.find(t => t.id === s.route_table_id);
    const inside = map.resources.filter(r => r.subnet_ids.includes(s.id));
    const hosted = v.gateways.filter(g => g.subnet_id === s.id);
    return (
      <div key={s.id} className={`nm-subnet nm-${s.exposure}${inside.length || hosted.length ? "" : " nm-empty"}${state(s.id)}`} data-inst={s.id} {...pick(s.id)}>
        <div className="nm-subnet-head"><b>{s.name}</b><span className="nm-cidr">{s.cidr}</span></div>
        <div className="nm-subnet-meta">{table ? `Routes: ${table.name}` : provider === "azure" ? "Azure system routes" : "No route table"}</div>
        {hosted.map(g => gatewayCard(g, true))}
        {inside.map(r => tile(r, s.id))}
        {!inside.length && !hosted.length && <div className="nm-none">No resources</div>}
      </div>
    );
  };

  const vpcSection = v => {
    const zones = [...new Set(v.subnets.map(s => s.az || ""))].sort();
    const byZone = zones.length > 1 || zones[0] !== "";
    const loose = inVpc(v).filter(r => !r.subnet_ids.length);
    const notes = observations(map, v);
    const igws = v.gateways.filter(g => g.kind === "igw" || g.kind === "eigw");
    const sideways = v.gateways.filter(g => !g.subnet_id && !["igw", "eigw", "natgw", "endpoint"].includes(g.kind));
    const endpoints = v.gateways.filter(g => g.kind === "endpoint");
    const strayNats = v.gateways.filter(g => g.kind === "natgw" && !g.subnet_id);
    const facesInternet = igws.length > 0 || strayNats.length > 0 || inVpc(v).some(r => r.public);
    const count = kind => v.subnets.filter(s => s.exposure === kind).length;
    return (
      <section key={v.id} className={`nm-vpc${state(v.id) === " nm-off" ? " nm-dim" : ""}`}>
        {facesInternet && (
          <div className="nm-edge-row">
            <div className="nm-internet" data-inst={INTERNET(v.id)}>Internet</div>
          </div>
        )}
        <div className="nm-boundary">
          <header className="nm-vpc-head">
            <span className="nm-kind">{words.network}</span><b>{v.name}</b><span className="nm-cidr">{v.cidr}</span>
            {v.is_default && <span className="nm-tag">default</span>}
            <span className="nm-counts">
              Subnets: {count("public")} public · {count("private")} private{count("isolated") ? ` · ${count("isolated")} isolated` : ""}
              {byZone ? ` · ${zones.length} zone${zones.length === 1 ? "" : "s"}` : ""} · {inVpc(v).length} resource{inVpc(v).length === 1 ? "" : "s"}
            </span>
          </header>
          {igws.length > 0 && <div className="nm-edge-row nm-on-border">{igws.map(g => gatewayCard(g))}</div>}
          {strayNats.length > 0 && <div className="nm-edge-row">{strayNats.map(g => gatewayCard(g))}</div>}

          {notes.length > 0 && (
            <ul className="nm-notes">
              {notes.map(n => (
                <li key={n.text}><button type="button" onClick={() => toggle(n.id)}><AlertTriangleIcon size={12} /> {n.text}</button></li>
              ))}
            </ul>
          )}

          <div className="nm-scroll">
            {byZone && (
              <div className="nm-grid" style={{ "--zones": zones.length }}>
                {zones.map(z => <div key={z} className="nm-zone-name">{z || "No zone"}</div>)}
              </div>
            )}
            {TIERS.map(([kind, title, note]) => {
              const subnets = v.subnets.filter(s => (s.exposure || "isolated") === kind);
              if (!subnets.length) return null;
              return (
                <div key={kind} className={`nm-tier nm-tier-${kind}`}>
                  <div className="nm-tier-head"><b>{title}</b><span>{words.tierNote[kind] || note}</span></div>
                  {byZone ? (
                    <div className="nm-grid" style={{ "--zones": zones.length }}>
                      {zones.map(z => <div key={z} className="nm-cell">{subnets.filter(s => (s.az || "") === z).map(s => subnetBox(v, s))}</div>)}
                    </div>
                  ) : <div className="nm-flow-grid">{subnets.map(s => subnetBox(v, s))}</div>}
                </div>
              );
            })}
          </div>

          {(loose.length > 0 || sideways.length > 0 || endpoints.length > 0) && (
            <div className="nm-connect">
              {sideways.length > 0 && <div><div className="nm-heading">Connections to other networks</div><div className="nm-loose">{sideways.map(g => gatewayCard(g))}</div></div>}
              {endpoints.length > 0 && <div><div className="nm-heading">Private access to cloud services</div><div className="nm-loose">{endpoints.map(g => gatewayCard(g))}</div></div>}
              {loose.length > 0 && <div><div className="nm-heading">In this network, subnet not reported</div><div className="nm-loose">{loose.map(r => tile(r))}</div></div>}
            </div>
          )}

          {v.route_tables.length > 0 && (
            <details className="nm-more" open={v.route_tables.some(t => hit?.has(t.id)) || undefined}>
              <summary>Route tables ({v.route_tables.length})</summary>
              <div className="nm-tables">
                {v.route_tables.map(t => (
                  <div key={t.id} className={`nm-table${state(t.id)}`} {...pick(t.id)}>
                    <div className="nm-subnet-head"><b>{t.name}</b>{t.main && <span className="nm-tag">main</span>}</div>
                    <table><tbody>
                      {t.routes.map((r, i) => (
                        <tr key={i} className={r.state === "blackhole" ? "nm-dead" : undefined}>
                          <td className="nm-cidr">{r.destination}</td><td>{r.target}{r.state === "blackhole" ? " (dead)" : ""}</td>
                        </tr>
                      ))}
                      {t.routes.length === 0 && <tr><td>No custom routes</td></tr>}
                    </tbody></table>
                  </div>
                ))}
              </div>
            </details>
          )}
          {v.security_groups.length > 0 && (
            <details className="nm-more" open={v.security_groups.some(g => hit?.has(g.id)) || undefined}>
              <summary>{provider === "azure" ? "Network security groups" : "Security groups"} ({v.security_groups.length})</summary>
              <div className="nm-tables">
                {v.security_groups.map(g => (
                  <div key={g.id} className={`nm-table${state(g.id)}`} title={g.id} {...pick(g.id)}>
                    <div className="nm-subnet-head"><b>{g.name}</b></div>
                    {g.rules.map((rule, i) => <div key={i} className="nm-rule">{rule}</div>)}
                    {g.rules.length === 0 && <div className="nm-rule">No inbound rules</div>}
                  </div>
                ))}
              </div>
            </details>
          )}
        </div>
      </section>
    );
  };

  return (
    <div className="nm">
      <div className="nm-toolbar">
        <span>{map.vpcs.length} network{map.vpcs.length === 1 ? "" : "s"} · {map.resources.length} resource{map.resources.length === 1 ? "" : "s"}{map.region ? ` · ${map.region}` : ""}</span>
        <span className="nm-legend">
          <i className="nm-key nm-key-in" /> Inbound <i className="nm-key nm-key-out" /> Outbound <i className="nm-key nm-key-link" /> Calls / triggers
        </span>
        <span className="nm-hint">Click anything to trace its traffic</span>
        {selected && <button type="button" className="nm-btn" onClick={() => setSelected(null)}><XIcon size={11} /> Clear selection</button>}
        <button type="button" className="nm-btn" disabled={busy} onClick={refresh}>{busy ? "Reading…" : "Refresh"}</button>
      </div>

      {map.warnings.length > 0 && (
        <div className="topo-gap-banner">
          <div className="topo-gap-title"><AlertTriangleIcon size={14} /> Parts of the network could not be read</div>
          <p>{map.warnings.join(" · ")}</p>
        </div>
      )}

      {picked && (
        <div className="nm-path" aria-live="polite">
          <div className="nm-path-head">
            <b>{picked.name}</b> <span className="mono">{picked.id}</span>
            {onOpen && picked.type !== "external" && <button type="button" className="nm-btn" onClick={() => onOpen(picked)}><ExternalLinkIcon size={11} /> Metrics</button>}
          </div>
          {picked.detail && <div className="nm-path-detail">{picked.detail}</div>}
          <ul>{describePath(map, picked.id).map((line, i) => <li key={i}>{line}</li>)}</ul>
        </div>
      )}

      {map.vpcs.length === 0 && <div className="topo-empty">No VPC or virtual network found.</div>}

      <div className="nm-canvas" ref={canvas}>
        {busyVpcs.map(vpcSection)}

        {outside.length > 0 && (
          <section className="nm-outside">
            <div className="nm-tier-head"><b>Regional and global services</b><span>Run outside any {words.network}: functions without network access, queues, storage, APIs</span></div>
            <div className="nm-loose">{outside.map(r => tile(r))}</div>
          </section>
        )}

        {quietVpcs.length > 0 && (
          <details className="nm-more nm-quiet">
            <summary>Empty networks ({quietVpcs.length}): no resources attached</summary>
            {quietVpcs.map(vpcSection)}
          </details>
        )}

        <svg ref={svg} className="nm-wires" aria-hidden="true">
          <defs>
            {["in", "out", "link"].map(kind => (
              <marker key={kind} id={`nm-head-${kind}`} viewBox="0 0 8 8" refX="7" refY="4" markerWidth="7" markerHeight="7" orient="auto">
                <path d="M0,0 L8,4 L0,8 Z" className={`nm-packet-${kind}`} />
              </marker>
            ))}
          </defs>
          <g />
        </svg>
      </div>
    </div>
  );
}
