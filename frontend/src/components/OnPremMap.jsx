// On-premises network map: shared by the On-Prem Monitoring page and the Network map tab on Resource Topology.
import { useEffect, useState } from "react";
import { Link } from "react-router-dom";
import { listTargets } from "../api/onprem";
import { buildMap, targetState, STATE_LABEL } from "../utils/onpremView";
import { Badge, EmptyState, Panel } from "./ui";
import "./OnPremMap.css";

const TONE = { up: "ok", down: "crit", stale: "warn", waiting: "warn", off: "mute" };
export const StateBadge = ({ state }) => <Badge tone={TONE[state]}>{STATE_LABEL[state]}</Badge>;

function MapNode({ node, onAdd }) {
  const state = node.target ? targetState(node.target) : null;
  return (
    <li>
      <span className="op-node">
        {state ? <StateBadge state={state} /> : <Badge>Not monitored</Badge>}
        <strong>{node.name}</strong>
        <span className="op-hint">{[node.address, node.via].filter(Boolean).join(", ")}</span>
        {!node.target && onAdd && <button type="button" className="ui-btn" onClick={() => onAdd(node)}>Add</button>}
      </span>
      {node.children.length > 0 && <ul>{node.children.map(c => <MapNode key={c.key} node={c} onAdd={onAdd} />)}</ul>}
    </li>
  );
}

export const MapTree = ({ trees, onAdd }) => (
  <div className="op-map"><ul>{trees.map(n => <MapNode key={n.key} node={n} onAdd={onAdd} />)}</ul></div>
);

const keysOf = n => [n.key, ...n.children.flatMap(keysOf)];

export default function OnPremNetworkMap({ accountId }) {
  const [targets, setTargets] = useState(null);
  const [error, setError] = useState("");

  useEffect(() => {
    let live = true;
    const load = () => listTargets()
      .then(rows => { if (live) { setTargets(rows.filter(t => t.aws_account_id === Number(accountId))); setError(""); } })
      .catch(e => { if (live) setError(e.status === 404 ? "On-premises monitoring is not turned on for this server." : e.detail || e.message); });
    load();
    const timer = setInterval(load, 30000);
    return () => { live = false; clearInterval(timer); };
  }, [accountId]);

  if (error) return <EmptyState title="The network map could not be loaded" body={error} />;
  if (!targets) return <EmptyState title="Loading the network map" />;

  const trees = buildMap(targets);
  const linked = new Set(trees.flatMap(keysOf));
  // A device with no known link still belongs to the site, so it is listed rather than left out.
  const alone = targets.filter(t => !linked.has(`t${t.id}`))
    .map(t => ({ key: `t${t.id}`, name: t.name, address: t.address, via: "", target: t, children: [] }));

  return (
    <Panel title="Network map" subtitle="Built from “Connected through” and what devices report over LLDP or CDP.">
      {targets.length === 0 && <EmptyState title="No devices yet" body="Add switches, routers, firewalls or servers on On-Prem Monitoring." />}
      {trees.length > 0 && <MapTree trees={trees} />}
      {alone.length > 0 && <>
        <p className="op-map-note">Not linked to another device yet</p>
        <MapTree trees={alone} />
      </>}
      <p className="op-map-note"><Link to="/onprem">Open On-Prem Monitoring</Link> to add devices or set how they are connected.</p>
    </Panel>
  );
}
