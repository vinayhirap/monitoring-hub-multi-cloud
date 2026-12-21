import { useEffect, useState } from "react";
import { apiFetch } from "../api/api";
import { Panel, SegmentedControl, Skeleton } from "../components/ui";

const money = (v, c) => `${c} ${v.toLocaleString("en-IN", { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;

function totals(rows, field) {
  const m = new Map();
  rows.forEach(r => m.set(r[field], (m.get(r[field]) || 0) + r.amount));
  return [...m].sort((a, b) => b[1] - a[1]);
}

export default function AzureSpend() {
  const [days, setDays] = useState(30);
  const [by, setBy] = useState("service");
  const [d, setD] = useState(null);
  const [failed, setFailed] = useState(false);

  useEffect(() => {
    let live = true;
    setD(null); setFailed(false);
    apiFetch(`/api/usage/azure-spend?days=${days}`).then(r => live && setD(r)).catch(() => live && setFailed(true));
    return () => { live = false; };
  }, [days]);

  if (d && !d.accounts.length) return null;   // no Azure account onboarded
  return (
    <Panel title="Azure spend" subtitle="Whole subscription bill before tax, in the billing currency">
      <div style={{ display: "flex", gap: 12, flexWrap: "wrap", marginBottom: 10 }}>
        <SegmentedControl label="Range" options={[7, 30, 90].map(n => ({ key: n, label: `${n}D` }))} value={days} onChange={setDays} />
        <SegmentedControl label="Group by" options={[{ key: "service", label: "Service" }, { key: "resource_group", label: "Resource group" }]} value={by} onChange={setBy} />
      </div>
      {failed && <p className="ac-dim">Could not be loaded.</p>}
      {!d && !failed && <Skeleton h={120} />}
      {d && d.accounts.map(a => {
        const cur = a.rows[0]?.currency || "";
        return (
          <div key={a.account}>
            <p className="ac-p"><strong>{a.account}</strong>{a.rows.length ? `: ${money(a.rows.reduce((s, r) => s + r.amount, 0), cur)}` : ""}</p>
            {a.error && <p className="ac-dim">{a.error}</p>}
            {!a.error && !a.rows.length && <p className="ac-dim">Azure reported no charges for this range.</p>}
            {a.rows.length > 0 && (
              <div className="ac-tablewrap"><table className="ac-table">
                <thead><tr><th>{by === "service" ? "Service" : "Resource group"}</th><th>Cost</th></tr></thead>
                <tbody>{totals(a.rows, by).map(([name, v]) => <tr key={name}><td>{name}</td><td>{money(v, cur)}</td></tr>)}</tbody>
              </table></div>
            )}
          </div>
        );
      })}
    </Panel>
  );
}
