import { useCallback, useEffect, useState } from "react";
import { Link } from "react-router-dom";
import { getLiveAccounts } from "../api/api";
import { listTargets, listEvents, listFlows, listScans, requestScan, listHosts, setHostParent, createTarget, updateTarget, deleteTarget } from "../api/onprem";
import { useAuth } from "../auth/AuthContext";
import { KINDS, targetState, formatBps, buildMap } from "../utils/onpremView";
import OnPremSetupGuide from "./OnPremSetupGuide";
import "./OnPremMonitoring.css";

const EMPTY = { id: null, aws_account_id: "", kind: "snmp", name: "", address: "", port: "", credential_profile: "default", enabled: true, parent_id: "" };
const STATE_LABEL = { up: "Up", down: "Down", stale: "No recent data", waiting: "Waiting for collector", off: "Paused" };

const PROTOCOLS = { 1: "ICMP", 6: "TCP", 17: "UDP" };
const formatBytes = n => n >= 1e9 ? `${(n / 1e9).toFixed(1)} GB` : n >= 1e6 ? `${(n / 1e6).toFixed(1)} MB` : `${Math.ceil(n / 1e3)} KB`;

function MapNode({ node, onAdd }) {
  const state = node.target ? targetState(node.target) : null;
  return (
    <li>
      {state && <span className={`op-state op-${state}`}>{STATE_LABEL[state]}</span>} <strong>{node.name}</strong>
      <small>{[node.address, node.via, node.target ? "" : "not monitored"].filter(Boolean).join(" · ")}</small>
      {!node.target && onAdd && <button type="button" className="ui-btn" onClick={() => onAdd(node)}>Add</button>}
      {node.children.length > 0 && <ul>{node.children.map(c => <MapNode key={c.key} node={c} onAdd={onAdd} />)}</ul>}
    </li>
  );
}

function SubnetScan({ projects, targets, onAdd }) {
  const [project, setProject] = useState("");
  const [cidr, setCidr] = useState("");
  const [scans, setScans] = useState([]);
  const [error, setError] = useState("");
  const id = Number(project || projects[0].id);
  const scan = scans.find(s => s.aws_account_id === id);
  const waiting = scan && (scan.status === "pending" || scan.status === "running");
  const known = new Set(targets.filter(t => t.aws_account_id === id).map(t => t.address));

  const refresh = () => listScans().then(setScans).catch(() => {});
  useEffect(() => { refresh(); }, []);
  useEffect(() => {
    if (!waiting) return undefined;
    const timer = setInterval(refresh, 10000);
    return () => clearInterval(timer);
  }, [waiting]);

  async function start(e) {
    e.preventDefault(); setError("");
    try { await requestScan({ aws_account_id: id, cidr }); await refresh(); }
    catch (err) { setError(err.detail || err.message); }
  }

  return (
    <>
      <h2 className="ui-h2">Find devices on a subnet</h2>
      <form className="op-pick" onSubmit={start}>
        <select className="ui-input" aria-label="Project to scan from" value={id} onChange={e => setProject(e.target.value)}>
          {projects.map(p => <option key={p.id} value={p.id}>{p.name}</option>)}
        </select>
        <input className="ui-input" aria-label="Subnet" placeholder="10.20.1.0/24" required value={cidr}
          onChange={e => setCidr(e.target.value)} />
        <button className="ui-btn" disabled={waiting}>{waiting ? "Scanning…" : "Scan"}</button>
      </form>
      {error && <p className="op-error" role="alert">{error}</p>}
      {waiting && <p>Waiting for the collector. This can take a minute or two.</p>}
      {scan?.status === "failed" && <p className="op-error" role="alert">{scan.error}</p>}
      {scan?.status === "done" && (scan.found.length === 0 ? <p>Nothing on {scan.cidr} answered ping.</p> : (
        <div className="op-scroll">
          <table className="ui-table">
            <thead><tr><th>Address</th><th>Name</th><th></th></tr></thead>
            <tbody>{scan.found.map(f => (
              <tr key={f.address}><td>{f.address}</td><td>{f.name}</td>
                <td>{known.has(f.address) ? "Monitored" : <button type="button" className="ui-btn"
                  onClick={() => onAdd({ project: id, address: f.address, name: f.name || f.address })}>Add</button>}</td></tr>
            ))}</tbody>
          </table>
        </div>
      ))}
    </>
  );
}

export default function OnPremMonitoring() {
  const { hasPermission } = useAuth();
  const canManage = hasPermission("hostagents.manage");
  const [projects, setProjects] = useState([]);
  const [targets, setTargets] = useState([]);
  const [events, setEvents] = useState([]);
  const [flows, setFlows] = useState([]);
  const [hosts, setHosts] = useState([]);
  const [filter, setFilter] = useState("");
  const [form, setForm] = useState(null);
  const [openPorts, setOpenPorts] = useState(null);
  const [error, setError] = useState("");
  const [loadError, setLoadError] = useState("");
  const [loading, setLoading] = useState(true);
  const [off, setOff] = useState(false);

  const load = useCallback(async () => {
    try {
      const [accounts, rows] = await Promise.all([getLiveAccounts(), listTargets()]);
      const seen = new Map(accounts.filter(a => a.provider === "onprem").map(a => [a.id, a.account_name]));
      setProjects([...seen].map(([id, name]) => ({ id, name })).sort((a, b) => a.name.localeCompare(b.name)));
      setTargets(rows); setLoadError("");
      listEvents().then(setEvents).catch(() => setEvents([]));
      listFlows().then(setFlows).catch(() => setFlows([]));
      listHosts().then(setHosts).catch(() => setHosts([]));   // the rest of the page works without it
    } catch (e) {
      if (e?.status === 404) setOff(true); else setLoadError(e.detail || e.message);
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    load();
    const timer = setInterval(load, 30000);
    return () => clearInterval(timer);
  }, [load]);

  async function save(e) {
    e.preventDefault();
    const body = {
      aws_account_id: Number(form.aws_account_id), kind: form.kind, name: form.name, address: form.address,
      port: form.port === "" ? null : Number(form.port), enabled: form.enabled,
      credential_profile: form.kind === "snmp" ? form.credential_profile : null,
      parent_id: form.parent_id ? Number(form.parent_id) : null,
    };
    try {
      if (form.id) await updateTarget(form.id, body); else await createTarget(body);
      setForm(null); await load();
    } catch (err) {
      setError(err.detail || err.message);
    }
  }

  async function remove(t) {
    if (!window.confirm(`Delete ${t.name}? Its history charts are removed.`)) return;
    try { await deleteTarget(t.id); await load(); } catch (err) { setError(err.detail || err.message); }
  }

  const shown = targets.filter(t => !filter || String(t.aws_account_id) === filter);
  const count = state => shown.filter(t => targetState(t) === state).length;
  const set = key => e => setForm(f => ({ ...f, [key]: e.target.type === "checkbox" ? e.target.checked : e.target.value }));

  const map = buildMap(shown);
  const shownEvents = events.filter(e => shown.some(t => t.aws_account_id === e.aws_account_id));
  const shownFlows = flows.filter(f => shown.some(t => t.aws_account_id === f.aws_account_id));
  const shownHosts = hosts.filter(h => shown.some(t => t.aws_account_id === h.aws_account_id));
  const changeParent = async (host, value) => {
    try {
      await setHostParent(host.id, value ? Number(value) : null);
      setError("");
      await load();
    } catch (e) { setError(e.detail || e.message); }
  };
  // Opens the form pre-filled. A ping check by default: a reported address is not proof it may get the SNMP login.
  const addFromMap = n => {
    setError("");
    setForm({ ...EMPTY, aws_account_id: String(n.project), kind: "ping", name: n.name.slice(0, 100), address: n.address || "" });
    window.scrollTo({ top: 0, behavior: "smooth" });
  };

  return (
    <div className="op-page">
      <header className="op-head">
        <div>
          <h1>On-Prem Monitoring</h1>
          <p>Routers, switches, firewalls and service checks. Servers are under <Link to="/host-agents">Host Agents</Link>.</p>
        </div>
        {canManage && !off && projects.length > 0 && (
          <button type="button" className="ui-btn ui-btn-primary"
            onClick={() => { setError(""); setForm({ ...EMPTY, aws_account_id: filter || String(projects[0]?.id ?? "") }); }}>
            Add device or check
          </button>
        )}
      </header>

      {off && <p className="op-warn" role="alert">This is turned off on the server. Set HOST_AGENT_ENABLED=true in the hub&apos;s .env and restart.</p>}
      {(error || loadError) && <p className="op-error" role="alert">{error || loadError}</p>}
      {!loading && !off && !loadError && !projects.length && <p className="op-warn">No on-prem project yet. <Link to="/onboarding">Onboard one first</Link>.</p>}

      {!off && projects.length > 0 && (
        <>
          <div className="op-bar">
            <select className="ui-input" aria-label="Project" value={filter} onChange={e => setFilter(e.target.value)}>
              <option value="">All projects</option>
              {projects.map(p => <option key={p.id} value={p.id}>{p.name}</option>)}
            </select>
            <span className="op-up">{count("up")} up</span>
            <span className="op-down">{count("down")} down</span>
            <span>{count("stale") + count("waiting")} without data</span>
          </div>

          {form && (
            <form className="op-form" onSubmit={save}>
              <label>Project
                <select className="ui-input" required disabled={!!form.id} value={form.aws_account_id} onChange={set("aws_account_id")}>
                  {projects.map(p => <option key={p.id} value={p.id}>{p.name}</option>)}
                </select>
              </label>
              <label>Type
                <select className="ui-input" disabled={!!form.id} value={form.kind} onChange={set("kind")}>
                  {Object.entries(KINDS).map(([id, k]) => <option key={id} value={id}>{k.label}</option>)}
                </select>
              </label>
              <label>Name<input className="ui-input" required maxLength={100} value={form.name} onChange={set("name")} placeholder="Core switch 1" /></label>
              <label>{KINDS[form.kind].address}<input className="ui-input" required maxLength={255} value={form.address} onChange={set("address")} placeholder={KINDS[form.kind].example} /></label>
              {(form.kind === "tcp" || form.kind === "snmp") && (
                <label>Port<input className="ui-input" type="number" min={1} max={65535} required={form.kind === "tcp"}
                  value={form.port} onChange={set("port")} placeholder={form.kind === "snmp" ? "161" : "3306"} /></label>
              )}
              {form.kind === "snmp" && (
                <label>SNMP login profile<input className="ui-input" pattern="[A-Za-z0-9_\-]*" maxLength={50} value={form.credential_profile} onChange={set("credential_profile")} />
                  <small>A name in the collector&apos;s config. Passwords are never entered here.</small></label>
              )}
              <label>Connected through (optional)
                <select className="ui-input" value={form.parent_id ?? ""} onChange={set("parent_id")}>
                  <option value="">Nothing</option>
                  {targets.filter(t => String(t.aws_account_id) === String(form.aws_account_id) && t.id !== form.id)
                    .map(t => <option key={t.id} value={t.id}>{t.name}</option>)}
                </select>
                <small>While that device is down, alerts from this one stay silent.</small></label>
              <label className="op-check"><input type="checkbox" checked={form.enabled} onChange={set("enabled")} /> Monitor this</label>
              <div className="op-actions">
                <button type="button" className="ui-btn" onClick={() => setForm(null)}>Cancel</button>
                <button type="submit" className="ui-btn ui-btn-primary">Save</button>
              </div>
            </form>
          )}

          {loading ? <p>Loading…</p> : !shown.length ? <p className="op-empty">Nothing added yet.</p> : (
            <div className="op-scroll">
              <table className="op-table">
                <thead><tr><th>Status</th><th>Name</th><th>Type</th><th>Address</th><th>Project</th><th>Last checked</th><th><span className="op-sr">Actions</span></th></tr></thead>
                <tbody>
                  {shown.map(t => {
                    const state = targetState(t);
                    return [
                      <tr key={t.id}>
                        <td><span className={`op-state op-${state}`}>{STATE_LABEL[state]}</span>{state === "down" && t.last_error && <small>{t.last_error}</small>}</td>
                        <td>{t.name}<small title="Use this ID for SLOs and the status page">ID {t.kind === "snmp" ? "netdevice" : "netcheck"}:{t.id}</small>{t.parent_id && <small>Through {targets.find(p => p.id === t.parent_id)?.name}</small>}{t.info && <small title={t.info}>{t.info.slice(0, 60)}</small>}</td>
                        <td>{KINDS[t.kind].label}</td>
                        <td>{t.address}{t.port ? `:${t.port}` : ""}</td>
                        <td>{t.account_name}<small>{t.site}</small></td>
                        <td>{t.last_checked_at ? new Date(t.last_checked_at).toLocaleTimeString() : "-"}</td>
                        <td className="op-row-actions">
                          {t.ports.length > 0 && <button type="button" className="ui-btn" aria-expanded={openPorts === t.id} onClick={() => setOpenPorts(openPorts === t.id ? null : t.id)}>Ports ({t.ports.length})</button>}
                          {t.last_checked_at && <Link className="ui-btn" to={`/accounts/${t.aws_account_id}/${t.resource_type}`}>Charts</Link>}
                          {canManage && <button type="button" className="ui-btn" onClick={() => setForm({ ...EMPTY, ...t, aws_account_id: String(t.aws_account_id), port: t.port ?? "", parent_id: t.parent_id ?? "", credential_profile: t.credential_profile || "default", enabled: !!t.enabled })}>Edit</button>}
                          {canManage && <button type="button" className="ui-btn" onClick={() => remove(t)}>Delete</button>}
                        </td>
                      </tr>,
                      openPorts === t.id && (
                        <tr key={`${t.id}-ports`}><td colSpan={7}>
                          <table className="op-table">
                            <thead><tr><th>Port</th><th>State</th><th>In</th><th>Out</th><th>Use in / out</th><th>Errors per min</th></tr></thead>
                            <tbody>{t.ports.map(p => (
                              <tr key={p.name}><td>{p.name}</td><td>{p.up ? "Up" : p.seen_up ? "Down" : "Not connected"}</td>
                                <td>{formatBps(p.in_bps)}</td><td>{formatBps(p.out_bps)}</td>
                                <td>{p.in_util_pct ?? "-"}% / {p.out_util_pct ?? "-"}%</td><td>{p.errors_per_min ?? "-"}</td></tr>
                            ))}</tbody>
                          </table>
                        </td></tr>
                      ),
                    ];
                  })}
                </tbody>
              </table>
            </div>
          )}

          {shownHosts.length > 0 && (
            <>
              <h2 className="ui-h2">Servers with the Host Agent</h2>
              <div className="op-scroll">
                <table className="ui-table">
                  <thead><tr><th>Server</th><th>Project</th><th>Connected through</th></tr></thead>
                  <tbody>{shownHosts.map(h => (
                    <tr key={h.id}><td>{h.hostname}</td><td>{h.account_name}</td>
                      <td><select className="ui-input" aria-label={`${h.hostname} is connected through`} disabled={!canManage}
                                  value={h.parent_id ?? ""} onChange={e => changeParent(h, e.target.value)}>
                        <option value="">Nothing</option>
                        {targets.filter(t => t.aws_account_id === h.aws_account_id)
                          .map(t => <option key={t.id} value={t.id}>{t.name}</option>)}
                      </select></td></tr>
                  ))}</tbody>
                </table>
              </div>
            </>
          )}

          {shownFlows.length > 0 && (
            <>
              <h2 className="ui-h2">Top traffic (last hour)</h2>
              <div className="op-scroll">
                <table className="ui-table">
                  <thead><tr><th>Seen by</th><th>From</th><th>To</th><th>Protocol / port</th><th>Data</th></tr></thead>
                  <tbody>{shownFlows.map(f => (
                    <tr key={`${f.name}-${f.src}-${f.dst}-${f.protocol}-${f.port}`}><td>{f.name}</td><td>{f.src}</td>
                      <td>{f.dst}</td><td>{PROTOCOLS[f.protocol] || f.protocol}{f.port ? ` / ${f.port}` : ""}</td>
                      <td>{formatBytes(f.bytes)}</td></tr>
                  ))}</tbody>
                </table>
              </div>
            </>
          )}

          {shownEvents.length > 0 && (
            <>
              <h2 className="ui-h2">Device messages</h2>
              <div className="op-scroll">
                <table className="ui-table">
                  <thead><tr><th>Time</th><th>Device</th><th>Source</th><th>Message</th></tr></thead>
                  <tbody>{shownEvents.map(e => (
                    <tr key={e.id}><td>{new Date(e.received_at).toLocaleString()}</td><td>{e.name}</td>
                      <td>{e.source}{e.severity <= 3 ? " (error)" : ""}</td><td>{e.message}</td></tr>
                  ))}</tbody>
                </table>
              </div>
            </>
          )}

          {canManage && projects.length > 0 && <SubnetScan projects={projects} targets={targets} onAdd={addFromMap} />}

          {map.length > 0 && (
            <>
              <h2 className="ui-h2">Network map</h2>
              <div className="op-scroll op-map">
                <ul>{map.map(n => <MapNode key={n.key} node={n} onAdd={canManage ? addFromMap : null} />)}</ul>
              </div>
            </>
          )}
        </>
      )}

      <h2 className="ui-h2">Setup guide</h2>
      <OnPremSetupGuide projects={projects} canManage={canManage && !off} />
    </div>
  );
}
