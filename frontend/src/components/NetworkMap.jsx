// Network map for one account: per VPC / VNet, its gateways, subnets (grouped by zone) with what runs in each, route
// tables with their routes, and security groups. Clicking anything highlights its whole path (utils/networkPath.js).
import { useState, useEffect, useMemo } from "react";
import { getNetworkMap } from "../api/api";
import { describePath, tracePath } from "../utils/networkPath";
import { CloudServiceIcon } from "./cloud-icons";
import { AlertTriangleIcon, ExternalLinkIcon, XIcon } from "./icons";
import "./NetworkMap.css";

const GATEWAY_LABEL = { igw: "Internet gateway", eigw: "Egress-only IGW", natgw: "NAT gateway", vgw: "VPN gateway",
  peering: "Peering", tgw: "Transit gateway", endpoint: "Endpoint" };

export default function NetworkMap({ accountId, provider, onOpen }) {
  const [map, setMap] = useState(null);
  const [error, setError] = useState(null);
  const [busy, setBusy] = useState(true);
  const [selected, setSelected] = useState(null);

  const [request, setRequest] = useState({ n: 0, refresh: false });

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
  const byId = useMemo(() => new Map((map?.resources || []).map(r => [r.id, r])), [map]);

  if (error) return <div className="topo-error"><AlertTriangleIcon size={14} /> Failed to load the network map: {error}</div>;
  if (!map) return <div className="topo-loading">Reading the network from the cloud account… this can take a minute.</div>;

  const state = id => (!hit ? "" : hit.has(id) ? (id === selected ? " nm-on nm-picked" : " nm-on") : " nm-off");
  const pick = id => ({
    role: "button", tabIndex: 0, "aria-pressed": selected === id,
    onClick: e => { e.stopPropagation(); setSelected(s => (s === id ? null : id)); },
    onKeyDown: e => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); e.stopPropagation(); setSelected(s => (s === id ? null : id)); } },
  });
  const chip = r => (
    <div key={r.id} className={`nm-res${state(r.id)}`} title={r.id} {...pick(r.id)}>
      <CloudServiceIcon provider={provider} service={r.type} size={16} />
      <span className="nm-res-text"><b>{r.name}</b><small>{r.type}{r.state ? ` · ${r.state}` : ""}</small></span>
    </div>
  );
  const picked = selected && byId.get(selected);
  const outside = map.resources.filter(r => !r.subnet_ids.length && !(r.vpc_id && map.vpcs.some(v => v.id === r.vpc_id)));

  return (
    <div className="nm">
      <div className="nm-toolbar">
        <span>{map.vpcs.length} network{map.vpcs.length === 1 ? "" : "s"} · {map.resources.length} resources{map.region ? ` · ${map.region}` : ""}</span>
        <span className="nm-legend"><i className="nm-dot nm-public" /> Public <i className="nm-dot nm-private" /> Private <i className="nm-dot nm-isolated" /> No route out</span>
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

      {map.vpcs.map(v => {
        const zones = [...new Set(v.subnets.map(s => s.az || ""))].sort();
        const unplaced = map.resources.filter(r => r.vpc_id === v.id && !r.subnet_ids.length);
        return (
          <section key={v.id} className={`nm-vpc${state(v.id) === " nm-off" ? " nm-off" : ""}`}>
            <header className="nm-vpc-head">
              <b>{v.name}</b><span className="mono">{v.cidr}</span>{v.is_default && <span className="nm-tag">default</span>}
              <div className="nm-gateways">
                {v.gateways.map(g => (
                  <div key={g.id} className={`nm-gw nm-gw-${g.kind}${state(g.id)}`} title={g.id} {...pick(g.id)}>
                    <b>{GATEWAY_LABEL[g.kind] || g.kind}</b><small>{g.name}{g.detail ? ` · ${g.detail}` : ""}</small>
                  </div>
                ))}
              </div>
            </header>

            <div className="nm-zones">
              {zones.map(z => (
                <div key={z} className="nm-zone">
                  {z && <div className="nm-zone-name">{z}</div>}
                  {v.subnets.filter(s => (s.az || "") === z).map(s => {
                    const table = v.route_tables.find(t => t.id === s.route_table_id);
                    const inside = map.resources.filter(r => r.subnet_ids.includes(s.id));
                    const nats = v.gateways.filter(g => g.subnet_id === s.id);
                    return (
                      <div key={s.id} className={`nm-subnet nm-${s.exposure}${state(s.id)}`} {...pick(s.id)}>
                        <div className="nm-subnet-head"><b>{s.name}</b><span className="mono">{s.cidr}</span></div>
                        <div className="nm-subnet-meta">{s.exposure} · {table ? table.name : "system routes"}{nats.length ? ` · hosts ${nats.map(n => n.name).join(", ")}` : ""}</div>
                        {inside.map(chip)}
                      </div>
                    );
                  })}
                </div>
              ))}
            </div>

            {unplaced.length > 0 && <div className="nm-loose">{unplaced.map(chip)}</div>}

            {v.route_tables.length > 0 && (
              <>
                <div className="nm-heading">Route tables</div>
                <div className="nm-tables">
                  {v.route_tables.map(t => (
                    <div key={t.id} className={`nm-table${state(t.id)}`} {...pick(t.id)}>
                      <div className="nm-subnet-head"><b>{t.name}</b>{t.main && <span className="nm-tag">main</span>}</div>
                      <table><tbody>
                        {t.routes.map((r, i) => (
                          <tr key={i}><td className="mono">{r.destination}</td><td className="mono">{r.target}{r.state === "blackhole" ? " (blackhole)" : ""}</td></tr>
                        ))}
                        {t.routes.length === 0 && <tr><td>No custom routes</td></tr>}
                      </tbody></table>
                    </div>
                  ))}
                </div>
              </>
            )}

            {v.security_groups.length > 0 && (
              <details className="nm-sgs" open={v.security_groups.some(g => hit?.has(g.id)) || undefined}>
                <summary>Security groups and firewall rules ({v.security_groups.length})</summary>
                <div className="nm-tables">
                  {v.security_groups.map(g => (
                    <div key={g.id} className={`nm-table${state(g.id)}`} title={g.id} {...pick(g.id)}>
                      <div className="nm-subnet-head"><b>{g.name}</b></div>
                      {g.rules.map((rule, i) => <div key={i} className="nm-rule mono">{rule}</div>)}
                      {g.rules.length === 0 && <div className="nm-rule">No inbound rules</div>}
                    </div>
                  ))}
                </div>
              </details>
            )}
          </section>
        );
      })}

      {outside.length > 0 && (
        <section className="nm-vpc">
          <header className="nm-vpc-head"><b>Outside any VPC</b><span>Lambda without VPC access, queues, buckets, APIs and other linked services</span></header>
          <div className="nm-loose">{outside.map(chip)}</div>
        </section>
      )}
    </div>
  );
}
