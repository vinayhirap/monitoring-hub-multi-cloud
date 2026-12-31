// Every resource CloudOps knows about, across accounts, with PDF / CSV download of what is filtered.
import { useState, useEffect, useMemo } from "react";
import { getInventory, getInventoryAccounts, inventoryReportUrl } from "../api/api";
import DownloadButton from "../components/DownloadButton";
import ResourceId from "../components/ResourceId";
import { AlertOctagonIcon } from "../components/icons";
import { paginate } from "../utils/findingsView";
import "./SecurityFindings.css";

export default function ResourceInventory() {
  const [rows, setRows] = useState([]);
  const [accounts, setAccounts] = useState([]);
  const [accountId, setAccountId] = useState("");
  const [type, setType] = useState("");
  const [q, setQ] = useState("");
  const [page, setPage] = useState(1);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState(null);

  useEffect(() => { getInventoryAccounts().then(setAccounts).catch(() => {}); }, []);
  useEffect(() => {
    let current = true;
    getInventory({ account_id: accountId }).then(d => { if (current) { setRows(d); setError(null); } }).catch(e => current && setError(e.message))
      .finally(() => current && setLoading(false));
    return () => { current = false; };
  }, [accountId]);

  const types = useMemo(() => [...new Set(rows.map(r => r.resource_type))].sort(), [rows]);
  const needle = q.trim().toLowerCase();
  const filtered = rows.filter(r => (!type || r.resource_type === type)
    && (!needle || `${r.name || ""} ${r.resource_id}`.toLowerCase().includes(needle)));
  const view = paginate(filtered, page);

  return (
    <div className="sec-page">
      <div className="c-header">
        <div>
          <h1>Resource <span className="hl">Inventory</span></h1>
          <p className="sub">All discovered resources across your accounts. Download the list as a PDF or CSV to share it.</p>
        </div>
        <div className="sec-summary-chip">{rows.length} resources</div>
      </div>

      {error && <div className="sec-error"><AlertOctagonIcon size={13} /> {error}</div>}

      <div className="sec-filters">
        <div className="sec-field">
          <label>Account</label>
          <select aria-label="Filter by account" value={accountId} onChange={e => { setAccountId(e.target.value); setLoading(true); setType(""); setPage(1); }}>
            <option value="">All accounts</option>
            {accounts.map(a => <option key={a.id} value={a.id}>{a.account_name}</option>)}
          </select>
        </div>
        <div className="sec-field">
          <label>Type</label>
          <select aria-label="Filter by resource type" value={type} onChange={e => { setType(e.target.value); setPage(1); }}>
            <option value="">All types</option>
            {types.map(t => <option key={t} value={t}>{t}</option>)}
          </select>
        </div>
        <div className="sec-field">
          <label>Search</label>
          <input type="search" aria-label="Search resources" placeholder="Name or resource id…" value={q}
                 onChange={e => { setQ(e.target.value); setPage(1); }} />
        </div>
      </div>

      <div className="sec-card">
        <div className="sec-bar">
          <span className="bar-icon">▐</span>
          <span className="bar-title">RESOURCES</span>
          <span className="bar-count">{filtered.length === rows.length ? rows.length : `${filtered.length} of ${rows.length}`}</span>
          <span className="sec-downloads">
            {["pdf", "csv"].map(format => (
              <DownloadButton key={format} className="btn-console-sec" fallbackName={`CloudOps-Resource-Inventory.${format}`}
                path={inventoryReportUrl({ format, account_id: accountId, resource_type: type, q: q.trim() })}>
                Download {format.toUpperCase()}
              </DownloadButton>
            ))}
          </span>
        </div>
        {loading ? <div className="sec-empty">Loading…</div>
          : filtered.length === 0 ? <div className="sec-empty">No resources match.</div>
          : (
            <div className="tbl-scroll"><table className="sec-table tbl-cards">
              <thead><tr><th>Type</th><th>Resource</th><th>Account</th><th>Region</th><th>State</th><th>Env</th><th>Alerts</th><th>Findings</th></tr></thead>
              <tbody>
                {view.rows.map(r => (
                  <tr key={`${r.account_id}:${r.resource_type}:${r.resource_id}`}>
                    <td data-label="Type">{r.resource_type}</td>
                    <td data-label="Resource"><ResourceId id={r.resource_id} name={r.name} /></td>
                    <td data-label="Account">{r.account_name}</td>
                    <td data-label="Region">{r.region}</td>
                    <td data-label="State">{r.instance_state || "–"}</td>
                    <td data-label="Env">{r.environment || "–"}</td>
                    <td data-label="Alerts">{r.open_alerts}</td>
                    <td data-label="Findings">{r.open_findings}</td>
                  </tr>
                ))}
              </tbody>
            </table></div>
          )}
        {!loading && view.pages > 1 && (
          <div style={{ display: "flex", gap: 10, alignItems: "center", justifyContent: "flex-end", padding: "10px 14px" }}>
            <span className="ui-sub">Showing {view.from}–{view.to} of {view.total}</span>
            <button type="button" className="btn-console-sec" disabled={view.page <= 1} onClick={() => setPage(view.page - 1)}>Previous</button>
            <button type="button" className="btn-console-sec" disabled={view.page >= view.pages} onClick={() => setPage(view.page + 1)}>Next</button>
          </div>
        )}
      </div>
    </div>
  );
}
