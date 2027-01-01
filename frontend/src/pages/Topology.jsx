// src/pages/Topology.jsx
// Resource topology for AWS, Azure, GCP and On-Prem. Layout rules live in utils/topologyLayout.js:
// connected resources are stacked together along the request path; resources with no discovered link and
// shared services (keys, network plumbing, governance) are listed below instead of being drawn as if linked.
import { useState, useEffect, useCallback, useMemo } from "react";
import { useParams, useNavigate } from "react-router-dom";
import { getTopology, addManualEdge, deleteManualEdge, getAccount } from "../api/api";
import { useAuth } from "../auth/AuthContext";
import { CloudServiceIcon } from "../components/cloud-icons";
import {
  AlertTriangleIcon, TrashIcon, PlusIcon, InfoIcon, ExternalLinkIcon, XIcon,
} from "../components/icons";
import { buildLayout, laneOf, LANES, traceTree } from "../utils/topologyLayout";
import NetworkMap from "../components/NetworkMap";
import OnPremNetworkMap from "../components/OnPremMap";
import "./Topology.css";

const NODE_W = 208, NODE_H = 60, COL_GAP = 72, ROW_GAP = 12, GROUP_GAP = 26, PAD = 16;
const PREVIEW = 6;
const ACCENT = { protection: "#ef4444", edge: "#38bdf8", entry: "#3b82f6", connectivity: "#60a5fa", compute: "#a855f7",
  data: "#10b981", messaging: "#f59e0b", security: "#ef4444", governance: "#64748b" };

// 2026-09-17: was a small hardcoded AWS-only allowlist (7 service
// keys) that returned null -- no link at all -- for everything else,
// including every Azure/GCP resource. That was correct when it was
// written (ServiceDetail.jsx really was the only detail page and only
// covered those 7), but ServiceDetailRouter.jsx now sends every other
// service key to GenericServiceDetail.jsx, which works for any
// provider -- see that router's own docstring. The route segment is
// simply the resource_type itself, exactly the convention
// ServiceList.jsx's own ServiceCard links already use
// (`/accounts/${id}/${svc.id}`, svc.id === resource_type), so no
// lookup table is needed at all anymore: any non-hidden, non-ghost
// node is clickable now, on every provider.
function detailRoute(node, accountId) {
  if (!node || node.ghost) return null;
  // ?resource= makes the service page open this one resource (same link the Alerts page uses)
  return `/accounts/${accountId}/${node.resource_type}?resource=${encodeURIComponent(node.resource_id)}`;
}

function StateDot({ state }) {
  const s = (state || "").toLowerCase();
  const cls = s === "running" ? "td-green" : s === "stopped" ? "td-muted" : s.includes("term") ? "td-red" : null;
  if (!cls) return null;
  return <span className={`td-dot ${cls}`} title={state} />;
}

function NodeCard({ node, active, dimmed, pinned, onHover, onLeave, onSelect, provider, onOpen }) {
  const isGhost = node.ghost;
  // 2026-09-17 redesign: left accent stripe in the node's layer color
  // -- ghosts stay neutral (grey), since "unresolved edge endpoint" is
  // its own category, not a real layer membership.
  const accent = isGhost ? "var(--text-muted)" : ACCENT[LANES[laneOf(node.resource_type)].key];
  return (
    <div
      className={`topo-node topo-node-selectable ${active ? "topo-node-hovered" : ""} ${dimmed ? "topo-node-dimmed" : ""} ${isGhost ? "topo-node-ghost" : ""} ${pinned ? "topo-node-pinned" : ""}`}
      style={{ ...(node.x === undefined ? { position: "relative" } : { left: node.x, top: node.y }), width: NODE_W, height: NODE_H, "--node-accent": accent }}
      onMouseEnter={onHover}
      onMouseLeave={onLeave}
      onClick={onSelect}
      // Was a plain <div onClick> -- not reachable by Tab, not
      // activatable via Enter/Space, and with no role a screen reader
      // announced nothing to indicate it was interactive at all. This
      // is the ONLY way to pin/trace a resource's connections (see the
      // file header) -- a keyboard-only or screen-reader user could not
      // do it at all before this fix.
      role="button"
      tabIndex={0}
      onKeyDown={(e) => {
        if (e.key === "Enter" || e.key === " ") { e.preventDefault(); onSelect(); }
      }}
      title={`${node.name || node.resource_id}\n${pinned ? "Click to clear selection" : "Click to trace its full path"}`}
    >
      <span className="topo-node-icon">
        {isGhost
          ? <InfoIcon size={16} />
          : <CloudServiceIcon provider={provider} service={node.resource_type} size={20} />}
      </span>
      <div className="topo-node-body">
        <div className="topo-node-type">
          {isGhost ? "Not discovered" : node.resource_type}
          <StateDot state={node.instance_state} />
        </div>
        <div className="topo-node-name">{node.name || String(node.resource_id).split("/").pop()}</div>
      </div>
      {onOpen && (
        <button
          className="topo-node-open"
          onClick={(e) => { e.stopPropagation(); onOpen(); }}
          title="View metrics"
        >
          <ExternalLinkIcon size={12} />
        </button>
      )}
    </div>
  );
}

export default function Topology() {
  const { id } = useParams();
  const navigate = useNavigate();
  const { hasPermission } = useAuth();
  const canManage = hasPermission("topology.manage");
  const [data, setData] = useState(null);
  const [account, setAccount] = useState(null);
  const [error, setError] = useState(null);
  const [hoveredId, setHoveredId] = useState(null);
  // Persists a highlight regardless of where the mouse moves afterward
  // -- see file header. Takes precedence over hoveredId wherever both
  // could apply.
  const [pinnedId, setPinnedId] = useState(null);
  // (The "N other resources" disclosure's showOthers state was removed
  // 2026-09-17, third pass -- everything is in the main graph now, see
  // the layout useMemo's own note on that change.)
  const [addingEdge, setAddingEdge] = useState(false);
  const [form, setForm] = useState({ source: "", target: "" });
  const [saving, setSaving] = useState(false);
  // Separate from `error` above (page-load failure) -- that state's
  // presence does an early-return that replaces the ENTIRE graph with
  // a bare error banner (see the `if (error) return ...` below). Before
  // this fix, handleAddEdge's catch wrote into that same `error` state,
  // so a failed manual-edge save (a validation error, a duplicate edge,
  // a permission race) blew away the whole topology view instead of
  // showing an inline error next to the add-edge form -- the one place
  // it's actually relevant.
  const [formError, setFormError] = useState(null);
  // Same reasoning: a failed delete must surface near the manual-edges
  // list, not replace the whole page.
  const [deleteError, setDeleteError] = useState(null);
  // Matches the free describe-poll loop's own 30s cadence (see
  // app/main.py's _run_describe_poll_loop) -- a shorter interval here
  // would never see fresher data anyway, since that's how often
  // AWS-side auto-sync edges can actually change. Azure/GCP edges only
  // change at discovery time (onboarding / manual re-trigger), much
  // less often than 30s, but re-fetching this page's own data on the
  // same short interval is still correct for them -- it just usually
  // finds nothing new, which costs one cheap GET, not a real problem.
  const [autoRefresh, setAutoRefresh] = useState(true);

  const load = useCallback(() => {
    getTopology(id).then(setData).catch(e => setError(e.message));
  }, [id]);

  useEffect(() => { load(); }, [load]);
  useEffect(() => {
    if (!autoRefresh) return;
    const t = setInterval(load, 30000);
    return () => clearInterval(t);
  }, [autoRefresh, load]);
  useEffect(() => {
    // Was a raw fetch() -- unlike every other network call in this app,
    // it never went through apiFetch(), so a mid-session expiry here
    // silently left `account` as null forever instead of bouncing to
    // /login like the rest of the app does on a 401 (see api.js's
    // apiFetch docstring). getAccount() is the same shared helper
    // AccountDetail.jsx/ServiceList.jsx/GenericServiceDetail.jsx use.
    getAccount(id).then(d => d && setAccount(d)).catch(() => {});
  }, [id]);

  const [expanded, setExpanded] = useState({});
  const [view, setView] = useState("path");           // path | network

  const layout = useMemo(() => {
    if (!data) return null;
    const l = buildLayout(data.nodes, data.edges);
    const positioned = {};
    let y = PAD;
    for (const g of l.groups) {
      for (const n of g.members) {
        positioned[n.resource_id] = { ...n, x: PAD + n.col * (NODE_W + COL_GAP), y: y + n.row * (NODE_H + ROW_GAP) };
      }
      y += g.rows * (NODE_H + ROW_GAP) - ROW_GAP + GROUP_GAP;
    }
    const width = Math.max(0, l.columns.length * (NODE_W + COL_GAP) - COL_GAP) + PAD * 2;
    return { ...l, positioned, width, height: y - GROUP_GAP + PAD };
  }, [data]);

  if (error) return <div className="topo-page"><div className="topo-error"><AlertTriangleIcon size={14} /> Failed to load topology: {error}</div></div>;
  if (!data || !layout) return <div className="topo-page"><div className="topo-loading">Loading topology…</div></div>;

  const gaps = layout.edges.filter(e => e.source_missing || e.target_missing);
  const manualEdges = layout.edges.filter(e => e.source === "manual");
  const provider = account?.provider || "aws";

  const activeId = pinnedId ?? hoveredId;
  const types = new Map(layout.nodes.map(n => [n.resource_id, n.resource_type]));
  const tree = activeId ? traceTree(layout.edges, rid => types.get(rid) || "unknown", activeId) : null;
  const isEdgeActive = (e) => !!tree && tree.edges.has(e);
  const isNodeActive = (rid) => !!tree && tree.nodes.has(rid);

  const handleAddEdge = async (e) => {
    e.preventDefault();
    if (!form.source || !form.target || form.source === form.target) return;
    setSaving(true);
    setFormError(null);
    try {
      await addManualEdge(id, form.source, form.target);
      setForm({ source: "", target: "" });
      setAddingEdge(false);
      load();
    } catch (err) {
      setFormError(err.message);
    } finally {
      setSaving(false);
    }
  };

  const handleDeleteEdge = async (edgeId) => {
    setDeleteError(null);
    try {
      await deleteManualEdge(id, edgeId);
      load();
    } catch (err) {
      // Was a bare `async () => { await deleteManualEdge(...); load(); }`
      // with no try/catch at all -- a failed delete (permission race,
      // already-deleted edge, network error) threw an unhandled promise
      // rejection that only ever showed up in the browser console.
      // load() was never reached, so the UI didn't refresh either --
      // the edge stayed listed with zero visible indication anything
      // had gone wrong.
      setDeleteError(err.message);
    }
  };

  const nodeLabel = (n) => `${n.ghost ? "Not discovered" : n.resource_type} — ${n.name || n.resource_id}`;

  const card = (n) => {
    const route = detailRoute(n, id);
    return (
      <NodeCard
        key={n.resource_id}
        node={n}
        provider={provider}
        active={activeId === n.resource_id}
        pinned={pinnedId === n.resource_id}
        dimmed={activeId && !isNodeActive(n.resource_id)}
        onHover={() => !pinnedId && setHoveredId(n.resource_id)}
        onLeave={() => setHoveredId(null)}
        onSelect={() => setPinnedId(p => p === n.resource_id ? null : n.resource_id)}
        onOpen={route ? () => navigate(route) : null}
      />
    );
  };

  // Lists for resources that are not drawn in the linked map.
  const laneLists = (groups) => (
    <div className="topo-lists">
      {groups.map(({ lane, items }) => {
        const open = expanded[lane.key];
        return (
          <div key={lane.key} className="topo-list" style={{ width: NODE_W }}>
            <div className="topo-tier-label topo-list-label" style={{ "--layer-accent": ACCENT[lane.key] }}>
              {lane.label} <span className="topo-tier-count">{items.length}</span>
            </div>
            {(open ? items : items.slice(0, PREVIEW)).map(card)}
            {items.length > PREVIEW && (
              <button className="topo-more" onClick={() => setExpanded(x => ({ ...x, [lane.key]: !open }))}>
                {open ? "Show less" : `Show ${items.length - PREVIEW} more`}
              </button>
            )}
          </div>
        );
      })}
    </div>
  );

  return (
    <div className="topo-page">
      <div className="c-header">
        <div>
          <h1>Resource <span className="hl">Topology</span></h1>
          <p className="sub">{account?.account_name ? `${account.account_name} — ` : ""}{layout.edges.length} tracked relationship{layout.edges.length === 1 ? "" : "s"} across {layout.nodes.length} resources</p>
        </div>
        <div className="c-header-actions">
          <label className="topo-refresh-toggle" title="Auto-refresh every 30s">
            <input type="checkbox" checked={autoRefresh} onChange={e => setAutoRefresh(e.target.checked)} />
            <span className="topo-refresh-track"><span className="topo-refresh-thumb" /></span>
            <span className="topo-refresh-label">Auto-refresh</span>
          </label>
          <button className="topo-btn-back" onClick={() => navigate(`/accounts/${id}/services`)}>← Back to Services</button>
          {canManage && view === "path" && (
            <button className="c-btn-primary" onClick={() => setAddingEdge(v => !v)}>
              <PlusIcon size={13} /> {addingEdge ? "Cancel" : "Add dependency"}
            </button>
          )}
        </div>
      </div>

      <div className="topo-tabs" role="tablist">
        {[["path", "Application flow"], ["network", "Network map"]]
          .map(([key, label]) => (
          <button key={key} type="button" role="tab" aria-selected={view === key} className={view === key ? "is-active" : ""}
                  onClick={() => setView(key)}>{label}</button>
        ))}
      </div>

      {view === "network" && provider === "onprem" && <OnPremNetworkMap key={id} accountId={id} />}

      {view === "network" && provider !== "onprem" && (
        <NetworkMap key={id} accountId={id} provider={provider}
                    onOpen={r => navigate(`/accounts/${id}/${r.type}?resource=${encodeURIComponent(r.id)}`)} />
      )}

      {view === "path" && <>
      {addingEdge && canManage && (
        <form className="topo-add-form" onSubmit={handleAddEdge}>
          <div className="topo-field">
            <label>Source resource</label>
            <select value={form.source} onChange={e => setForm(f => ({ ...f, source: e.target.value }))} required>
              <option value="" disabled>Select a resource…</option>
              {layout.nodes.map(n => <option key={n.resource_id} value={n.resource_id}>{nodeLabel(n)}</option>)}
            </select>
          </div>
          <span className="topo-add-arrow">depends on / routes to →</span>
          <div className="topo-field">
            <label>Target resource</label>
            <select value={form.target} onChange={e => setForm(f => ({ ...f, target: e.target.value }))} required>
              <option value="" disabled>Select a resource…</option>
              {layout.nodes.map(n => <option key={n.resource_id} value={n.resource_id}>{nodeLabel(n)}</option>)}
            </select>
          </div>
          <button type="submit" className="topo-btn-add" disabled={saving || !form.source || !form.target}>
            {saving ? "Saving…" : "Save"}
          </button>
          {formError && (
            <div className="topo-form-error" role="alert">
              <AlertTriangleIcon size={13} /> {formError}
            </div>
          )}
        </form>
      )}

      {gaps.length > 0 && (
        <div className="topo-gap-banner">
          <div className="topo-gap-title"><AlertTriangleIcon size={14} /> {gaps.length} edge{gaps.length > 1 ? "s" : ""} link to a resource that discovery has not listed</div>
          <p>Shown as a dashed card. Run discovery again, or check the discovery logs for it.</p>
        </div>
      )}

      {layout.nodes.length === 0 && (
        <div className="topo-empty">No resources discovered for this account yet.</div>
      )}

      {layout.groups.length > 0 && (
        <div className="topo-graph-wrap">
          <div className="topo-section-title">Linked resources</div>
          <div className="topo-tier-labels" style={{ width: layout.width }}>
            {layout.columns.map((c, i) => (
              <span key={c.rank} className="topo-tier-label" style={{ left: PAD + i * (NODE_W + COL_GAP), "--layer-accent": ACCENT[c.lane.key] }}>
                {c.rank % 10 === 0 ? c.lane.label : "Downstream"}
              </span>
            ))}
          </div>
          <div className="topo-graph" style={{ width: layout.width, height: layout.height }}>
            <svg width={layout.width} height={layout.height} className="topo-svg">
              <defs>
                <marker id="arrow-auto" markerWidth="8" markerHeight="8" refX="6" refY="3" orient="auto">
                  <path d="M0,0 L6,3 L0,6 Z" fill="var(--accent)" />
                </marker>
                <marker id="arrow-manual" markerWidth="8" markerHeight="8" refX="6" refY="3" orient="auto">
                  <path d="M0,0 L6,3 L0,6 Z" fill="var(--accent-purple)" />
                </marker>
              </defs>
              {layout.edges.map(e => {
                const s = layout.positioned[e.source_resource_id];
                const t = layout.positioned[e.target_resource_id];
                if (!s || !t) return null;
                const forward = s.x <= t.x;
                const sx = forward ? s.x + NODE_W : s.x, sy = s.y + NODE_H / 2;
                const tx = forward ? t.x : t.x + NODE_W, ty = t.y + NODE_H / 2;
                const midx = (sx + tx) / 2;
                const active = isEdgeActive(e);
                const isManual = e.source === "manual";
                const pathId = `edge-path-${e.id}`;
                const d = `M${sx},${sy} C${midx},${sy} ${midx},${ty} ${tx},${ty}`;
                return (
                  <g key={e.id}>
                    <path
                      id={pathId}
                      d={d}
                      fill="none"
                      stroke={isManual ? "var(--accent-purple)" : "var(--accent)"}
                      strokeWidth={active ? 2.5 : 1.5}
                      strokeDasharray={isManual ? "5 4" : undefined}
                      opacity={activeId ? (active ? 1 : 0.15) : 0.75}
                      markerEnd={`url(#${isManual ? "arrow-manual" : "arrow-auto"})`}
                      style={{ transition: "opacity .15s, stroke-width .15s" }}
                    />
                    {!isManual && (!activeId || active) && (
                      <circle r={2.6} fill="var(--accent)" opacity={activeId ? 1 : 0.85}>
                        <animateMotion dur="1.6s" repeatCount="indefinite" path={d} />
                      </circle>
                    )}
                  </g>
                );
              })}
            </svg>
            {Object.values(layout.positioned).map(card)}
          </div>
          <div className="topo-legend">
            <span><i className="topo-legend-line topo-legend-auto" /> Auto-detected</span>
            <span><i className="topo-legend-line topo-legend-manual" /> Manually declared</span>
            <span className="topo-legend-hint">Click a resource to trace its full path, start to end</span>
            {pinnedId && (
              <button className="topo-legend-clear" onClick={() => setPinnedId(null)}>
                <XIcon size={11} /> Clear selection
              </button>
            )}
          </div>
        </div>
      )}

      {layout.unlinked.length > 0 && (
        <div className="topo-graph-wrap">
          <div className="topo-section-title">No links found yet</div>
          <p className="topo-section-note">Listed from the edge of the application to its data. Use “Add dependency” to connect what you know belongs together.</p>
          {laneLists(layout.unlinked)}
        </div>
      )}

      {layout.shelf.length > 0 && (
        <div className="topo-graph-wrap">
          <div className="topo-section-title">Shared services</div>
          <p className="topo-section-note">Used across the account and not a step in the application flow.</p>
          {laneLists(layout.shelf)}
        </div>
      )}

      {manualEdges.length > 0 && (
        <div className="topo-manual-list">
          <div className="topo-manual-title">Manual dependencies</div>
          {deleteError && (
            <div className="topo-form-error" role="alert">
              <AlertTriangleIcon size={13} /> Failed to delete: {deleteError}
            </div>
          )}
          {manualEdges.map(e => (
            <div key={e.id} className="topo-manual-row">
              <span className="mono">{e.source_resource_id} → {e.target_resource_id}</span>
              {canManage && (
                <button className="topo-btn-delete" onClick={() => handleDeleteEdge(e.id)} title="Delete this manual edge">
                  <TrashIcon size={13} />
                </button>
              )}
            </div>
          ))}
        </div>
      )}
      </>}
    </div>
  );
}
