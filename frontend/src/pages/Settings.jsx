// monitoring-hub/frontend/src/pages/Settings.jsx
import { useState, useEffect, useCallback, useRef } from "react";
import MetricSelector from "../components/MetricSelector";
import NotificationChannels from "../components/NotificationChannels";
import ThresholdCoverage from "../components/ThresholdCoverage";
import AccountsRegions from "../components/AccountsRegions";
import {
  getAccountMetrics, saveAccountMetrics,
  applyDefaultTemplate, discoverNamespaceMetrics, downloadYaceConfig,
} from "../api/api";
import { useAuth } from "../auth/AuthContext";
import { clearAllCached } from "../utils/dataCache";
import "./Settings.css";
import {
  ServerIcon, SaveIcon, ScaleIcon, DatabaseIcon, BucketIcon, SettingsIcon,
  MailIcon, InfoIcon, ArrowRightIcon, BarChartIcon, TrashIcon, AlertTriangleIcon,
  RedDotIcon, CheckIcon, CompassIcon, RotateCcwIcon, DownloadIcon, LockIcon,
  XIcon, ZapIcon,
} from "../components/icons";
import { redirectToSignIn } from "../utils/loginFlow";
import { plural } from "../utils/plural";
import { getEffectiveThresholds } from "../api/api";
import { visibleInterval } from "../utils/poll";
import { describeLimits, fixedValuesCaption, mergeLiveThresholds, markSaved, holdAfterSave, ageText } from "../utils/thresholdLive";

const BASE = "";

const IDEAL = {
  CPUUtilization:           { warn:70,  crit:85,  unit:"%",   desc:"Sustained >85% = under-provisioned" },
  StatusCheckFailed:        { warn:0,   crit:1,   unit:"cnt", desc:">0 = instance health failure" },
  VolumeQueueLength:        { warn:1,   crit:5,   unit:"ops", desc:">1 sustained = I/O bottleneck" },
  BurstBalance:             { warn:30,  crit:10,  unit:"%",   desc:"<10% = EBS throughput degraded" },
  HTTPCode_Target_5XX_Count:{ warn:5,   crit:20,  unit:"cnt", desc:"Server errors hitting users" },
  "5XXError":               { warn:5,   crit:20,  unit:"cnt", desc:"API Gateway 5XX errors" },
  HealthyHostCount:         { warn:0,   crit:0,   unit:"cnt", desc:"<1 = no healthy targets" },
  FreeStorageSpace:         { warn:10,  crit:5,   unit:"GB",  desc:"<5GB = DB writes will halt" },
  DatabaseConnections:      { warn:80,  crit:95,  unit:"%",   desc:"% of max_connections limit" },
  Errors:                   { warn:1,   crit:5,   unit:"%",   desc:"Lambda invocation error rate" },
  Duration:                 { warn:3000,crit:8000,unit:"ms",  desc:"Approaching function timeout" },
  NetworkIn:                { warn:80,  crit:100, unit:"MB/s",desc:"Bandwidth saturation" },
  NetworkOut:               { warn:80,  crit:100, unit:"MB/s",desc:"Outbound saturation" },
};

const INVERTED_WARN = new Set(["HealthyHostCount", "BurstBalance", "FreeStorageSpace"]);
const ONE_BOUNDARY  = new Set(["HealthyHostCount", "StatusCheckFailed"]);

const SVC_ICON  = { ec2:ServerIcon, ebs:SaveIcon, alb:ScaleIcon, rds:DatabaseIcon, lambda:"λ", s3:BucketIcon };
const SVC_COLOR = { ec2:"#2bb3ac", ebs:"#38bdf8", alb:"#f472b6", rds:"#7c6ee0", lambda:"#22c55e", s3:"#fbbf24" };

// This file talks to the backend with plain fetch() (not the shared
// apiFetch in src/api/api.js) at ~9 call sites, so none of them got
// api.js's 401 handling -- a session expiring mid-page silently fell
// through to `.then(r => r.json())` parsing a 401 JSON error body as
// if it were real data (e.g. thresholds silently became [], rendering
// "No thresholds found" instead of bouncing to /login). This wraps
// fetch() the same way api.js's apiFetch does, so callers below can
// swap `fetch(...)` for `guardedFetch(...)` with no other changes to
// their existing .then()/res.ok handling.
async function guardedFetch(path, options = {}) {
  const res = await fetch(`${BASE}${path}`, options);
  if (res.status === 401) {
    clearAllCached();
    redirectToSignIn();
  }
  return res;
}

export default function Settings() {
  const { hasPermission } = useAuth();
  useEffect(() => {          // /settings#accounts (link from the Overview)
    if (window.location.hash === "#accounts") setTimeout(() => document.getElementById("accounts")?.scrollIntoView({ behavior: "smooth", block: "start" }), 400);
  }, []);
  const [accounts,    setAccounts]    = useState([]);
  const [accountId,   setAccountId]   = useState(null);
  const [thresholds,  setThresholds]  = useState([]);
  const [loading,     setLoading]     = useState(true);
  const [saving,      setSaving]      = useState(null);
  const [saveMsg,     setSaveMsg]     = useState({});
  // Limits actually in force, kept in step while the page is open (see utils/thresholdLive.js).
  const [effective,   setEffective]   = useState(null);
  const thresholdsRef = useRef([]);
  const lastServerRef = useRef({});
  const holdsRef      = useRef({});
  const [checkResult, setCheckResult] = useState(null);
  const [checking,    setChecking]    = useState(false);
  const [showNoData,  setShowNoData]  = useState(false);
  const [hiddenNoDataCount, setHiddenNoDataCount] = useState(0);

  const [metricCatalog,   setMetricCatalog]   = useState([]);
  const [metricSelected,  setMetricSelected]  = useState(new Set());
  const [metricsLoading,  setMetricsLoading]  = useState(true);
  const [metricsDirty,    setMetricsDirty]    = useState(false);
  const [metricsSaving,   setMetricsSaving]   = useState(false);
  const [metricsSaveMsg,  setMetricsSaveMsg]  = useState(null);

  const loadAccountMetrics = useCallback(async () => {
    if (!accountId) return;
    setMetricsLoading(true);
    try {
      const data = await getAccountMetrics(accountId);
      const groups = Array.isArray(data) ? data : [];
      setMetricCatalog(groups);
      const enabled = new Set();
      groups.forEach(g => g.metrics.forEach(m => { if (m.enabled) enabled.add(m.id); }));
      setMetricSelected(enabled);
      setMetricsDirty(false);
    } catch (e) {
      console.error("Load account metrics:", e);
    } finally {
      setMetricsLoading(false);
    }
  }, [accountId]);

  useEffect(() => { loadAccountMetrics(); }, [loadAccountMetrics]);

  function onMetricSelectionChange(nextSet) {
    setMetricSelected(nextSet);
    setMetricsDirty(true);
    setMetricsSaveMsg(null);
  }

  async function saveMetricSelection() {
    if (!accountId) return;
    setMetricsSaving(true);
    try {
      await saveAccountMetrics(accountId, Array.from(metricSelected));
      setMetricsDirty(false);
      setMetricsSaveMsg("Saved");
      setTimeout(() => setMetricsSaveMsg(null), 2500);
    } catch (e) {
      setMetricsSaveMsg("Save failed");
    } finally {
      setMetricsSaving(false);
    }
  }

  async function resetToDefaultMetrics() {
    if (!accountId) return;
    setMetricsSaving(true);
    try {
      await applyDefaultTemplate(accountId);
      await loadAccountMetrics();
      setMetricsSaveMsg("Reset to recommended defaults");
      setTimeout(() => setMetricsSaveMsg(null), 2500);
    } finally {
      setMetricsSaving(false);
    }
  }

  async function handleDiscoverNamespace(namespace) {
    if (!accountId) return;
    await discoverNamespaceMetrics(accountId, namespace);
    await loadAccountMetrics();
  }

  async function handleDownloadYaceConfig(tier) {
    if (!accountId) return;
    try {
      // No manual auth header needed — the global fetch patch
      // (src/api/httpDefaults.js) already attaches the session cookie.
      const res = await guardedFetch(downloadYaceConfig(accountId, tier));
      if (!res.ok) {
        const body = await res.json().catch(() => ({}));
        throw new Error(body.detail || `HTTP ${res.status}`);
      }
      const blob = await res.blob();
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      const suffix = tier ? `-${tier}` : "";
      a.download = `yace-config-${selectedAccount?.account_name || accountId}${suffix}.yml`;
      document.body.appendChild(a);
      a.click();
      a.remove();
      URL.revokeObjectURL(url);
    } catch (e) {
      setMetricsSaveMsg(`YACE config${tier ? ` (${tier})` : ""}: ${e.message}`);
      setTimeout(() => setMetricsSaveMsg(null), 4000);
    }
  }

  // Load all accounts for the selector
  useEffect(() => {
    guardedFetch(`/api/admin/accounts`)
      .then(r => r.json())
      .then(data => {
        const list = Array.isArray(data) ? data : [];
        setAccounts(list);
        if (list.length > 0) setAccountId(list[0].id);
      })
      .catch(console.error);
  }, []);

  const load = useCallback(async () => {
    if (!accountId) return;
    setLoading(true);
    try {
      const t = await guardedFetch(
        `/api/settings/thresholds?account_id=${accountId}&include_no_data=${showNoData}`
      ).then(r => r.json());
      const list = Array.isArray(t?.thresholds) ? t.thresholds : [];
      lastServerRef.current = Object.fromEntries(list.map(x => [x.id, { warning_value: x.warning_value, critical_value: x.critical_value }]));
      holdsRef.current = {};
      setThresholds(list);
      setHiddenNoDataCount(t?.hidden_no_data_count || 0);
    } catch (e) {
      console.error("Settings load:", e);
    } finally {
      setLoading(false);
    }
  }, [accountId, showNoData]);

  useEffect(() => { load(); }, [load]);
  useEffect(() => { thresholdsRef.current = thresholds; }, [thresholds]);

  // Limits in force + any change made elsewhere (the auto-tuner switching a row to dynamic, another admin editing):
  // fetched on load and every 60 s while the tab is visible. Read-only, and it never overwrites a value being typed.
  const refreshEffective = useCallback(async () => {
    if (!accountId) return;
    try {
      const data = await getEffectiveThresholds(accountId);
      setEffective(data);
      const merged = mergeLiveThresholds(thresholdsRef.current, data?.limits, lastServerRef.current, holdsRef.current);
      lastServerRef.current = merged.lastServer;
      setThresholds(merged.rows);
    } catch { /* keep what is on screen; the next tick retries */ }
  }, [accountId]);

  useEffect(() => {
    if (!accountId) return undefined;
    refreshEffective();
    return visibleInterval(refreshEffective, 60000);
  }, [accountId, refreshEffective]);

  useEffect(() => {
    if (!loading && thresholds.length === 0 && accountId) {
      guardedFetch(`/api/settings/thresholds/seed?account_id=${accountId}`, { method: "POST" })
        .then(() => load())
        .catch(console.error);
    }
  }, [loading, thresholds.length, load, accountId]);

  async function saveThreshold(t) {
    setSaving(t.id);
    setSaveMsg(prev => ({ ...prev, [t.id]: null }));
    try {
      const res = await guardedFetch(`/api/settings/thresholds`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          account_id:        accountId,
          metric_id:         t.metric_id,
          resource_type:     t.resource_type || t.service,
          warning_value:     parseFloat(t.warning_value),
          critical_value:    parseFloat(t.critical_value),
          comparison:        t.comparison || ">",
          evaluation_period: t.evaluation_period || 5,
          enabled:           t.enabled ? 1 : 0,
        }),
      });
      if (!res.ok) throw new Error(await res.text());
      setSaveMsg(prev => ({ ...prev, [t.id]: "ok" }));
      setTimeout(() => setSaveMsg(prev => ({ ...prev, [t.id]: null })), 3000);
      lastServerRef.current = markSaved(lastServerRef.current, t);
      holdsRef.current = holdAfterSave(holdsRef.current, t);
      refreshEffective();
    } catch (e) {
      setSaveMsg(prev => ({ ...prev, [t.id]: "err" }));
      console.error("Save failed:", e);
    } finally {
      setSaving(null);
    }
  }

  async function toggleThreshold(t) {
    const newEnabled = t.enabled ? 0 : 1;
    setThresholds(prev => prev.map(x => x.id === t.id ? { ...x, enabled: newEnabled } : x));
    try {
      const res = await guardedFetch(`/api/settings/thresholds/${t.id}/toggle`, {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ enabled: newEnabled }),
      });
      if (!res.ok) throw new Error();
      refreshEffective();
    } catch {
      setThresholds(prev => prev.map(x => x.id === t.id ? { ...x, enabled: t.enabled } : x));
    }
  }

  function updateLocal(id, field, value) {
    setThresholds(prev => prev.map(t => t.id === id ? { ...t, [field]: value } : t));
  }

  async function runCheck() {
    if (!accountId) return;
    setChecking(true);
    try {
      const r = await guardedFetch(`/api/settings/check?account_id=${accountId}`).then(r => r.json());
      setCheckResult(r);
    } catch (e) {
      setCheckResult({ breaches: [], error: e.message });
    } finally {
      setChecking(false);
    }
  }

  async function clearAlerts() {
    if (!accountId) return;
    // The resolve/count/error-handling here matches app/api/alerts.py's
    // clear_alerts() (audit b06): it deletes nothing (resolves with
    // resolution_reason='bulk_clear') and now accepts ?account_id= to
    // scope the clear instead of hitting every account the caller can
    // see. That backend fix landed without this page being updated to
    // actually pass account_id -- so this button was still clearing
    // every accessible account's alerts regardless of which account is
    // selected above. Scoped it to the selected account, which also
    // lets the confirm text finally say something true about what the
    // click is about to do.
    if (!window.confirm(
      `Close all open, un-acknowledged alerts for ${selectedAccount?.account_name || "the selected account"}?\n\n` +
      "They are resolved (recorded as a bulk clear, with your name) rather than deleted. " +
      "Anything still breaching will raise a new alert on the next evaluation cycle."
    )) return;
    try {
      const res = await guardedFetch(`/api/alerts/clear?account_id=${accountId}`, { method: "DELETE" });
      if (!res.ok) throw new Error(`${res.status}`);
      const d = await res.json().catch(() => ({}));
      setCheckResult(null);
      alert(`${plural(d.count ?? 0, "alert")} closed.`);
    } catch (e) {
      alert("Clear failed: " + e.message);
    }
  }

  const grouped = thresholds.reduce((acc, t) => {
    const svc = t.service || t.resource_type || "other";
    if (!acc[svc]) acc[svc] = [];
    acc[svc].push(t);
    return acc;
  }, {});

  const selectedAccount = accounts.find(a => a.id === accountId);

  return (
    <div className="settings-page">
      <div className="page-header">
        <h1 style={{display:"flex",alignItems:"center",gap:8}}>
          <SettingsIcon size={22}/> Settings &amp; Thresholds
        </h1>
        <p className="subtitle">Configure alert thresholds, notifications, and security for your NOC dashboard</p>
      </div>

      {/* Notification channels (audit C9). Replaces the old "Email notifications" card, which was wired to
          nothing: its toggle/recipient/webhook state was never saved or sent anywhere (/notify/email does not exist). */}
      {hasPermission("notifications.manage") && <NotificationChannels />}

      {/* Metric Thresholds */}
      <div className="settings-card">
        <div className="card-header">
          <div className="card-title-row">
            <span className="card-icon"><BarChartIcon size={16}/></span>
            <span className="card-title">METRIC THRESHOLDS</span>
            {/* Account selector — dynamic, no hardcoded ID shown */}
            {accounts.length > 0 && (
              <select
                value={accountId || ""}
                onChange={e => setAccountId(Number(e.target.value))}
                style={{
                  marginLeft: 10,
                  fontSize: 12,
                  fontFamily: "var(--font-mono)",
                  background: "var(--bg-card)",
                  border: "1px solid var(--border)",
                  color: "var(--text-primary)",
                  borderRadius: 6,
                  padding: "3px 8px",
                  cursor: "pointer",
                }}
              >
                {accounts.map(a => (
                  <option key={a.id} value={a.id}>
                    {a.account_name} — {a.default_region}
                  </option>
                ))}
              </select>
            )}
          </div>
          <div style={{ display: "flex", gap: 8 }}>
            <button className="btn-check" onClick={runCheck} disabled={checking || !accountId}>
              {checking ? "Checking…" : "Check Now"}
            </button>
            {/* Backend requires alerts.clear, granted to admin only
                (db/migrations/049_close_require_role_bypass.sql) -- this
                page previously showed this destructive, all-accounts
                button to every role with no gate at all, relying purely
                on the backend 403 (which clearAlerts() used to silently
                swallow and report as a success anyway). */}
            {hasPermission("alerts.clear") && (
              <button className="btn-clear" onClick={clearAlerts} disabled={!accountId}><TrashIcon size={13}/> Clear Alerts</button>
            )}
          </div>
        </div>

        <ThresholdCoverage accountId={accountId} canConfigure={hasPermission("alerts.configure")} onApplied={load} />

        {hiddenNoDataCount > 0 && (
          <div style={{
            display: "flex", alignItems: "center", gap: 8,
            padding: "6px 12px", fontSize: 12, color: "var(--text-muted)",
          }}>
            <label style={{ display: "flex", alignItems: "center", gap: 6, cursor: "pointer" }}>
              <input
                type="checkbox"
                checked={showNoData}
                onChange={e => setShowNoData(e.target.checked)}
              />
              {showNoData
                ? `Showing ${hiddenNoDataCount} metric(s) with no data`
                : `${hiddenNoDataCount} metric(s) hidden — never produced any data for this account`}
            </label>
          </div>
        )}

        {/* Check result output */}
        {checkResult && (
          <div style={{
            margin: "12px 20px",
            padding: "12px 16px",
            background: (checkResult.breaches?.length > 0) ? "rgba(239,68,68,0.06)" : "rgba(34,197,94,0.06)",
            border: `1px solid ${(checkResult.breaches?.length > 0) ? "rgba(239,68,68,0.2)" : "rgba(34,197,94,0.2)"}`,
            borderRadius: 8,
            fontSize: 13,
          }}>
            {checkResult.error ? (
              <span style={{ color: "var(--red)", display:"inline-flex", alignItems:"center", gap:6 }}><AlertTriangleIcon size={13}/> Check failed: {checkResult.error}</span>
            ) : checkResult.breaches?.length > 0 ? (
              <>
                <div style={{ fontWeight: 700, color: "var(--red)", marginBottom: 8, display:"flex", alignItems:"center", gap:6 }}>
                  <RedDotIcon size={13}/> {checkResult.breaches.length} breach{checkResult.breaches.length !== 1 ? "es" : ""} detected{checkResult.preview ? " — preview only, nothing saved (the scheduled evaluator raises real alerts)" : ""}
                </div>
                {checkResult.breaches.map((b, i) => (
                  <div key={i} style={{ fontSize: 11, fontFamily: "var(--font-mono)", color: "var(--text-muted)", marginBottom: 3 }}>
                    <span style={{ color: b.severity === "CRITICAL" ? "var(--red)" : "var(--yellow)", marginRight: 6, display:"inline-flex" }}>
                      {b.severity === "CRITICAL" ? <RedDotIcon size={11}/> : <AlertTriangleIcon size={11}/>}
                    </span>
                    {b.service?.toUpperCase()} · {b.metric} · {b.resource} · value: {b.value} (threshold: {b.threshold})
                  </div>
                ))}
              </>
            ) : (
              <span style={{ color: "var(--green)", display:"inline-flex", alignItems:"center", gap:6 }}><CheckIcon size={13}/> All metrics within thresholds for {selectedAccount?.account_name}</span>
            )}
          </div>
        )}

        {loading ? (
          <div style={{ padding: 40, textAlign: "center", color: "var(--text-muted)" }}>Loading thresholds…</div>
        ) : thresholds.length === 0 ? (
          <div style={{ padding: 40, textAlign: "center", color: "var(--text-muted)" }}>
            No thresholds found.{" "}
            <button className="btn-check" onClick={() =>
              guardedFetch(`/api/settings/thresholds/seed?account_id=${accountId}`, { method: "POST" })
                .then(() => load())
            }>Seed defaults</button>
          </div>
        ) : (
          Object.entries(grouped).map(([svc, items]) => (
            <ServiceThresholdSection
              key={svc} svc={svc} items={items}
              onToggle={toggleThreshold}
              onUpdate={updateLocal}
              onSave={saveThreshold}
              saving={saving}
              saveMsg={saveMsg}
              canConfigure={hasPermission("alerts.configure")}
              effective={effective?.limits}
            />
          ))
        )}
      </div>

      {/* Metrics to Monitor */}
      <div className="settings-card">
        <div className="card-header">
          <div className="card-title-row">
            <span className="card-icon"><CompassIcon size={16}/></span>
            <span className="card-title">METRICS TO MONITOR</span>
            {selectedAccount && (
              <span style={{ marginLeft: 10, fontSize: 12, color: "var(--text-muted)", fontFamily: "var(--font-mono)" }}>
                {selectedAccount.account_name}
              </span>
            )}
          </div>
          <div style={{ display: "flex", alignItems: "center", gap: 10 }}>
            {metricsSaveMsg && (
              <span style={{ fontSize: 12, color: metricsSaveMsg === "Save failed" ? "var(--red)" : "var(--green)" }}>
                {metricsSaveMsg}
              </span>
            )}
            <button
              className="btn-clear" onClick={resetToDefaultMetrics}
              disabled={metricsSaving || !accountId || !hasPermission("metric_catalog.manage")}
              title={hasPermission("metric_catalog.manage") ? undefined : "You don't have permission to manage the metric catalog"}
            >
              <RotateCcwIcon size={13}/> Reset to Recommended
            </button>
            {/* Legacy YACE config.yml download buttons REMOVED entirely --
                explicit user request, not just relabeled. This app's own
                AWS collection has used scheduler.py's built-in tiers since
                Phase 1 (apply_direct_gmd_metrics_revival.py); nothing syncs
                data back from an external YACE + VictoriaMetrics stack into
                this app anymore, so offering the download here was
                confusing regardless of how it was labeled. See
                apply_metrics_to_monitor_cleanup.py. The backend endpoint
                (GET /api/account-metrics/{id}/yace-config) is left in place
                in case it's used directly by anyone with a genuine external
                need -- only the UI entry point is removed. */}
            <button
              className="btn-check" onClick={saveMetricSelection}
              disabled={metricsSaving || !metricsDirty || !hasPermission("metric_catalog.manage")}
              title={hasPermission("metric_catalog.manage") ? undefined : "You don't have permission to manage the metric catalog"}
            >
              {metricsSaving ? "Saving…" : <span style={{display:"inline-flex",alignItems:"center",gap:6}}><SaveIcon size={13}/> Save Selection</span>}
            </button>
          </div>
        </div>

        {metricsLoading ? (
          <div style={{ padding: 40, textAlign: "center", color: "var(--text-muted)" }}>Loading metric catalog…</div>
        ) : !accountId ? (
          <div style={{ padding: 40, textAlign: "center", color: "var(--text-muted)" }}>Select an account above.</div>
        ) : (
          <div style={{ padding: "12px 20px 20px" }}>
            {(!selectedAccount || selectedAccount.provider === "aws") ? (
              <p style={{ fontSize: 11, color: "var(--text-muted)", margin: "0 0 10px 0" }}>
                AWS metrics for this account are collected automatically by the built-in
                collector in three tiers (critical every 2 minutes, standard every 5, low every
                15), with no separate infrastructure to deploy. The tiers control CloudWatch
                request cost and polling frequency.
              </p>
            ) : selectedAccount.provider === "onprem" ? (
              <p style={{ fontSize: 11, color: "var(--text-muted)", margin: "0 0 10px 0" }}>
                These servers push their own readings through the CloudOps host agent, every 60 seconds by
                default. Nothing is polled and no cloud API is called.
              </p>
            ) : (
              <p style={{ fontSize: 11, color: "var(--text-muted)", margin: "0 0 10px 0" }}>
                {selectedAccount.provider === "azure" ? "Azure" : "GCP"} metrics for this account are collected
                automatically every 5 minutes by this app's built-in collector — there's no separate config
                to download or deploy, and no per-call cost to tier around (platform metric reads are free
                on this provider).
              </p>
            )}
            <MetricSelector
              catalog={metricCatalog}
              selectedIds={metricSelected}
              onChange={onMetricSelectionChange}
              onDiscover={handleDiscoverNamespace}
              provider={accounts.find(a => a.id === accountId)?.provider || "aws"}
            />
          </div>
        )}
      </div>

      {/* Accounts & regions (removal lives here, behind accounts.delete) */}
      <AccountsRegions />
    </div>
  );
}

function ServiceThresholdSection({ svc, items, onToggle, onUpdate, onSave, saving, saveMsg, canConfigure, effective }) {
  const Icon  = SVC_ICON[svc]  || BarChartIcon;
  const color = SVC_COLOR[svc] || "#2bb3ac";
  return (
    <div style={{ borderTop: "1px solid var(--border)" }}>
      <div style={{ padding: "10px 22px", background: "var(--bg-base)", display: "flex", alignItems: "center", gap: 8, borderBottom: "1px solid var(--border)" }}>
        <span style={{ fontSize: 16, display: "inline-flex" }}>{typeof Icon === "string" ? Icon : <Icon size={16} />}</span>
        <span style={{ fontSize: 12, fontWeight: 700, color, fontFamily: "var(--font-mono)", letterSpacing: "0.08em" }}>
          {svc.toUpperCase()}
        </span>
        <span style={{ fontSize: 11, color: "var(--text-muted)", marginLeft: 4 }}>
          {items.length} metric{items.length !== 1 ? "s" : ""}
        </span>
      </div>
      <div className="thresholds-grid">
        {items.map(t => (
          <ThresholdItem
            key={t.id} t={t}
            onToggle={() => onToggle(t)}
            onUpdate={(field, val) => onUpdate(t.id, field, val)}
            onSave={() => onSave(t)}
            saving={saving === t.id}
            savedState={saveMsg[t.id]}
            canConfigure={canConfigure}
            eff={effective ? effective[t.id] : null}
          />
        ))}
      </div>
    </div>
  );
}

function ThresholdItem({ t, onToggle, onUpdate, onSave, saving, savedState, canConfigure, eff }) {
  // What is really in force for this row (the server decides, with the evaluator's own rules): a row can carry
  // use_dynamic=1 yet still be evaluated against fixed values (capacity / availability metrics), or be a placeholder
  // that is not enforced at all (anomaly-only). The badge and the captions follow the server, not the raw flag.
  const mode = eff?.mode ?? (t.use_dynamic ? "dynamic" : "static");
  const live = describeLimits(eff, (t.metric_name || "").toLowerCase());
  const caption = fixedValuesCaption(mode);
  // Auto-tune history (2026-09-14) -- lazy-fetched only when the badge
  // is clicked, so a page with many thresholds doesn't fire N extra
  // requests on load for something most rows won't have anyway.
  const [autoTuneHistory, setAutoTuneHistory] = useState(null);
  const [autoTuneExpanded, setAutoTuneExpanded] = useState(false);
  const [autoTuneLoading, setAutoTuneLoading] = useState(false);

  function toggleAutoTuneHistory() {
    if (autoTuneExpanded) {
      setAutoTuneExpanded(false);
      return;
    }
    setAutoTuneExpanded(true);
    if (autoTuneHistory !== null) return;
    setAutoTuneLoading(true);
    guardedFetch(`/api/settings/thresholds/${t.id}/auto-tune-history`)
      .then(r => r.ok ? r.json() : [])
      .then(setAutoTuneHistory)
      .catch(() => setAutoTuneHistory([]))
      .finally(() => setAutoTuneLoading(false));
  }
  const ideal      = IDEAL[t.metric_name] || {};
  const isBinary   = ONE_BOUNDARY.has(t.metric_name);
  const isInverted = INVERTED_WARN.has(t.metric_name);
  const unit       = ideal.unit || t.unit || "";
  const isPercent  = unit === "%";
  const maxVal     = isPercent ? 100 : undefined;
  const minVal     = 0;

  function clamp(val) {
    const n = parseFloat(val);
    if (isNaN(n)) return val;
    if (isPercent) return Math.min(100, Math.max(0, n));
    return Math.max(0, n);
  }

  return (
    <div className={`threshold-item ${t.enabled ? "" : "disabled"}`}>
      <div className="thresh-header">
        <div>
          <div className="thresh-label">
            {t.metric_name}
            {/* Dynamic-threshold badge (2026-09-14) -- previously
                use_dynamic was returned by the API but never shown
                anywhere in this UI at all. Clicking it lazy-loads
                WHY, if app/collector/threshold_tuning.py auto-switched
                it (vs an admin manually enabling dynamic mode via the
                toggle below, which has no history to show). */}
            {mode === "dynamic" ? (
              <span
                className="dynamic-badge"
                onClick={toggleAutoTuneHistory}
                title="This threshold uses a per-resource dynamic band instead of one fixed number. Click for why."
              >
                <ZapIcon size={10} /> Dynamic
              </span>
            ) : mode === "anomaly" ? (
              <span className="dynamic-badge is-anomaly" title="Volume metric: no fixed limit. An alert is raised only for a sustained, unusual spike compared with this resource's own history.">
                <ZapIcon size={10} /> Learned
              </span>
            ) : null}
          </div>
          {ideal.desc && (
            <div style={{ fontSize: 10, color: "var(--text-muted)", marginTop: 2, lineHeight: 1.3 }}>
              {ideal.desc}
            </div>
          )}
          {autoTuneExpanded && (
            <div className="dynamic-history">
              {autoTuneLoading ? (
                <span className="dynamic-history-loading">Loading…</span>
              ) : autoTuneHistory && autoTuneHistory.length > 0 ? (
                <>
                  <div className="dynamic-history-label">Auto-tuned by the system:</div>
                  <p className="dynamic-history-detail">{autoTuneHistory[0].detail}</p>
                </>
              ) : (
                <span className="dynamic-history-manual">
                  Enabled manually — no automatic tuning history for this threshold.
                </span>
              )}
            </div>
          )}
        </div>
        <label
          className="toggle-sm"
          onClick={canConfigure ? onToggle : undefined}
          style={canConfigure ? undefined : { cursor: "not-allowed", opacity: 0.6 }}
          title={canConfigure ? undefined : "You don't have permission to configure alert thresholds"}
        >
          <div className={`sm-track ${t.enabled ? "on" : ""}`} />
          <span className={`sm-label ${t.enabled ? "enabled-txt" : "disabled-txt"}`}>
            {t.enabled ? "ON" : "OFF"}
          </span>
        </label>
      </div>

      {live && (
        <div className="learned-block" role="status" data-mode={live.mode}>
          <div className="learned-head"><ZapIcon size={11} /> <span>{live.headline}</span></div>
          <div className="learned-detail">
            {live.detail}{live.updated ? ` Baseline updated ${ageText(live.updated)}.` : ""}
          </div>
        </div>
      )}
      {caption && <div className="thresh-caption">{caption}</div>}

      <div style={{ display: "flex", flexDirection: "column", gap: 6 }}>
        <div className="thresh-input-row">
          <span style={{ fontSize: 10, color: "var(--green)", width: 16, display:"inline-flex" }}><CheckIcon size={12}/></span>
          <span className="thresh-hint">Healthy</span>
          <span style={{ fontFamily:"var(--font-mono)", fontSize:12, color:"var(--green)", padding:"2px 6px", background:"rgba(34,197,94,0.08)", borderRadius:4 }}>
            {isBinary ? "0" : isInverted ? `> ${ideal.warn ?? "—"}${ideal.unit ?? ""}` : `< ${ideal.warn ?? "—"}${ideal.unit ?? ""}`}
          </span>
          {ideal.warn != null && !isBinary && (
            <span style={{ fontSize:10, color:"var(--text-muted)", fontFamily:"var(--font-mono)", marginLeft:"auto" }}>
              ideal: {ideal.warn}{ideal.unit}
            </span>
          )}
        </div>

        {!isBinary && (
          <div className="thresh-input-row">
            <span style={{ fontSize: 10, color: "var(--yellow)", width: 16, display:"inline-flex" }}><AlertTriangleIcon size={12}/></span>
            <span className="thresh-hint">Warn</span>
            <input className={`thresh-input${mode !== "static" ? " is-fallback" : ""}`} type="number" disabled={!t.enabled || !canConfigure}
              value={t.warning_value} min={minVal} max={maxVal}
              onChange={e => onUpdate("warning_value", clamp(e.target.value))} />
            <span className="thresh-unit">{t.unit || ideal.unit || ""}</span>
            {ideal.warn != null && (
              <span style={{ fontSize:10, color:"var(--text-muted)", fontFamily:"var(--font-mono)" }}>
                ideal: {ideal.warn}{ideal.unit}
              </span>
            )}
          </div>
        )}

        {isBinary && (
          <div style={{ fontSize:10, color:"var(--text-muted)", background:"rgba(99,130,190,0.08)", border:"1px solid var(--border)", borderRadius:4, padding:"4px 8px", fontFamily:"var(--font-mono)" }}>
            2-STATE · NO WARNING · 0 = ok, ≥1 = critical
          </div>
        )}

        <div className="thresh-input-row">
          <span style={{ fontSize: 10, color: "var(--red)", width: 16, display:"inline-flex" }}><RedDotIcon size={12}/></span>
          <span className="thresh-hint">Crit</span>
          <input className={`thresh-input${mode !== "static" ? " is-fallback" : ""}`} type="number" disabled={!t.enabled || !canConfigure}
            value={t.critical_value} min={minVal} max={maxVal}
            onChange={e => onUpdate("critical_value", clamp(e.target.value))} />
          <span className="thresh-unit">{t.unit || ideal.unit || ""}</span>
          {ideal.crit != null && (
            <span style={{ fontSize:10, color:"var(--text-muted)", fontFamily:"var(--font-mono)" }}>
              ideal: {ideal.crit}{ideal.unit}
            </span>
          )}
        </div>
      </div>

      <button
        className="btn-save"
        style={{
          marginTop: 10, width: "100%", fontSize: 12, padding: "6px",
          background: savedState === "ok" ? "rgba(34,197,94,0.15)" : savedState === "err" ? "rgba(239,68,68,0.15)" : undefined,
          borderColor: savedState === "ok" ? "#22c55e" : savedState === "err" ? "#ef4444" : undefined,
          color: savedState === "ok" ? "#22c55e" : savedState === "err" ? "#ef4444" : undefined,
        }}
        onClick={onSave}
        disabled={saving || !t.enabled || !canConfigure}
        title={canConfigure ? undefined : "You don't have permission to configure alert thresholds"}
      >
        {saving ? "Saving…" : savedState === "ok"
          ? <span style={{display:"inline-flex",alignItems:"center",gap:5,justifyContent:"center"}}><CheckIcon size={12}/> Saved</span>
          : savedState === "err"
          ? <span style={{display:"inline-flex",alignItems:"center",gap:5,justifyContent:"center"}}><XIcon size={12}/> Failed</span>
          : <span style={{display:"inline-flex",alignItems:"center",gap:5,justifyContent:"center"}}><SaveIcon size={12}/> Save</span>}
      </button>
    </div>
  );
}
