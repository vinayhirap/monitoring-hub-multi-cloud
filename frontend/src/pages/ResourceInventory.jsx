// Cloud resources across accounts, with PDF / CSV download of what is filtered. Cloud facts only.
import { useState, useEffect, useMemo } from "react";
import { getInventory, getInventoryAccounts, inventoryReportUrl } from "../api/api";
import DownloadButton from "../components/DownloadButton";
import ResourceId from "../components/ResourceId";
import { AlertOctagonIcon } from "../components/icons";
import { paginate } from "../utils/findingsView";
import "./SecurityFindings.css";

const CLOUDS = [["aws", "AWS"], ["azure", "Azure"], ["gcp", "GCP"], ["", "All clouds"]];

export default function ResourceInventory() {
  const [rows, setRows] = useState([]);
  const [accounts, setAccounts] = useState([]);
  const [cloud, setCloud] = useState("aws");
  const [accountId, setAccountId] = useState("");
  const [type, setType] = useState("");
  const [q, setQ] = useState("");
  const [page, setPage] = useState(1);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState(null);

  useEffect(() => { getInventoryAccounts().then(setAccounts).catch(() => {}); }, []);
  useEffect(() => {
    let current = true;
    getInventory({ account_id: accountId, provider: cloud }).then(d => { if (current) { setRows(d); setError(null); } })
      .catch(e => current && setError(e.message)).finally(() => current && setLoading(false));
    return () => { current = false; };
  }, [accountId, cloud]);

  const types = useMemo(() => [...new Map(rows.map(r => [r.resource_type, `${r.service} · ${r.kind}`])).entries()]
    .sort((a, b) => a[1].localeCompare(b[1])), [rows]);
  const needle = q.trim().toLowerCase();
  const filtered = rows.filter(r => (!type || r.resource_type === type)
    && (!needle || `${r.name} ${r.resource_id} ${r.tags}`.toLowerCase().includes(needle)));
  const view = paginate(filtered, page);
  const restart = () => { setLoading(true); setType(""); setPage(1); };

  return (
    <div className="sec-page">
      <div className="c-header">
        <div>
          <h1>Cloud <span className="hl">Resources</span></h1>
          <p className="sub">Every resource in your cloud accounts, with its status, configuration and tags. Download the list as a PDF, Excel or CSV file.</p>
        </div>
        <div className="sec-summary-chip">
          {rows.length} resources · {new Set(rows.map(r => r.service)).size} services · {new Set(rows.map(r => r.region)).size} regions
        </div>
      </div>

      {error && <div className="sec-error"><AlertOctagonIcon size={13} /> {error}</div>}

      <div className="sec-filters">
        <div className="sec-field">
          <label>Cloud</label>
          <select aria-label="Filter by cloud" value={cloud} onChange={e => { setCloud(e.target.value); setAccountId(""); restart(); }}>
            {CLOUDS.map(([v, label]) => <option key={v} value={v}>{label}</option>)}
          </select>
        </div>
        <div className="sec-field">
          <label>Account</label>
          <select aria-label="Filter by account" value={accountId} onChange={e => { setAccountId(e.target.value); restart(); }}>
            <option value="">All accounts</option>
            {accounts.filter(a => !cloud || a.provider === cloud).map(a => <option key={a.id} value={a.id}>{a.account_name}</option>)}
          </select>
        </div>
        <div className="sec-field">
          <label>Service</label>
          <select aria-label="Filter by service" value={type} onChange={e => { setType(e.target.value); setPage(1); }}>
            <option value="">All services</option>
            {types.map(([value, label]) => <option key={value} value={value}>{label}</option>)}
          </select>
        </div>
        <div className="sec-field">
          <label>Search</label>
          <input type="search" aria-label="Search resources" placeholder="Name, resource id or tag…" value={q}
                 onChange={e => { setQ(e.target.value); setPage(1); }} />
        </div>
      </div>

      <div className="sec-card">
        <div className="sec-bar">
          <span className="bar-icon">▐</span>
          <span className="bar-title">RESOURCES</span>
          <span className="bar-count">{filtered.length === rows.length ? rows.length : `${filtered.length} of ${rows.length}`}</span>
          <span className="sec-downloads">
            {["pdf", "xlsx", "csv"].map(format => (
              <DownloadButton key={format} className="btn-console-sec" fallbackName={`CloudOps-Cloud-Resource-Report.${format}`}
                path={inventoryReportUrl({ format, provider: cloud, account_id: accountId, resource_type: type, q: q.trim() })}>
                Download {format === "xlsx" ? "Excel" : format.toUpperCase()}
              </DownloadButton>
            ))}
          </span>
        </div>
        {loading ? <div className="sec-empty">Loading…</div>
          : filtered.length === 0 ? <div className="sec-empty">No resources match.</div>
          : (
            <div className="tbl-scroll"><table className="sec-table tbl-cards">
              <thead><tr><th>Resource</th><th>Service</th><th>Account</th><th>Region</th><th>Status</th><th>Configuration</th><th>Created</th><th>Tags</th></tr></thead>
              <tbody>
                {view.rows.map(r => (
                  <tr key={`${r.account_id}:${r.resource_type}:${r.resource_id}`}>
                    <td data-label="Resource" className="sec-resource"><ResourceId id={r.resource_id} name={r.name} /></td>
                    <td data-label="Service"><div className="sec-title">{r.service}</div><div className="sec-desc">{r.kind}</div></td>
                    <td data-label="Account"><div>{r.account_name}</div><div className="sec-desc">{r.account_ref}</div></td>
                    <td data-label="Region"><div>{r.region_name}</div>{r.region_name !== r.region && r.region !== "global" && <div className="sec-desc">{r.region}</div>}</td>
                    <td data-label="Status">{r.status}</td>
                    <td data-label="Configuration"><div className="sec-desc">{r.config || "–"}</div></td>
                    <td data-label="Created" style={{ whiteSpace: "nowrap" }}>{r.created || "–"}</td>
                    <td data-label="Tags"><div className="sec-desc">{r.tags ? r.tags.split("; ").map(t => <div key={t}>{t}</div>) : "–"}</div></td>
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
