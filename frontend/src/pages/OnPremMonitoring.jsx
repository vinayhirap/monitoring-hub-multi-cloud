import { useCallback, useEffect, useId, useState } from "react";
import { Link } from "react-router-dom";
import { getLiveAccounts } from "../api/api";
import { listTargets, listEvents, listFlows, listScans, listCollectors, requestScan, listHosts, setHostParent, createTarget, updateTarget, deleteTarget } from "../api/onprem";
import { useAuth } from "../auth/AuthContext";
import { KINDS, targetState, formatBps, buildMap } from "../utils/onpremView";
import { PageHeader, Badge, FilterBar, DataTable, EmptyState, ConfirmDialog, Panel, SegmentedControl } from "../components/ui";
import OnPremSetupGuide from "./OnPremSetupGuide";
import "./OnPremMonitoring.css";

const EMPTY = { id: null, aws_account_id: "", kind: "snmp", name: "", address: "", port: "", credential_profile: "default", enabled: true, parent_id: "" };
const STATE_LABEL = { up: "Up", down: "Down", stale: "No recent data", waiting: "Waiting for collector", off: "Paused" };

const PROTOCOLS = { 1: "ICMP", 6: "TCP", 17: "UDP" };
const formatBytes = n => n >= 1e9 ? `${(n / 1e9).toFixed(1)} GB` : n >= 1e6 ? `${(n / 1e6).toFixed(1)} MB` : `${Math.ceil(n / 1e3)} KB`;

const TONE = { up: "ok", down: "crit", stale: "warn", waiting: "warn", off: "mute" };
const TABS = [
  { key: "devices", label: "Devices" }, { key: "map", label: "Network map" }, { key: "find", label: "Find devices" },
  { key: "activity", label: "Traffic and messages" }, { key: "setup", label: "Setup guide" },
];
const StateBadge = ({ state }) => <Badge tone={TONE[state]}>{STATE_LABEL[state]}</Badge>;

// Same behaviour as the dialogs elsewhere: Esc or a click outside closes it.
function Modal({ title, onClose, wide, children }) {
  const id = useId();
  useEffect(() => {
    const onKey = e => { if (e.key === "Escape") onClose(); };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [onClose]);
  return (
    <div className="ui-scrim" onMouseDown={e => { if (e.target === e.currentTarget) onClose(); }}>
      <div className={`ui-dialog op-dialog${wide ? " op-dialog-wide" : ""}`} role="dialog" aria-modal="true" aria-labelledby={id}>
        <h2 id={id} className="ui-h2">{title}</h2>
        {children}
      </div>
    </div>
  );
}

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

  const columns = [
    { key: "address", header: "Address", render: f => <span className="op-mono">{f.address}</span> },
    { key: "name", header: "Name", sort: f => f.name, render: f => f.name || "—" },
    { key: "add", header: <span className="op-sr">Add</span>, render: f => <span className="op-rowactions">{known.has(f.address)
      ? <Badge tone="ok">Monitored</Badge>
      : <button type="button" className="ui-btn" onClick={() => onAdd({ project: id, address: f.address, name: f.name || f.address })}>Add</button>}</span> },
  ];

  return (
    <Panel flush title="Find devices on a subnet" subtitle="The project's collector pings each address. No login is sent.">
      <form className="op-inline" onSubmit={start}>
        <select className="ui-input" aria-label="Project to scan from" value={id} onChange={e => setProject(e.target.value)}>
          {projects.map(p => <option key={p.id} value={p.id}>{p.name}</option>)}
        </select>
        <input className="ui-input op-mono" aria-label="Subnet" placeholder="10.20.1.0/24" required value={cidr}
          onChange={e => setCidr(e.target.value)} />
        <button className="ui-btn ui-btn-primary" disabled={waiting}>{waiting ? "Scanning…" : "Scan"}</button>
      </form>
      {error && <p className="op-note is-crit" role="alert">{error}</p>}
      {waiting && <p className="op-note">Waiting for the collector to scan {scan.cidr}. This can take a minute or two.</p>}
      {scan?.status === "failed" && <p className="op-note is-crit" role="alert">Last scan of {scan.cidr} failed: {scan.error}</p>}
      {scan?.status === "done" && (
        <DataTable columns={columns} rows={scan.found} rowKey={f => f.address}
          empty={<EmptyState title={`Nothing on ${scan.cidr} answered ping`} />} />
      )}
    </Panel>
  );
}

const since = seconds => seconds < 3600 ? `${Math.round(seconds / 60)} min`
  : seconds < 86400 ? `${Math.round(seconds / 3600)} h` : `${Math.round(seconds / 86400)} days`;

// One line per site that needs attention; a single quiet line when everything reports.
function CollectorStatus({ projects, targets, collectors }) {
  const problems = [];
  let healthy = 0;
  for (const p of projects) {
    const mine = collectors.filter(c => c.aws_account_id === p.id);
    const watched = targets.some(t => t.aws_account_id === p.id);
    const live = mine.find(c => !c.silent);
    if (live) {
      healthy += 1;
      if (live.outdated) problems.push({ id: p.id, tone: "is-warn", text: `${p.name}: collector is version ${live.version || "unknown"}, the latest is ${live.latest}. Update it from the setup guide.` });
    } else if (mine.length) {
      problems.push({ id: p.id, tone: "is-crit", text: `${p.name}: collector has sent nothing for ${since(mine[0].age_seconds)}. This site is not being monitored.` });
    } else if (watched) {
      problems.push({ id: p.id, tone: "is-crit", text: `${p.name}: no collector is installed, so its devices are not being checked.` });
    }
  }
  if (!problems.length) return healthy ? <p className="op-hint">{healthy === 1 ? "Collector is" : `${healthy} collectors are`} reporting.</p> : null;
  return <div>{problems.map(x => <p key={x.id} className={`op-note ${x.tone}`} role="status">{x.text}</p>)}</div>;
}

export default function OnPremMonitoring() {
  const { hasPermission } = useAuth();
  const canManage = hasPermission("hostagents.manage");
  const [projects, setProjects] = useState([]);
  const [targets, setTargets] = useState([]);
  const [events, setEvents] = useState([]);
  const [flows, setFlows] = useState([]);
  const [hosts, setHosts] = useState([]);
  const [collectors, setCollectors] = useState([]);
  const [filter, setFilter] = useState("");
  const [form, setForm] = useState(null);
  const [openPorts, setOpenPorts] = useState(null);
  const [removing, setRemoving] = useState(null);
  const [tab, setTab] = useState("devices");
  const [state, setState] = useState("all");
  const [query, setQuery] = useState("");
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
      listHosts().then(setHosts).catch(() => setHosts([]));
      listCollectors().then(setCollectors).catch(() => setCollectors([]));   // the rest of the page works without it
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

  async function remove() {
    try { await deleteTarget(removing.id); await load(); } catch (err) { setError(err.detail || err.message); }
    setRemoving(null);
  }

  const shown = targets.filter(t => !filter || String(t.aws_account_id) === filter);
  const group = t => { const v = targetState(t); return v === "stale" || v === "waiting" ? "nodata" : v; };
  const count = key => shown.filter(t => group(t) === key).length;
  const needle = query.trim().toLowerCase();
  const rows = shown.filter(t => (state === "all" || group(t) === state)
    && (!needle || [t.name, t.address, t.account_name].some(v => String(v || "").toLowerCase().includes(needle))));
  const set = key => e => setForm(f => ({ ...f, [key]: e.target.type === "checkbox" ? e.target.checked : e.target.value }));
  const inScope = item => shown.some(t => t.aws_account_id === item.aws_account_id);

  const map = buildMap(shown);
  const shownEvents = events.filter(inScope);
  const shownFlows = flows.filter(inScope);
  const shownHosts = hosts.filter(inScope);
  const portsOf = targets.find(t => t.id === openPorts);
  const ready = !off && projects.length > 0;

  const changeParent = async (host, value) => {
    try {
      await setHostParent(host.id, value ? Number(value) : null);
      setError("");
      await load();
    } catch (e) { setError(e.detail || e.message); }
  };
  const addNew = () => { setError(""); setForm({ ...EMPTY, aws_account_id: filter || String(projects[0]?.id ?? "") }); };
  // Opens the form pre-filled. A ping check by default: a reported address is not proof it may get the SNMP login.
  const addFromMap = n => {
    setError("");
    setForm({ ...EMPTY, aws_account_id: String(n.project), kind: "ping", name: n.name.slice(0, 100), address: n.address || "" });
  };
  const edit = t => {
    setError("");
    setForm({ ...EMPTY, ...t, aws_account_id: String(t.aws_account_id), port: t.port ?? "", parent_id: t.parent_id ?? "",
      credential_profile: t.credential_profile || "default", enabled: !!t.enabled });
  };

  const columns = [
    { key: "state", header: "State", sort: t => targetState(t), render: t => <StateBadge state={targetState(t)} /> },
    { key: "name", header: "Name", sort: t => t.name, render: t => (
      <span className="op-cell">
        <span>{t.name}</span>
        <span className="op-hint" title="Use this ID for SLOs and the status page">{t.resource_type || (t.kind === "snmp" ? "netdevice" : "netcheck")}:{t.id}
          {t.parent_id ? `, through ${targets.find(p => p.id === t.parent_id)?.name}` : ""}</span>
        {targetState(t) === "down" && t.last_error && <span className="op-hint is-crit">{t.last_error}</span>}
        {t.info && <span className="op-hint" title={t.info}>{t.info.slice(0, 60)}</span>}
      </span>
    ) },
    { key: "kind", header: "Type", sort: t => KINDS[t.kind].label, render: t => KINDS[t.kind].label },
    { key: "address", header: "Address", sort: t => t.address, render: t => <span className="op-mono">{t.address}{t.port ? `:${t.port}` : ""}</span> },
    { key: "project", header: "Project", sort: t => t.account_name, render: t => <span className="op-cell"><span>{t.account_name}</span><span className="op-hint">{t.site}</span></span> },
    { key: "checked", header: "Last checked", sort: t => t.last_checked_at || "", render: t => t.last_checked_at ? new Date(t.last_checked_at).toLocaleTimeString() : "—" },
    { key: "actions", header: <span className="op-sr">Actions</span>, render: t => (
      <span className="op-rowactions">
        {t.ports.length > 0 && <button type="button" className="ui-btn" onClick={() => setOpenPorts(t.id)}>Ports ({t.ports.length})</button>}
        {t.last_checked_at && <Link className="ui-btn" to={`/accounts/${t.aws_account_id}/${t.resource_type}`}>Charts</Link>}
        {canManage && <>
          <button type="button" className="ui-btn" onClick={() => edit(t)} aria-label={`Edit ${t.name}`}>Edit</button>
          <button type="button" className="ui-btn op-delete" onClick={() => setRemoving(t)} aria-label={`Delete ${t.name}`}>Delete</button>
        </>}
      </span>
    ) },
  ];

  const toSetup = <button type="button" className="ui-btn" onClick={() => setTab("setup")}>Open the setup guide</button>;
  const emptyDevices = shown.length === 0
    ? <EmptyState title="Nothing monitored yet" body="Install a collector, then add a device or check."
        action={<span className="op-empty-actions">{toSetup}{canManage && <button type="button" className="ui-btn ui-btn-primary" onClick={addNew}>Add device or check</button>}</span>} />
    : <EmptyState title="Nothing matches these filters" action={<button type="button" className="ui-btn" onClick={() => { setState("all"); setQuery(""); }}>Clear filters</button>} />;

  return (
    <div className="op-page">
      <PageHeader title="On-Prem Monitoring"
        subtitle={<>Routers, switches, firewalls and service checks. Servers are under <Link to="/host-agents">Host Agents</Link>.</>}
        actions={ready && <>
          <select className="ui-input" aria-label="Project" value={filter} onChange={e => setFilter(e.target.value)}>
            <option value="">All projects</option>
            {projects.map(p => <option key={p.id} value={p.id}>{p.name}</option>)}
          </select>
          <button type="button" className="ui-btn" onClick={load}>Refresh</button>
          {canManage && <button type="button" className="ui-btn ui-btn-primary" onClick={addNew}>Add device or check</button>}
        </>} />

      {off && <Panel><EmptyState title="On-prem monitoring is turned off" body="Set HOST_AGENT_ENABLED=true in the server's .env file and restart." /></Panel>}
      {!form && (error || loadError) && <p className="op-note is-crit" role="alert">{error || loadError}</p>}
      {!loading && !off && !loadError && !projects.length && (
        <Panel><EmptyState title="No on-prem project yet" action={<Link className="ui-btn ui-btn-primary" to="/onboarding">Onboard a project</Link>} /></Panel>
      )}

      {ready && (
        <>
          <CollectorStatus projects={projects.filter(p => !filter || String(p.id) === filter)} targets={targets} collectors={collectors} />

          <SegmentedControl label="On-prem views" options={TABS} value={tab} onChange={setTab} />

          {tab === "devices" && (
            <>
              <FilterBar active={state} onChange={setState} search={query} onSearch={setQuery} placeholder="Search name or address"
                chips={[
                  { key: "all", label: "All", count: shown.length },
                  { key: "up", label: "Up", tone: "ok", count: count("up") },
                  { key: "down", label: "Down", tone: "crit", count: count("down") },
                  { key: "nodata", label: "No data", tone: "warn", count: count("nodata") },
                  { key: "off", label: "Paused", tone: "mute", count: count("off") },
                ]} />
              <Panel flush>
                <DataTable columns={columns} rows={rows} rowKey={t => t.id} loading={loading} empty={emptyDevices}
                  initialSort={{ key: "name", dir: "asc" }} />
              </Panel>
              {shownHosts.length > 0 && (
                <Panel flush title="Servers with the Host Agent" subtitle="Choose the device each one is connected through.">
                  <DataTable rows={shownHosts} rowKey={h => h.id} columns={[
                    { key: "hostname", header: "Server", sort: h => h.hostname, render: h => <span className="op-mono">{h.hostname}</span> },
                    { key: "account_name", header: "Project" },
                    { key: "parent", header: "Connected through", render: h => (
                      <select className="ui-input" aria-label={`${h.hostname} is connected through`} disabled={!canManage}
                        value={h.parent_id ?? ""} onChange={e => changeParent(h, e.target.value)}>
                        <option value="">Nothing</option>
                        {targets.filter(t => t.aws_account_id === h.aws_account_id).map(t => <option key={t.id} value={t.id}>{t.name}</option>)}
                      </select>
                    ) },
                  ]} />
                </Panel>
              )}
            </>
          )}

          {tab === "map" && (
            <Panel title="Network map" subtitle="Built from “Connected through” and what devices report over LLDP or CDP.">
              {map.length > 0
                ? <div className="op-map"><ul>{map.map(n => <MapNode key={n.key} node={n} onAdd={canManage ? addFromMap : null} />)}</ul></div>
                : <EmptyState title="No links yet" body="Set “Connected through” on a device, or enable LLDP or CDP on your switches." />}
            </Panel>
          )}

          {tab === "find" && (canManage
            ? <SubnetScan projects={projects} targets={targets} onAdd={addFromMap} />
            : <Panel><EmptyState title="Scanning needs manage access" /></Panel>)}

          {tab === "activity" && (
            <>
              <Panel flush title="Top traffic" subtitle="Busiest conversations in the last hour.">
                <DataTable rows={shownFlows} rowKey={f => `${f.name}-${f.src}-${f.dst}-${f.protocol}-${f.port}`}
                  empty={<EmptyState title="No traffic data" body="Send NetFlow, IPFIX or sFlow to the collector." action={toSetup} />}
                  columns={[
                    { key: "name", header: "Seen by" },
                    { key: "src", header: "From", render: f => <span className="op-mono">{f.src}</span> },
                    { key: "dst", header: "To", render: f => <span className="op-mono">{f.dst}</span> },
                    { key: "protocol", header: "Protocol / port", render: f => `${PROTOCOLS[f.protocol] || f.protocol}${f.port ? ` / ${f.port}` : ""}` },
                    { key: "bytes", header: "Data", num: true, sort: f => f.bytes, render: f => formatBytes(f.bytes) },
                  ]} />
              </Panel>
              <Panel flush title="Device messages" subtitle="Syslog, SNMP traps and configuration changes.">
                <DataTable rows={shownEvents} rowKey={e => e.id}
                  empty={<EmptyState title="No messages" body="Point a device's syslog or traps at the collector." action={toSetup} />}
                  columns={[
                    { key: "received_at", header: "Time", sort: e => e.received_at, render: e => new Date(e.received_at).toLocaleString() },
                    { key: "name", header: "Device", sort: e => e.name },
                    { key: "source", header: "Source", render: e => <Badge tone={e.severity <= 3 ? "crit" : "mute"}>{e.source}</Badge> },
                    { key: "message", header: "Message", render: e => <span className="op-message">{e.message}</span> },
                  ]} />
              </Panel>
            </>
          )}
        </>
      )}

      {!off && (tab === "setup" || !ready) && (
        <Panel title="Setup guide" subtitle="Open a step to see its commands.">
          <OnPremSetupGuide projects={projects} canManage={canManage && !off} />
        </Panel>
      )}

      {form && (
        <Modal title={form.id ? "Edit device or check" : "Add device or check"} onClose={() => { setForm(null); setError(""); }}>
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
            <label>Name<input className="ui-input" autoFocus required maxLength={100} value={form.name} onChange={set("name")} placeholder="Core switch 1" /></label>
            <label>{KINDS[form.kind].address}<input className="ui-input" required maxLength={255} value={form.address} onChange={set("address")} placeholder={KINDS[form.kind].example} /></label>
            {(form.kind === "tcp" || form.kind === "snmp") && (
              <label>Port<input className="ui-input" type="number" min={1} max={65535} required={form.kind === "tcp"}
                value={form.port} onChange={set("port")} placeholder={form.kind === "snmp" ? "161" : "3306"} /></label>
            )}
            {form.kind === "snmp" && (
              <label>SNMP login profile<input className="ui-input" pattern="[A-Za-z0-9_\-]*" maxLength={50} value={form.credential_profile} onChange={set("credential_profile")} />
                <span className="op-hint">A name in the collector&apos;s config. Passwords are never entered here.</span></label>
            )}
            <label>Connected through (optional)
              <select className="ui-input" value={form.parent_id ?? ""} onChange={set("parent_id")}>
                <option value="">Nothing</option>
                {targets.filter(t => String(t.aws_account_id) === String(form.aws_account_id) && t.id !== form.id)
                  .map(t => <option key={t.id} value={t.id}>{t.name}</option>)}
              </select>
              <span className="op-hint">While that device is down, alerts from this one stay silent.</span></label>
            <label className="op-check"><input type="checkbox" checked={form.enabled} onChange={set("enabled")} /> Monitor this</label>
            {error && <p className="op-note is-crit" role="alert">{error}</p>}
            <div className="ui-dialog-actions">
              <button type="button" className="ui-btn" onClick={() => { setForm(null); setError(""); }}>Cancel</button>
              <button type="submit" className="ui-btn ui-btn-primary">Save</button>
            </div>
          </form>
        </Modal>
      )}

      {portsOf && (
        <Modal wide title={`Ports on ${portsOf.name}`} onClose={() => setOpenPorts(null)}>
          <DataTable dense rows={portsOf.ports} rowKey={p => p.name} columns={[
            { key: "name", header: "Port", sort: p => p.name },
            { key: "up", header: "State", render: p => <Badge tone={p.up ? "ok" : p.seen_up ? "crit" : "mute"}>{p.up ? "Up" : p.seen_up ? "Down" : "Not connected"}</Badge> },
            { key: "in_bps", header: "In", num: true, render: p => formatBps(p.in_bps) },
            { key: "out_bps", header: "Out", num: true, render: p => formatBps(p.out_bps) },
            { key: "util", header: "Use in / out", num: true, render: p => [p.in_util_pct, p.out_util_pct].map(v => v == null ? "—" : `${v}%`).join(" / ") },
            { key: "errors_per_min", header: "Errors per min", num: true, render: p => p.errors_per_min ?? "-" },
          ]} />
          <div className="ui-dialog-actions"><button type="button" className="ui-btn" onClick={() => setOpenPorts(null)}>Close</button></div>
        </Modal>
      )}

      <ConfirmDialog open={!!removing} danger title="Delete this device or check?" confirmLabel="Delete"
        body={removing && <>Deleting <strong>{removing.name}</strong> also removes its history charts.</>}
        onConfirm={remove} onCancel={() => setRemoving(null)} />
    </div>
  );
}
