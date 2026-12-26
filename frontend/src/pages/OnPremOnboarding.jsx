// On-Prem onboarding: a project/site needs only a name and a location. No credentials: each server is
// added afterwards with the host agent's one-time enrollment key (the same dialog as the Host agents page).
import { useEffect, useState } from "react";
import { Link } from "react-router-dom";
import { apiFetch } from "../api/api";
import { listEnrollmentKeys } from "../api/hostAgents";
import { useAuth } from "../auth/AuthContext";
import { AddHostDialog } from "./HostAgents";

const EMPTY = { account_name: "", site: "", environment: "PROD", owner_team: "", description: "" };

export default function OnPremOnboarding({ tabs }) {
  const { hasPermission } = useAuth();
  const canAddHost = hasPermission("hostagents.manage");
  const [form, setForm] = useState(EMPTY);
  const [errors, setErrors] = useState({});
  const [saving, setSaving] = useState(false);
  const [apiErr, setApiErr] = useState(null);
  const [created, setCreated] = useState(null);   // { id, name }
  const [addHost, setAddHost] = useState(false);
  const [agentsOff, setAgentsOff] = useState(false);

  // Every host agent route answers 404 while HOST_AGENT_ENABLED is false. Say so before someone fills the form.
  useEffect(() => {
    if (!canAddHost) return;
    listEnrollmentKeys().catch(e => { if (e?.status === 404) setAgentsOff(true); });
  }, [canAddHost]);

  const set = key => e => { setForm(f => ({ ...f, [key]: e.target.value })); setErrors(x => ({ ...x, [key]: undefined })); };

  async function submit(e) {
    e.preventDefault();
    const errs = {};
    if (!form.account_name.trim()) errs.account_name = "Required";
    else if (!/[a-z0-9]/i.test(form.account_name)) errs.account_name = "Use at least one letter or digit";
    if (!form.site.trim()) errs.site = "Required";
    if (!form.owner_team.trim()) errs.owner_team = "Required";
    if (Object.keys(errs).length) { setErrors(errs); return; }
    setSaving(true); setApiErr(null); setCreated(null);
    try {
      const r = await apiFetch("/api/admin/accounts", {
        method: "POST",
        body: JSON.stringify({
          provider: "onprem",
          account_name: form.account_name.trim(),
          default_region: form.site.trim(),
          environment: form.environment,
          owner_team: form.owner_team.trim(),
          description: form.description.trim(),
        }),
      });
      setCreated({ id: r.id, name: r.account_name });
      setForm(EMPTY);
      window.dispatchEvent(new Event("mh:accounts-changed"));
    } catch (err) {
      setApiErr(err.detail || err.message);
    } finally {
      setSaving(false);
    }
  }

  const field = (key, label, { required, placeholder, maxLength } = {}) => (
    <div className={`ob-field ${errors[key] ? "ob-field-err" : ""}`}>
      <label htmlFor={`op-${key}`}>{label}{required && <span className="ob-req"> *</span>}</label>
      <input id={`op-${key}`} value={form[key]} onChange={set(key)} placeholder={placeholder} maxLength={maxLength} autoComplete="off" />
      {errors[key] && <span className="ob-err-msg">{errors[key]}</span>}
    </div>
  );

  return (
    <div className="onboard-page">
      <div className="onboard-main">
        {tabs}
        <div className="onboard-hero">
          <h1>Onboard <span className="hl">On-Prem Project</span></h1>
          <p>Register a project or site, then connect its servers and network. <Link to="/onprem" className="ob-success-link">See the setup guide</Link></p>
        </div>

        {agentsOff && (
          <div className="ob-api-err" role="alert">
            Host agents are turned off on this server, so no server can report yet. Set HOST_AGENT_ENABLED=true
            in the hub&apos;s .env and restart it. You can still create the project now.
          </div>
        )}

        <form className="onboard-form" onSubmit={submit} noValidate>
          <div className="ob-section ob-section-stack">
            <div className="ob-section-title">PROJECT</div>
            <div className="ob-grid-2">
              {field("account_name", "Project name", { required: true, placeholder: "e.g. HCS Data Centre", maxLength: 100 })}
              {field("site", "Site or location", { required: true, placeholder: "e.g. Mumbai DC1", maxLength: 50 })}
            </div>
            <div className="ob-grid-2">
              <div className="ob-field">
                <label htmlFor="op-environment">Environment<span className="ob-req"> *</span></label>
                <select id="op-environment" value={form.environment} onChange={set("environment")}>
                  <option>PROD</option>
                  <option>NON-PROD</option>
                </select>
              </div>
              {field("owner_team", "Owner team", { required: true, placeholder: "e.g. HCS, CloudOps" })}
            </div>
            <div className="ob-field">
              <label htmlFor="op-description">Description</label>
              <textarea id="op-description" rows={3} value={form.description} onChange={set("description")} />
            </div>
            <p className="ob-metrics-hint">
              CPU, memory, disk, swap and inode alerts are on by default, and a server that stops reporting raises
              its own alert. Change thresholds later in Settings.
            </p>
          </div>

          <div className="ob-actions">
            <button type="button" className="ob-btn-ghost" onClick={() => { setForm(EMPTY); setErrors({}); setApiErr(null); }}>Clear Form</button>
            <button type="submit" className="ob-btn-primary" disabled={saving}>{saving ? "Onboarding…" : "Onboard project"}</button>
          </div>
        </form>

        {(created || apiErr) && (
          <div className="ob-result">
            {created && (
              <div className="ob-success" role="status">
                <strong>{created.name}</strong> onboarded.{" "}
                {canAddHost && !agentsOff
                  ? <button type="button" className="ob-btn-primary" onClick={() => setAddHost(true)}>Add a server</button>
                  : <span>An administrator can add servers from <Link to="/host-agents" className="ob-success-link">Host agents</Link>.</span>}
              </div>
            )}
            {apiErr && <div className="ob-api-err" role="alert">{apiErr}</div>}
          </div>
        )}

        {addHost && created && <AddHostDialog defaultAccountId={created.id} defaultAccountName={created.name} onClose={() => setAddHost(false)} />}
      </div>
    </div>
  );
}
