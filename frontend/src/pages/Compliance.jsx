import { useState, useEffect, useCallback, useRef } from "react";
import { getAuditLogs, getLiveAccounts } from "../api/api";
import { humanizePayload } from "../utils/auditText";
import { useAuth } from "../auth/AuthContext";
import "./Compliance.css";
import { useTimezone } from "../contexts/TimezoneContext";
import {
  SearchIcon, BarChartIcon, BuildingIcon, LockIcon, CheckCircleIcon,
  CheckIcon, AlertOctagonIcon, PlusIcon, MinusIcon, UserIcon, TrashIcon,
  SettingsIcon, RefreshCwIcon, SaveIcon, ClipboardIcon, RotateCcwIcon,
  DownloadIcon, AlertTriangleIcon,
} from "../components/icons";
import { formatStamp } from "../utils/timeFormat";

const ACTION_ICONS = {
  "Viewed resource detail":  SearchIcon,
  "Viewed service metrics":  BarChartIcon,
  "Viewed account detail":   BuildingIcon,
  "Login successful":        LockIcon,
  "Login failed":            AlertOctagonIcon,
  "Logout":                  LockIcon,
  "Alert acknowledged":      CheckCircleIcon,
  "Alert resolved":          CheckIcon,
  "Alert triggered":         AlertOctagonIcon,
  "Account onboarded":       PlusIcon,
  "Account removed":         MinusIcon,
  "User created":            UserIcon,
  "User deleted":            TrashIcon,
  "Threshold updated":       SettingsIcon,
  "Role changed":            RefreshCwIcon,
  "Settings saved":          SaveIcon,
};

// Single place that decides how to display an audit row's role, used by
// both the live table and the CSV export so they can never disagree
// about the same entry (previously the live badge defaulted a missing
// role to "ADMIN" while the CSV export defaulted it to "SYSTEM" --
// same row, two different answers depending on where you looked, and
// "ADMIN" was actively misleading since a missing role has never meant
// "this was definitely an admin"). Returns "" when the backend simply
// never recorded a role for this entry (some console-open/system
// events still don't -- see app/aws/federation.py) rather than
// guessing one.
function displayRole(payload) {
  return payload?.actor_role ?? payload?.role ?? "";
}

function getIcon(action) {
  if (!action) return ClipboardIcon;
  for (const [key, icon] of Object.entries(ACTION_ICONS)) {
    if (action.toLowerCase().includes(key.toLowerCase())) return icon;
  }
  return ClipboardIcon;
}

// Renders in whatever timezone the header's IST/UTC toggle is set to
// (previously hardcoded to UTC regardless of that toggle -- the only
// clock in the app that didn't follow it). tzLabel is the toggle's own
// "IST"/"UTC" label, so the suffix always matches what's actually
// selected instead of a string literal that would go stale the moment
// someone picked IST.
function AuditRow({ log, ianaName, tzLabel }) {
  const [expanded, setExpanded] = useState(false);
  const action = log.action ?? "System action";
  const actor  = log.actor  ?? "System";
  const role   = displayRole(log.payload);
  const detail = log.payload?.detail ?? "";

  return (
    <div
      className={`audit-row ${expanded ? "expanded" : ""}`}
      onClick={() => setExpanded(x => !x)}
    >
      <div className="ar-time">
        <div className="ar-ts">{formatStamp(log.created_at, ianaName, tzLabel)}</div>
      </div>
      <div className="ar-icon-wrap">{(() => { const Icon = getIcon(action); return <Icon size={15} />; })()}</div>
      <div className="audit-body">
        <div className="ar-action">{action}</div>
        <div className="ar-detail">
          <span className="ar-actor">{actor}</span>
          {detail && <span className="ar-extra">{detail}</span>}
          {role && <span className={`ar-role ${role.toLowerCase()}`}>{role}</span>}
        </div>
        {expanded && log.payload && Object.keys(log.payload).length > 0 && (
          <pre className="ar-payload">{JSON.stringify(log.payload, null, 2)}</pre>
        )}
      </div>
      <span className="ar-expand">{expanded ? "▲" : "▼"}</span>
    </div>
  );
}

export default function Compliance() {
  const { user } = useAuth();
  const isAdmin = (user?.role || "viewer").toLowerCase() === "admin";
  const { ianaName, timezone } = useTimezone();
  const [logs,        setLogs]        = useState([]);
  const [loading,     setLoading]     = useState(true);
  const [error,       setError]       = useState(null);
  const [search,      setSearch]      = useState("");
  const [autoRefresh, setAutoRefresh] = useState(true);
  const [lastFetch,   setLastFetch]   = useState(null);
  const [refreshing,  setRefreshing]  = useState(false);
  const hasLoaded = useRef(false);
  const inFlight  = useRef(false);

  // Only the very first load (nothing on screen yet) gets the full "Loading..."
  // state. Every later refresh -- the 30s timer or the Refresh button -- keeps
  // the current feed mounted and swaps the data in place, so the page never
  // blanks, the scroll position stays where it is, and expanded rows stay open.
  // background=true (the timer) is fully silent, including on a failed fetch:
  // the last good data stays up and the "synced HH:MM:SS" stamp shows its age.
  const loadLogs = useCallback(async ({ background = false } = {}) => {
    if (inFlight.current) return;            // a slow fetch must not stack with the next tick
    inFlight.current = true;
    const firstLoad = !hasLoaded.current;
    if (firstLoad) setLoading(true);
    else if (!background) setRefreshing(true);
    try {
      // Account names, so rows that say "account 10" read as the account (older rows store the id as text).
      const [data, accounts] = await Promise.all([getAuditLogs(200), getLiveAccounts().catch(() => [])]);
      const nameById = {};
      (Array.isArray(accounts) ? accounts : []).forEach(a => { if (a && a.id != null && a.account_name) nameById[a.id] = a.account_name; });
      if (Array.isArray(data)) {
        setLogs(data.map(l => {
          const payload = typeof l.payload === "string"
            ? (() => { try { return JSON.parse(l.payload); } catch { return {}; } })()
            : (l.payload ?? {});
          // ip_address is its own DB column (added alongside the audit
          // consolidation fix), not part of the payload JSON -- folded
          // in here so it shows up in the expanded raw-JSON view and is
          // searchable/exportable the same way every other field is,
          // without every backend caller needing to remember to add it.
          return {
            ...l,
            action:  l.action  ?? payload?.action ?? "System action",
            actor:   l.actor   ?? payload?.actor  ?? "System",
            payload: humanizePayload((l.ip_address || l.user_agent || l.request_id)
              ? { ...payload,
                  ...(l.ip_address ? { ip_address: l.ip_address } : {}),
                  ...(l.user_agent ? { user_agent: l.user_agent } : {}),
                  ...(l.request_id ? { request_id: l.request_id } : {}) }
              : payload, nameById),
          };
        }));
        hasLoaded.current = true;
        setLastFetch(new Date());
        setError(null);
      }
    } catch (e) {
      if (!background) setError("Could not load audit logs. Check backend connection.");
      console.error("Audit log error:", e);
    } finally {
      inFlight.current = false;
      setLoading(false);
      setRefreshing(false);
    }
  }, []);

  useEffect(() => {
    loadLogs();
  }, [loadLogs]);

  useEffect(() => {
    if (!autoRefresh) return;
    const t = setInterval(() => loadLogs({ background: true }), 30000);
    return () => clearInterval(t);
  }, [autoRefresh, loadLogs]);

  function exportCSV() {
    const rows = [
      ["Timestamp", "Action", "Actor", "Detail", "Role", "Source IP", "User agent", "Request ID"],
      ...logs.map(l => [
        l.created_at ? formatStamp(l.created_at, ianaName, timezone, "") : "",
        l.action ?? "",
        l.actor  ?? "",
        l.payload?.detail ?? "",
        displayRole(l.payload),
        l.ip_address ?? "",
        l.user_agent ?? "",
        l.request_id ?? "",
      ])
    ];
    // SECURITY (CSV/formula injection, CWE-1236): actor/detail can
    // ultimately contain account-controlled text (a resource name, a
    // custom detail string) -- if a cell's content starts with =, +,
    // -, or @, Excel/Sheets treats it as a formula when this file is
    // opened, not as literal text. Prefixing such cells with a single
    // quote forces spreadsheet apps to treat them as plain text
    // without changing what's shown in this app itself (only the
    // exported file).
    const escapeFormula = (v) => /^[=+\-@]/.test(v) ? `'${v}` : v;
    const csv = rows
      .map(r => r.map(v => `"${escapeFormula(String(v)).replace(/"/g, '""')}"`).join(","))
      .join("\n");
    const a = document.createElement("a");
    a.href = URL.createObjectURL(new Blob([csv], { type: "text/csv" }));
    a.download = `audit-log-${Date.now()}.csv`;
    a.click();
  }

  const visible = logs.filter(l => {
    if (!search) return true;
    const q = search.toLowerCase();
    return (
      (l.action  ?? "").toLowerCase().includes(q) ||
      (l.actor   ?? "").toLowerCase().includes(q) ||
      (l.payload?.detail ?? "").toLowerCase().includes(q) ||
      displayRole(l.payload).toLowerCase().includes(q)
    );
  });

  return (
    <div className="compliance-page">
      <div className="c-header">
        <div>
          <h1>Compliance <span className="hl">Audit Log</span></h1>
          <p className="sub">Full activity history for all admin and viewer actions</p>
        </div>
        <div className="c-header-actions">
          <label className="ar-toggle" title="Auto-refresh every 30s">
            <input
              type="checkbox"
              checked={autoRefresh}
              onChange={e => setAutoRefresh(e.target.checked)}
            />
            <span className="ar-track">
              <span className="ar-thumb" />
            </span>
            <span className="ar-label">Auto-refresh</span>
          </label>
          <button className="c-btn" onClick={() => loadLogs()} disabled={refreshing}>
            <span className={refreshing ? "c-btn-spin" : "c-btn-ico"}><RotateCcwIcon size={13} /></span> Refresh
          </button>
          {isAdmin && (
          <button className="c-btn-primary" onClick={exportCSV} disabled={logs.length === 0}>
            <DownloadIcon size={13} /> Export CSV
          </button>
          )}
        </div>
      </div>

      <div className="audit-card">
        <div className="audit-bar">
          <div className="audit-bar-left">
            <span className="bar-icon">▐</span>
            <span className="bar-title">ACTIVITY FEED</span>
            <span className="bar-count">{visible.length} entries</span>
            {lastFetch && (
              <span className="bar-sync">· synced {lastFetch.toLocaleTimeString("en-US", { hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false, timeZone: ianaName })}</span>
            )}
          </div>
          <input
            className="c-search"
            placeholder="Search action, actor, detail…"
            value={search}
            onChange={e => setSearch(e.target.value)}
          />
        </div>

        {loading && (
          <div className="c-loading">
            <span className="c-spin">◌</span> Loading audit logs from database…
          </div>
        )}

        {!loading && error && (
          <div className="c-error">
            <AlertTriangleIcon size={14} /> {error}
            <button onClick={() => loadLogs()} className="c-retry">Retry</button>
          </div>
        )}

        {!loading && (!error || logs.length > 0) && (
          <div className="audit-feed">
            {visible.length === 0 ? (
              <div className="c-empty">
                {search
                  ? `No entries match "${search}"`
                  : "No audit log entries yet. Actions performed in the system will appear here automatically."}
              </div>
            ) : (
              visible.map(log => (
                <AuditRow key={log.id} log={log} ianaName={ianaName} tzLabel={timezone} />
              ))
            )}
          </div>
        )}
      </div>
    </div>
  );
}
