// src/api/api.js
import { clearAllCached } from "../utils/dataCache";
import { redirectToSignIn } from "../utils/loginFlow";
import { filenameFromDisposition, safeFileName } from "../utils/download";

const BASE = "";

export async function apiFetch(path, options = {}) {
  const res = await fetch(`${BASE}${path}`, {
    ...options,
    credentials: "include",
    headers: {
      "Content-Type": "application/json",
      ...options.headers,
    },
  });
  if (res.status === 401) {
    // Session expired (or never existed) — bounce to login rather
    // than leaving the caller to interpret a raw fetch failure.
    // SECURITY: also clear the localStorage data cache here, not just
    // in AuthContext's logout() — a 401 can happen without the user
    // ever clicking "log out" (server-side session expiry, a
    // restarted backend, etc.), and without this, whatever this
    // browser cached under the just-ended session stays sitting
    // around for the next login on the same device to render before
    // its own scoped fetch resolves. See dataCache.js's
    // clearAllCached() docstring for the full shared-device scenario.
    clearAllCached();
    redirectToSignIn();                              // shared with the pages below: records why + where they were, then goes to /login
    throw new Error(`API ${path} \u2192 401 (session expired)`);
  }
  if (!res.ok) {
    // Same message as before (callers may match on it), but now also carries
    // the HTTP status and the backend's own `detail` so screens that want to
    // show "Cannot delete the last remaining admin" can, instead of a bare
    // "API /api/users/3 -> 409".
    const err = new Error(`API ${path} \u2192 ${res.status}`);
    err.status = res.status;
    err.requestId = res.headers.get("x-request-id") || undefined;       // quoted in the friendly message so support can find the log line
    try { const body = await res.json(); err.detail = typeof body?.detail === "string" ? body.detail : undefined; } catch { /* non-JSON body */ }
    throw err;
  }
  return res.json();
}

// ── Live real AWS data ──────────────────────────────────────────────────────
export const getLiveAccounts  = ()   => apiFetch("/api/live/accounts");
export const getResourceCounts = (id) => apiFetch(`/api/live/resource-counts/${id}`);
export const getResourcesList  = (id, service) => apiFetch(`/api/live/resources-list/${id}/${service}`);
export const getGenericMetrics = (id, service, resourceId, hours = 24) =>
  apiFetch(`/api/live/metrics/generic/${id}/${service}/${encodeURIComponent(resourceId)}?hours=${hours}`);
export const getWafRules = (id, resourceId, hours = 24) =>
  apiFetch(`/api/live/waf/${id}/rules/${encodeURIComponent(resourceId)}?hours=${hours}`);
export const getMetricMeta = (id, service, resourceIds = []) =>
  apiFetch(`/api/live/metric-meta/${id}/${encodeURIComponent(String(service).toLowerCase())}?resource_ids=${encodeURIComponent(resourceIds.filter(Boolean).join(","))}`);
export const getLiveEC2       = (id) => apiFetch(`/api/live/ec2/${id}`);
export const getLiveRDS       = (id) => apiFetch(`/api/live/rds/${id}`);
export const getLiveLambda    = (id) => apiFetch(`/api/live/lambda/${id}`);
export const getLiveEC2Metrics= (accountId, instanceId, region) =>
  apiFetch(`/api/live/metrics/ec2/${accountId}/${instanceId}${region ? `?region=${region}` : ""}`);

// ── Admin ──────────────────────────────────────────────────────────
export const getAccounts      = ()   => apiFetch("/api/admin/accounts");
export const getAccount       = (id) => apiFetch(`/api/admin/accounts/${id}`);
export const addAccount       = (data) => apiFetch("/api/admin/accounts", { method:"POST", body: JSON.stringify(data) });
export const discoverAccount  = (id)   => apiFetch(`/api/admin/accounts/${id}/discover`, { method:"POST" });
export const deleteAccount    = (id)   => apiFetch(`/api/admin/accounts/${id}`, { method:"DELETE" });
/**
 * Fetch a file and save it under the server's file name, WITHOUT opening a tab (see utils/download.js for why).
 * Resolves to the saved name; rejects with an Error carrying status / detail / requestId like apiFetch does.
 */
export async function downloadFile(path, fallbackName = "download") {
  const res = await fetch(`${BASE}${path}`, { credentials: "include" });
  if (res.status === 401) {
    clearAllCached();
    redirectToSignIn();
    throw new Error("Your session expired. Please sign in again.");
  }
  if (!res.ok) {
    const err = new Error(`Download failed (${res.status})`);
    err.status = res.status;
    err.requestId = res.headers.get("x-request-id") || undefined;
    try { const body = await res.json(); err.detail = typeof body?.detail === "string" ? body.detail : undefined; } catch { /* non-JSON */ }
    throw err;
  }
  const blob = await res.blob();
  const name = safeFileName(filenameFromDisposition(res.headers.get("Content-Disposition")), fallbackName);
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url; a.download = name; a.rel = "noopener"; document.body.appendChild(a); a.click(); a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 10000);
  return name;
}

// Download the account's alert/incident/resource history as a JSON file (audit C7: export before removal).
export async function downloadAccountHistory(id) {
  const res = await fetch(`${BASE}/api/admin/accounts/${id}/export`, { credentials: "include" });
  if (!res.ok) throw new Error(`Export failed (${res.status})`);
  const blob = await res.blob();
  const name = /filename="([^"]+)"/.exec(res.headers.get("Content-Disposition") || "")?.[1] || `account-${id}-history.json`;
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url; a.download = name; document.body.appendChild(a); a.click(); a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 5000);
}
export const testRole         = (data) => apiFetch("/api/admin/accounts/test-role", { method:"POST", body: JSON.stringify(data) });
export const testAzureCredentials = (data) => apiFetch("/api/admin/accounts/test-azure-credentials", { method:"POST", body: JSON.stringify(data) });
export const testGcpCredentials   = (data) => apiFetch("/api/admin/accounts/test-gcp-credentials",   { method:"POST", body: JSON.stringify(data) });

// ── Alerts ──────────────────────────────────────────────────────────
export const getAlerts = () => apiFetch("/api/alerts/open");
// Uncapped, authoritative tab-badge counts -- see app/api/alerts.py's
// /counts endpoint docstring for why this must never be derived from
// a paginated row list on the client.
export const getAlertCounts = () => apiFetch("/api/alerts/counts");
export const getAlertsVersion = () => apiFetch("/api/alerts/version");
export const acknowledgeAlert = (id) => apiFetch(`/api/alerts/${id}/ack`,     { method: "PATCH" });
export const resolveAlert     = (id) => apiFetch(`/api/alerts/${id}/resolve`,  { method: "PATCH" });
export const muteAlert        = (id) => apiFetch(`/api/alerts/${id}/mute`,     { method: "PATCH" });
// Deep RCA (2026-09-14) -- plain-English probable-root-cause
// explanation for a single alert, fetched lazily (only when the user
// expands "Why did this happen?" on that row), not preloaded for
// every alert in the list.
export const explainAlert     = (id) => apiFetch(`/api/alerts/${id}/explain`);

// ── Audit logs ────────────────────────────────────────────────────
export const getAuditLogs     = (limit=100) => apiFetch(`/api/audit-logs?limit=${limit}`);

// ── Topology / dependency graph (roadmap phase 4/7) ──────────────────────
export const getTopology      = (accountId) => apiFetch(`/api/topology/${accountId}`);
export const getNetworkMap    = (accountId, refresh = false) =>
  apiFetch(`/api/topology/${accountId}/network${refresh ? "?refresh=true" : ""}`);
const queryString = params => new URLSearchParams(Object.entries(params).filter(([, v]) => v !== "" && v != null)).toString();
export const securityReportUrl  = (params) => `/api/security-findings/report?${queryString(params)}`;
export const getInventory       = (params) => apiFetch(`/api/inventory?${queryString(params)}`);
export const getInventoryAccounts = () => apiFetch("/api/inventory/accounts");
export const inventoryReportUrl = (params) => `/api/inventory/report?${queryString(params)}`;
export const addManualEdge    = (accountId, sourceId, targetId, relationshipType="depends_on") =>
  apiFetch(`/api/topology/${accountId}/manual-edge`, {
    method: "POST",
    body: JSON.stringify({ source_resource_id: sourceId, target_resource_id: targetId, relationship_type: relationshipType }),
  });
export const deleteManualEdge = (accountId, edgeId) =>
  apiFetch(`/api/topology/${accountId}/manual-edge/${edgeId}`, { method: "DELETE" });

// ── Auth ──────────────────────────────────────────────────────────
export const login = (username, password) =>
  apiFetch("/api/auth/login", { method:"POST", body: JSON.stringify({ username, password }) });

// ── Metric catalog ────────────────────────────────────────────────────
export const getMetricCatalog        = (params = {}) => {
  const qs = new URLSearchParams(params).toString();
  return apiFetch(`/api/metric-catalog${qs ? `?${qs}` : ""}`);
};
export const getMetricCatalogServices = () => apiFetch("/api/metric-catalog/services");
export const getDefaultTemplate       = () => apiFetch("/api/metric-catalog/default-template");
export const getAccountMetrics        = (accountId) => apiFetch(`/api/account-metrics/${accountId}`);
export const saveAccountMetrics       = (accountId, enabledIds) =>
  apiFetch(`/api/account-metrics/${accountId}`, { method: "PUT", body: JSON.stringify({ enabled_metric_ids: enabledIds }) });
export const applyDefaultTemplate     = (accountId) =>
  apiFetch(`/api/account-metrics/${accountId}/apply-default`, { method: "POST" });

// ── Thresholds ─────────────────────────────────────────────────────────
export const getThresholds = (accountId, includeNoData = false) =>
  apiFetch(`/api/settings/thresholds?account_id=${accountId}&include_no_data=${includeNoData}`);

// ── Cloud console deep link (same endpoint the Alerts page uses; ──────
// works for AWS/Azure/GCP -- dispatches server-side through the
// provider registry). POST, not GET: this endpoint writes an
// audit-log entry as a side effect (see
// app/api/admin/accounts.py's docstring for the CSRF reasoning).
// NOT federated/impersonated -- this only ever returns a link that
// still requires the visiting person to sign in with their own cloud
// credentials; see app/aws/federation.py's build_federated_console_url
// docstring for AWS specifically (links straight to the resource --
// AWS has no supported way to wrap that in a forced account-specific
// sign-in without either SAML/SSO or minting real credentials, both
// out of scope here).
// `resourceId`/`region`/`resourceName`/`ecsServiceName` are all
// optional -- omit them for a service-level (not resource-specific)
// link, e.g. GenericServiceDetail's top-of-page "Open Console" button.
export const getConsoleUrl = (accountId, service, { resourceId, region, resourceName, ecsServiceName } = {}) => {
  const params = new URLSearchParams({ service });
  if (resourceId) params.set("resource_id", resourceId);
  if (region) params.set("region", region);
  if (resourceName) params.set("resource_name", resourceName);
  if (ecsServiceName) params.set("ecs_service_name", ecsServiceName);
  return apiFetch(`/api/admin/accounts/${accountId}/console-url?${params}`, { method: "POST" });
};
export const discoverNamespaceMetrics = (accountId, namespace, region) =>
  apiFetch(`/api/account-metrics/${accountId}/discover?namespace=${encodeURIComponent(namespace)}${region ? `&region=${region}` : ""}`, { method: "POST" });
export const downloadYaceConfig = (accountId, tier) =>
  `/api/account-metrics/${accountId}/yace-config${tier ? `?tier=${tier}` : ""}`;

// ── Operational events (roadmap phase 5) ─────────────────────────────────
export const getOpEvents = (params = {}) => {
  const qs = new URLSearchParams(params).toString();
  return apiFetch(`/api/op-events${qs ? `?${qs}` : ""}`);
};

// ── Incidents / health / RCA (AIOps roadmap Phase 1, 2026-09-14) ─────────
export const getFleetSummary = () => apiFetch("/api/incidents/fleet-summary");
export const getFleetDetail  = () => apiFetch("/api/incidents/fleet-detail");
export const getIncidents = (accountId, params = {}) => {
  const qs = new URLSearchParams(params).toString();
  return apiFetch(`/api/incidents/${accountId}${qs ? `?${qs}` : ""}`);
};
export const getIncidentDetail = (accountId, incidentId) =>
  apiFetch(`/api/incidents/${accountId}/${incidentId}/detail`);
export const getResourceHealth = (accountId) =>
  apiFetch(`/api/incidents/${accountId}/health`);
export const getCapacityForecast = (accountId, resourceId) =>
  apiFetch(`/api/incidents/${accountId}/forecast/${encodeURIComponent(resourceId)}`);

// ── Escalation policies (roadmap phase 9) ─────────────────────────────────
// NOTE: EscalationPolicies.jsx previously rolled its own local fetch
// wrapper instead of using apiFetch here, because these five helpers
// simply didn't exist yet. Added now so it's consistent with every
// other page's API-call pattern.
export const getEscalationPolicies = () => apiFetch("/api/escalation-policies");
export const getEscalationGroups   = () => apiFetch("/api/escalation-policies/groups");
export const createEscalationPolicy = (data) =>
  apiFetch("/api/escalation-policies", { method: "POST", body: JSON.stringify(data) });
export const updateEscalationPolicy = (id, data) =>
  apiFetch(`/api/escalation-policies/${id}`, { method: "PATCH", body: JSON.stringify(data) });
export const deleteEscalationPolicy = (id) =>
  apiFetch(`/api/escalation-policies/${id}`, { method: "DELETE" });

// ── Synthetic / uptime monitoring ────────────────────────────────────
export const getSyntheticChecks   = () => apiFetch("/api/synthetic-checks");
export const getSyntheticResults  = (id, hours = 24) => apiFetch(`/api/synthetic-checks/${id}/results?hours=${hours}`);
export const createSyntheticCheck = (data) => apiFetch("/api/synthetic-checks", { method: "POST", body: JSON.stringify(data) });
export const updateSyntheticCheck = (id, data) => apiFetch(`/api/synthetic-checks/${id}`, { method: "PATCH", body: JSON.stringify(data) });
export const deleteSyntheticCheck = (id) => apiFetch(`/api/synthetic-checks/${id}`, { method: "DELETE" });
export const getSyntheticContacts = (id) => apiFetch(`/api/synthetic-checks/${id}/contacts`);
export const setSyntheticContacts = (id, contacts) => apiFetch(`/api/synthetic-checks/${id}/contacts`, { method: "PUT", body: JSON.stringify({ contacts }) });
export const testSyntheticContacts = (id) => apiFetch(`/api/synthetic-checks/${id}/contacts/test`, { method: "POST" });

// ── SLO / error-budget tracking ──────────────────────────────────────
export const getSlos      = () => apiFetch("/api/slo");
export const createSlo    = (data) => apiFetch("/api/slo", { method: "POST", body: JSON.stringify(data) });
export const updateSlo    = (id, data) => apiFetch(`/api/slo/${id}`, { method: "PATCH", body: JSON.stringify(data) });
export const deleteSlo    = (id) => apiFetch(`/api/slo/${id}`, { method: "DELETE" });

// ── Lite CSPM security findings ──────────────────────────────────────
export const getSecurityFindings = (status = "open", severity = null, accountId = null) =>
  apiFetch(`/api/security-findings?status=${status}${severity ? `&severity=${severity}` : ""}${accountId ? `&account_id=${accountId}` : ""}`);
export const getSecurityFindingsSummary = () => apiFetch("/api/security-findings/summary");
export const getSecurityFindingsAccounts = () => apiFetch("/api/security-findings/accounts");
// POST, not GET: writes an audit-log entry as a side effect on the AWS
// leg of this call -- same reasoning as getConsoleUrl above.
export const getSecurityFindingConsoleUrl = (findingId) =>
  apiFetch(`/api/security-findings/${findingId}/console-url`, { method: "POST" });

// ── Maintenance windows ──────────────────────────────────────────────
export const getMaintenanceWindows   = () => apiFetch("/api/maintenance-windows");
export const createMaintenanceWindow = (data) => apiFetch("/api/maintenance-windows", { method: "POST", body: JSON.stringify(data) });
export const updateMaintenanceWindow = (id, data) => apiFetch(`/api/maintenance-windows/${id}`, { method: "PATCH", body: JSON.stringify(data) });
export const deleteMaintenanceWindow = (id) => apiFetch(`/api/maintenance-windows/${id}`, { method: "DELETE" });

// ── Deploy-risk correlation ───────────────────────────────────────────
export const getDeployRisk = (days = 7) => apiFetch(`/api/deploy-risk?days=${days}`);

// ── Public status page (admin curation -- authenticated) ─────────────
export const getStatusPageComponents   = () => apiFetch("/api/status-page/components");
export const createStatusPageComponent = (data) => apiFetch("/api/status-page/components", { method: "POST", body: JSON.stringify(data) });
export const updateStatusPageComponent = (id, data) => apiFetch(`/api/status-page/components/${id}`, { method: "PATCH", body: JSON.stringify(data) });
export const deleteStatusPageComponent = (id) => apiFetch(`/api/status-page/components/${id}`, { method: "DELETE" });
// The PUBLIC status page itself (no auth) is fetched directly with
// plain fetch() in pages/StatusPagePublic.jsx, not via apiFetch --
// apiFetch redirects to /login on a 401, which would be wrong for an
// endpoint that's supposed to work for a logged-out visitor.

// ── Natural-language alert search ────────────────────────────────────
export const searchAlerts = (q) => apiFetch(`/api/search?q=${encodeURIComponent(q)}`);

// ── Downloadable RCA reports (LLM-polished, alerts.js's explain) ─────
// Not fetched via apiFetch -- this triggers a file download via a
// plain <a href> in pages/Alerts.jsx, not a JSON response to parse.
// Renamed from "postmortem" 2026-09-17 for a more professional name.
export const rcaReportUrl = (alertId, format = "pdf") => `/api/alerts/${alertId}/rca-report?format=${format}`;

// ── Reports (S3-backed client/stakeholder reports) ──────────────────────────
export const generateReport = ({ reportType, scopeType, scopeId, accountId, periodStart, periodEnd }) => {
  const params = new URLSearchParams({ report_type: reportType, scope_type: scopeType, scope_id: scopeId });
  if (accountId != null) params.set("account_id", accountId);
  if (periodStart) params.set("period_start", periodStart);
  if (periodEnd) params.set("period_end", periodEnd);
  return apiFetch(`/api/reports/generate?${params}`, { method: "POST" });
};
export const getReportJobStatus = (jobId) => apiFetch(`/api/reports/jobs/${jobId}/status`);
export const listReportScopeResources = (accountId) => apiFetch(`/api/reports/resources?account_id=${accountId}`);
export const listReportScopeIncidents = (accountId) => apiFetch(`/api/reports/incidents?account_id=${accountId}`);
export const listReports = (filters = {}) => {
  const params = new URLSearchParams(filters);
  return apiFetch(`/api/reports?${params}`);
};
export const reportDownloadUrl = (reportId) => `/api/reports/${reportId}/download`;
export const emailReport = (reportId, toAddr) =>
  apiFetch(`/api/reports/${reportId}/email?to_addr=${encodeURIComponent(toAddr)}`, { method: "POST" });

// ── Canonical alert rollups (2026-09-20 alerts audit) ───────────────
// ONE source for every "N critical / N warning" and every CRITICAL/WARNING
// badge outside the Alerts list itself. Same definition as the Alerts tabs
// (app/alert_rules.py): only FIRING alerts count; stale / acknowledged /
// muted / maintenance-silenced alerts are reported separately.
export const getAlertSummary = (accountId) =>
  apiFetch(`/api/alerts/summary${accountId != null ? `?account_id=${accountId}` : ""}`);
export const getAlertsByResource = (accountId, service) =>
  apiFetch(`/api/alerts/by-resource?account_id=${accountId}${service ? `&service=${encodeURIComponent(String(service).toLowerCase())}` : ""}`);

// RBAC / users / groups API lives in ./access.js (used by pages/AccessControl).

// Shell notification bell: newest/most severe active alerts, same endpoint and
// tab rules the Alerts page uses (so the bell can never disagree with it).
export const getAlertsPreview = (limit = 8) => apiFetch(`/api/alerts?tab=active&limit=${limit}&offset=0`);

// Dashboard (Overview) read helpers: same /api/alerts contract as the Alerts page.
export const getAlertsList = (tab, limit = 500) => apiFetch(`/api/alerts?tab=${encodeURIComponent(tab)}&limit=${limit}&offset=0`);

// Resource evidence (monitoring workflow): alerts of ONE account matching a resource id.
// Same /api/alerts contract and RBAC as the Alerts page; `q` is the backend's own substring search,
// callers filter to the exact resource (utils/evidence.js alertsForResource).
export const getAlertsForResource = (accountId, q, limit = 100) =>
  apiFetch(`/api/alerts?tab=all&account_id=${encodeURIComponent(accountId)}&q=${encodeURIComponent(q)}&limit=${limit}&offset=0`);

// Alert grouping / dedup view: open alerts sharing a group_key (same metric on many resources).
export const getGroupedAlerts = () => apiFetch("/api/alerts/grouped");
export const ackAlertGroup = (groupKey) => apiFetch(`/api/alerts/grouped/${encodeURIComponent(groupKey)}/ack`, { method: "POST" });

// ── Notification channels (audit C9) ─────────────────────────────────
export const getNotificationChannels  = () => apiFetch("/api/notifications/channels");
export const createNotificationChannel = (data) =>
  apiFetch("/api/notifications/channels", { method: "POST", body: JSON.stringify(data) });
export const updateNotificationChannel = (id, data) =>
  apiFetch(`/api/notifications/channels/${id}`, { method: "PUT", body: JSON.stringify(data) });
export const deleteNotificationChannel = (id) =>
  apiFetch(`/api/notifications/channels/${id}`, { method: "DELETE" });
export const testNotificationChannel   = (id) =>
  apiFetch(`/api/notifications/channels/${id}/test`, { method: "POST" });
export const getNotificationLog        = () => apiFetch("/api/notifications/log");

// ── Threshold coverage / recommended defaults (audit F1) ─────────────
// The limits actually in force (learned per-resource limits for dynamic / anomaly rows): see utils/thresholdLive.js.
export const getEffectiveThresholds = (accountId) => apiFetch(`/api/settings/thresholds/effective?account_id=${accountId}`);
export const getThresholdCoverage = (accountId) =>
  apiFetch(`/api/settings/thresholds/coverage?account_id=${accountId}`);
export const applyRecommendedThresholds = (accountId, dryRun = true) =>
  apiFetch(`/api/settings/thresholds/apply-defaults?account_id=${accountId}&dry_run=${dryRun}`, { method: "POST" });

// ── Environment classification (phase 4a) ─────────────────────────────────
export const getEnvironmentSummary = () => apiFetch("/api/environments/summary");
export const getEnvironmentResources = (params = {}) => {
  const qs = new URLSearchParams();
  Object.entries(params).forEach(([k, v]) => { if (v !== "" && v != null) qs.set(k, v); });
  return apiFetch(`/api/environments/resources?${qs.toString()}`);
};
// via: "suggestion" when the person accepted a proposed environment (recorded in the audit entry)
export const classifyResources = (resource_ids, env, via) =>
  apiFetch("/api/environments/classify", { method: "POST", body: JSON.stringify(via ? { resource_ids, env, via } : { resource_ids, env }) });
// every resource of one type in one account that is still waiting for an environment
export const classifyGroup = (group, env) =>
  apiFetch("/api/environments/classify", { method: "POST", body: JSON.stringify({ group, env }) });
export const setAccountDefaultEnv = (accountId, env) =>
  apiFetch(`/api/environments/accounts/${accountId}/default`, { method: "PUT", body: JSON.stringify({ env }) });
export const getTagPlan = (params = {}) => {
  const qs = new URLSearchParams();
  Object.entries(params).forEach(([k, v]) => { if (v !== "" && v != null) qs.set(k, v); });
  return apiFetch(`/api/environments/tag-plan?${qs.toString()}`);
};

// Environment governance (workstream C)
export const previewAccountDefaultEnv = (accountId, env) =>
  apiFetch(`/api/environments/accounts/${accountId}/default/preview?env=${encodeURIComponent(env || "none")}`);
export const getEnvironmentHistory = (resourcePk) => apiFetch(`/api/environments/resources/${resourcePk}/history`);
export const getEnvironmentCompliance = (accountId) =>
  apiFetch(`/api/environments/compliance${accountId ? `?account_id=${accountId}` : ""}`);
export const getEnvironmentTrend = (accountId, days = 30) =>
  apiFetch(`/api/environments/compliance/trend?days=${days}${accountId ? `&account_id=${accountId}` : ""}`);
export const downloadComplianceCsv = (accountId) =>
  downloadFile(`/api/environments/compliance.csv${accountId ? `?account_id=${accountId}` : ""}`, "environment-tag-compliance.csv");
export const downloadTaggingGapsCsv = ({ account_id, resource_type, essential_only } = {}) => {
  const qs = new URLSearchParams();
  if (account_id) qs.set("account_id", account_id);
  if (resource_type) qs.set("resource_type", resource_type);
  if (essential_only) qs.set("essential_only", "true");
  return downloadFile(`/api/environments/tagging-gaps.csv?${qs.toString()}`, "tagging-gaps.csv");
};
