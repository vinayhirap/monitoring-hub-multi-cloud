// monitoring-hub/frontend/src/pages/Overview.jsx
import { useEffect, useState, useCallback, useMemo } from "react";
import { useNavigate, useSearchParams, Link } from "react-router-dom";
import { useAuth } from "../auth/AuthContext";
import { useAlertSync } from "../hooks/useAlertSync";
import { getLiveAccounts } from "../api/api";
import { useDashboardData } from "../hooks/useDashboardData";
import { summarize } from "../utils/dashboardModel";
import { StatusHero, KpiRow, ActivityPanel, FeedPanel, MatrixPanel, TopResourcesPanel, IncidentsPanel, IntelligencePanel, CoveragePanel, PanelSkeleton } from "./overview/panels";
import { PageHeader } from "../components/ui";
import { RefreshCwIcon } from "../components/icons";
import "./Overview.css";
import "./overview/dash.css";
import { useTimezone } from "../contexts/TimezoneContext";
import { getCached, setCached } from "../utils/dataCache";
import { groupByProvider, providerOf, PROVIDER_LABEL } from "../utils/providers";

const EMPTY_FILTER_TEXT = {
  Healthy:  "No accounts are fully healthy right now.",
  Warning:  "No accounts have warnings right now.",
  Critical: "No accounts are in a critical state right now.",
};

/** Group flat account rows by account_id */
function groupByAccount(accounts) {
  const map = new Map();
  for (const acc of accounts) {
    const key = acc.account_id;
    if (!map.has(key)) {
      map.set(key, {
        account_id:   acc.account_id,
        account_name: acc.account_name,
        provider:     providerOf(acc),
        environment:  acc.environment,
        owner_team:   acc.owner_team,
        regions:      [],
      });
    }
    map.get(key).regions.push(acc);
  }
  return Array.from(map.values());
}

/** Aggregate health across all regions of an account */
function aggregateStatus(regions) {
  if (regions.some(r => r.status === "critical")) return "critical";
  if (regions.some(r => r.status === "warning"))  return "warning";
  return "healthy";
}

/** Sum the per-region service rings of one account (see health_ring in
 *  app/api/live_data.py). Falls back to an empty ring for a cached payload from
 *  before the field existed; the next fetch replaces it within seconds. */
function aggregateRing(regions) {
  const out = { total: 0, healthy: 0, warning: 0, critical: 0,
                critical_services: [], warning_services: [] };
  for (const r of regions) {
    const h = r.health_ring;
    if (!h) continue;
    out.total    += h.total    || 0;
    out.healthy  += h.healthy  || 0;
    out.warning  += h.warning  || 0;
    out.critical += h.critical || 0;
    out.critical_services.push(...(h.critical_services || []));
    out.warning_services.push(...(h.warning_services  || []));
  }
  return out;
}

function aggregateStats(regions) {
  return regions.reduce(
    (acc, r) => ({
      ec2_total:       acc.ec2_total       + (r.ec2_total       || 0),
      ec2_running:     acc.ec2_running     + (r.ec2_running     || 0),
      ebs_total:       acc.ebs_total       + (r.ebs_total       || 0),
      s3_total:        acc.s3_total        + (r.s3_total        || 0),
      lambda_total:    acc.lambda_total    + (r.lambda_total    || 0),
      rds_total:       acc.rds_total       + (r.rds_total       || 0),
      // Authoritative per-account alert counts computed server-side in
      // app/api/live_data.py (resolved via resources.aws_account_id
      // across every resource type, not just EC2) -- summed across
      // this account's regions the same way every other stat here is.
      critical_alerts: acc.critical_alerts + (r.critical_alerts || 0),
      warning_alerts:  acc.warning_alerts  + (r.warning_alerts  || 0),
      // not counted as critical/warning anywhere (app/alert_rules.py)
      stale_alerts:        acc.stale_alerts        + (r.stale_alerts        || 0),
      acknowledged_alerts: acc.acknowledged_alerts + (r.acknowledged_alerts || 0),
      suppressed_alerts:   acc.suppressed_alerts   + (r.suppressed_alerts   || 0),
      // EC2-scoped rollup from app/api/live_data.py's
      // _get_ec2_instance_health_by_account() -- counts DISTINCT
      // running EC2 instances whose OWN alert, or an alert on an EBS
      // volume/ENI attached to them (tags.parent_ec2), is
      // critical/warning. Deliberately separate from critical_alerts/
      // warning_alerts above, which include every resource type (S3,
      // Lambda, RDS, ELB...) and are what the badge + status pill
      // still use. Only the HealthRing wedges use these.
      ec2_critical_instances: acc.ec2_critical_instances + (r.ec2_critical_instances || 0),
      ec2_warning_instances:  acc.ec2_warning_instances  + (r.ec2_warning_instances  || 0),
    }),
    {
      ec2_total: 0, ec2_running: 0, ebs_total: 0, s3_total: 0, lambda_total: 0, rds_total: 0,
      critical_alerts: 0, warning_alerts: 0,
      stale_alerts: 0, acknowledged_alerts: 0, suppressed_alerts: 0,
      ec2_critical_instances: 0, ec2_warning_instances: 0,
    }
  );
}

export default function Overview() {
  const navigate = useNavigate();
  const { user } = useAuth();
  const canManage = ["admin", "editor"].includes(String(user?.role || "").toLowerCase());   // same roles that can open Settings
  const [sp] = useSearchParams();
  const scopeAcct = sp.get("a") || "";
  const scopeCloud = scopeAcct ? "" : PROVIDER_LABEL[sp.get("p")] ? sp.get("p") : "";
  const inScope = useCallback(a => (scopeAcct ? String(a.account_id) === scopeAcct : !scopeCloud || providerOf(a) === scopeCloud), [scopeAcct, scopeCloud]);
  const { ianaName } = useTimezone();
  const OVERVIEW_CACHE_KEY = "overview:accounts";

  const [accounts,    setAccounts]    = useState([]);
  const [loading,     setLoading]     = useState(true);
  const [revalidating, setRevalidating] = useState(false);
  // True only when the MOST RECENT fetch attempt failed outright (network
  // error, backend unreachable) -- lets the empty state say "couldn't
  // reach the server" instead of the misleading "no accounts found" when
  // accounts genuinely exist but the last request just didn't succeed.
  const [loadError,   setLoadError]   = useState(false);
  const [filter,      setFilter]      = useState("All");
  const [lastSync,    setLastSync]    = useState(null);

  // Fleet-wide health summary (2026-09-14) -- one server-side aggregate
  // call across every account, not N per-account calls from here. See
  // GET /api/incidents/fleet-summary's own docstring.

  // Alert counts are NOT fetched independently here anymore -- see the
  // criticalAlerts/warningAlerts comment below for why (they used to
  // come from a separately-filtered GET /api/alerts/open, which is
  // exactly what made the banner disagree with the per-account tiles).
  // /api/accounts's critical_alerts/warning_alerts fields (computed
  // server-side by _get_active_alert_counts_by_account()) are now the
  // single source both the banner and the tiles read from.
  const loadAll = useCallback(async () => {
    setRevalidating(true);
    try {
      const data = await getLiveAccounts();
      const filtered = Array.isArray(data) ? data : [];
      setAccounts(filtered);
      setLoadError(false);
      setCached(OVERVIEW_CACHE_KEY, { accounts: filtered });
    } catch (err) {
      console.error("Overview: accounts fetch failed, keeping last known data:", err);
      setLoadError(true);
    }
    setLastSync(new Date());
    setLoading(false);
    setRevalidating(false);
  }, []);

  // Hydrate instantly from whatever was cached last time this page
  // loaded -- lets the dashboard render immediately on open/reload
  // instead of sitting on "Fetching live AWS data..." every time,
  // while loadAll() below still fetches fresh data in the background
  // and replaces it (and the cache) as soon as it arrives.
  useEffect(() => {
    const cached = getCached(OVERVIEW_CACHE_KEY);
    if (!cached) return;
    const filtered = cached.data.accounts || [];
    setAccounts(filtered);
    setLastSync(new Date(cached.ts));
    setLoading(false);
  }, []);

  useEffect(() => {
    loadAll();
    // safety net only: alert changes arrive instantly through useAlertSync below
    const t = setInterval(loadAll, 15000);
    return () => clearInterval(t);
  }, [loadAll]);

  // A new alert over the websocket means the server-side counts this
  // page reads (critical_alerts/warning_alerts on every account row)
  // are now stale -- refetch accounts immediately rather than waiting
  // up to 60s for the next poll, so the banner/tiles/ring update in
  // near-real-time without reintroducing a second, independently
  // filtered count of their own.
  // ANY alert change (new, resolved, acknowledged, muted, false-positive...)
  // refetches in the same tick as the Alerts page, the sidebar badge, the
  // Services tiles and every resource badge (hooks/useAlertSync.js). It used to
  // react to "new_alert" only, and the server cached this payload for 60 s per
  // worker, so the Overview trailed the Alerts page by minutes.
  useAlertSync(loadAll);


  // Group into logical accounts
  const grouped = groupByProvider(groupByAccount(accounts.filter(inScope))).flatMap(c => c.items);


  // Root cause of "the alert counts are different everywhere" (Vinay,
  // 2026-09-11): this banner used to derive its numbers from raw rows
  // in GET /api/alerts/open, filtered client-side -- i.e. RAW ALERT
  // ROW COUNT, no dedup. The per-account tiles below (acctCritical/
  // acctWarning, via aggregateStats) instead use critical_alerts/
  // warning_alerts computed server-side by
  // _get_active_alert_counts_by_account(), which counts DISTINCT
  // ALERTING RESOURCES. Same account, two different definitions of
  // "how many critical" -- e.g. HCS-PROD-MD-01's 37 disk_used_percent
  // __snap_* alerts (all on the same instance, see
  // PERFORMANCE_IMPACTING_EC2_METRICS in live_data.py) used to count
  // as 37 here but as 1 critical resource in the tiles. Summing the
  // exact same per-account server numbers the tiles already use makes
  // this banner mathematically guaranteed to agree with every tile on
  // screen -- one source of truth, not two independently-fetched and
  // independently-filtered ones.
  // Executive + Operations dashboard: real data only (utils/dashboardModel.js)
  const rowIds = useMemo(() => accounts.map(a => a.id), [accounts]);
  const dash = useDashboardData(rowIds);
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => { const t = setInterval(() => setNow(Date.now()), 30000); return () => clearInterval(t); }, []);
  const scopeIds = useMemo(() => (scopeAcct || scopeCloud ? new Set(accounts.filter(inScope).map(a => a.id)) : null), [accounts, scopeAcct, scopeCloud, inScope]);
  const model = useMemo(() => summarize({ rows: accounts, firing: dash.firing, resolved: dash.resolved, incidents: dash.incidents,
    events: dash.events, fleet: dash.fleet, now, scopeIds }), [accounts, dash.firing, dash.resolved, dash.incidents, dash.events, dash.fleet, now, scopeIds]);
  // Stale-while-revalidate: the last computed dashboard is kept per scope (small, JSON, cleared on logout with the other
  // cached data) so returning to this page or refreshing shows the previous numbers at once, labelled "updating",
  // instead of dashes. It is replaced as soon as every source has answered once. Older than 30 min = not shown.
  const [bootMs] = useState(() => Date.now());            // captured once: age of a cached view is judged at page load
  const cacheKey = `dash:model:${scopeAcct || scopeCloud || "all"}`;
  const snap = useMemo(() => {
    const c = getCached(cacheKey);
    return c?.data?.v === 1 && c.data.model && bootMs - c.ts < 30 * 60 * 1000 ? { model: c.data.model, ts: c.ts } : null;
  }, [cacheKey, bootMs]);
  const showSnap = !!snap && !dash.ready;
  const view = showSnap ? snap.model : model;
  const pend = showSnap ? {} : model.pending;
  useEffect(() => { if (dash.ready && !loading) setCached(cacheKey, { v: 1, model }); }, [dash.ready, loading, model, cacheKey]);
  const go = useCallback(to => {
    if (to.startsWith("#")) document.getElementById(to.slice(1))?.scrollIntoView({ behavior: "smooth", block: "start" });
    else navigate(to);
  }, [navigate]);

  const filteredGroups = grouped.filter(g => {
    const s = aggregateStatus(g.regions);
    if (filter === "Healthy")  return s === "healthy";
    if (filter === "Warning")  return s === "warning";
    if (filter === "Critical") return s === "critical";
    return true;
  });

  return (
    <div className="overview">
      <PageHeader
        title="Overview"
        subtitle="What is happening, what is unhealthy, where, and what changed"
        meta={lastSync && (<>Synced {lastSync.toLocaleTimeString("en-US", { hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false, timeZone: ianaName })}{revalidating && " · updating…"}</>)}
        actions={<button className="btn-refresh" onClick={loadAll} title="Refresh now"><RefreshCwIcon size={13} className="ico-inline" />Refresh</button>}
      />

      {!loading && (
        <>
          <StatusHero verdict={view.verdict} kpi={view.kpi} fetchedAt={showSnap ? snap.ts : dash.fetchedAt} now={now} revalidating={revalidating || showSnap} pending={pend} />
          <KpiRow kpi={view.kpi} onGo={go} pending={pend} />
        </>
      )}

      {/* Accounts: directly under the KPI row; keeps its own skeleton while loading */}
      <div className="ov-accounts">
        <div className="ov-section-bar">
          <h2 style={{ fontSize: 17, fontWeight: 700 }}>
            Accounts
            <span style={{ fontWeight: 400, fontSize: 13, color: "var(--text-muted)", marginLeft: 8 }}>
              ({filter === "All" ? filteredGroups.length : `${filteredGroups.length} of ${grouped.length}`})
            </span>
            {canManage && <Link to="/settings#accounts" className="ov-link" style={{ fontSize: 12, fontWeight: 600, marginLeft: 14 }}>Manage accounts &amp; regions →</Link>}
          </h2>
          <div className="filter-row">
            <span style={{ fontSize: 13, color: "var(--text-muted)", marginRight: 6 }}>Filter:</span>
            {["All", "Healthy", "Warning", "Critical"].map(f => (
              <button
                key={f}
                className={`f-btn ${filter === f ? "f-active" : ""}`}
                onClick={() => setFilter(f)}
              >
                {f}
              </button>
            ))}
          </div>
        </div>

        {loading ? (
          <div className="accounts-grid">
            <SkeletonAccountCard /><SkeletonAccountCard /><SkeletonAccountCard />
          </div>
        ) : filteredGroups.length === 0 && loadError ? (
          <div className="ov-empty">
            Couldn't reach the server just now — showing the last known state.{" "}
            <span className="ov-link" onClick={loadAll}>Retry →</span>
          </div>
        ) : filteredGroups.length === 0 && grouped.length > 0 ? (
          // Accounts exist, the FILTER matches none of them. This used to say "No accounts found. Onboard an account",
          // which is wrong: nothing is missing, nothing is critical.
          <div className="ov-empty">
            {EMPTY_FILTER_TEXT[filter] || "No accounts match this filter."}{" "}
            <span className="ov-link" onClick={() => setFilter("All")}>Show all accounts →</span>
          </div>
        ) : filteredGroups.length === 0 ? (
          <div className="ov-empty">
            No accounts found.{" "}
            <span className="ov-link" onClick={() => navigate("/onboarding")}>Onboard an account →</span>
          </div>
        ) : (
          <div className="accounts-grid">
            {filteredGroups.map(group => (
              <AccountGroupCard
                key={group.account_id}
                group={group}
                onRegionClick={(regionRow) => navigate(`/accounts/${regionRow.id}/services`)}
              />
            ))}
          </div>
        )}
      </div>

      {!loading && (
        <div className="dash-grid">
          <div className="span-7">{pend.firing ? <PanelSkeleton title="Alert activity, last 24 hours" /> : <ActivityPanel activity={view.activity} tz={ianaName} />}</div>
          <div className="span-5">{pend.firing || pend.resolved ? <PanelSkeleton title="Recent changes" /> : <FeedPanel feed={view.feed} total={view.feedTotal} now={now} onGo={go} />}</div>
          <div className="span-7">{pend.firing ? <PanelSkeleton title="Where it is happening" /> : <MatrixPanel matrix={view.matrix} onGo={go} />}</div>
          <div className="span-5">{pend.firing ? <PanelSkeleton title="Top problematic resources" /> : <TopResourcesPanel rows={view.topResources} onGo={go} />}</div>
          <div className="span-4">{pend.incidents ? <PanelSkeleton title="Active incidents" rows={3} /> : <IncidentsPanel incidents={view.incidents} capped={dash.incidentsCapped} now={now} onGo={go} />}</div>
          <div className="span-4">{pend.firing || pend.fleet ? <PanelSkeleton title="Anomalies and forecasts" rows={3} /> : <IntelligencePanel anomalies={view.anomalies} fleet={showSnap ? snap.model.fleetView ?? null : dash.fleet} kpi={view.kpi} now={now} onGo={go} />}</div>
          <div className="span-4"><CoveragePanel freshness={view.freshness} kpi={view.kpi} onGo={go} /></div>
        </div>
      )}
    </div>
  );
}

// ─── Account Group Card ──────────────────────────────────────────────────────
// Account name, health ring and a region picker. Choosing a region opens that region's Services page.

function AccountGroupCard({ group, onRegionClick }) {
  const status = aggregateStatus(group.regions);
  // The ring is in units of services (the tiles on the Services page), coloured by firing alerts; worst severity wins.
  const ring = aggregateRing(group.regions);
  const ringHealthy = Math.max(0, ring.total - ring.critical - ring.warning);

  return (
    <div className={`account-card ac-${status}`}>
      <div className="acc-name">{group.account_name}<span className="acc-cloud">{PROVIDER_LABEL[group.provider]}</span></div>

      <div className="acc-body">
        <HealthRing ring={ring} />
        {ring.total > 0 ? (
          <div className="ring-legend">
            <span className="ring-legend-row"><i className="lg lg-ok" />{ringHealthy} healthy</span>
            <span className="ring-legend-row"><i className="lg lg-warn" />{ring.warning} warning</span>
            <span className="ring-legend-row"><i className="lg lg-crit" />{ring.critical} critical</span>
          </div>
        ) : (
          <div className="ring-legend ring-legend-empty">No monitored services yet</div>
        )}
      </div>

      <select
        className="ui-input acc-region-select"
        aria-label={`Open a ${group.provider === "onprem" ? "site" : "region"} of ${group.account_name}`}
        value=""
        onChange={e => {
          const row = group.regions.find(r => String(r.id) === e.target.value);
          if (row) onRegionClick(row);
        }}
      >
        <option value="" disabled>{group.provider === "onprem" ? "Select site" : "Select region"}</option>
        {group.regions.map(r => (
          <option key={r.id} value={r.id}>
            {r.region}{r.status && r.status !== "healthy" ? ` (${r.status})` : ""}
          </option>
        ))}
      </select>
    </div>
  );
}

// ─── Shared sub-components (unchanged from original) ─────────────────────────

function HealthRing({ ring }) {
  const r    = 28;
  const circ = 2 * Math.PI * r;
  const sw   = 7;
  const [tooltip, setTooltip] = useState(null);

  const total    = ring?.total    || 0;
  const critical = ring?.critical || 0;
  const warning  = ring?.warning  || 0;
  const healthy  = Math.max(0, total - critical - warning);

  const names = (keys) => Array.from(new Set(keys || [])).map(k => String(k).toUpperCase()).join(", ");

  if (total === 0) {
    return (
      <div className="h-ring-wrap" title="No monitored services yet">
        <svg width="70" height="70" viewBox="0 0 70 70">
          <circle cx="35" cy="35" r={r} fill="none" stroke="rgba(99,130,190,0.12)" strokeWidth={sw} />
        </svg>
        <div className="h-ring-label">
          <div className="h-ring-num" style={{ color: "var(--text-muted)" }}>0</div>
          <div className="h-ring-sub">services</div>
        </div>
      </div>
    );
  }

  const rawSegs = [
    { count: healthy,  color: "#22c55e", label: "Healthy",  detail: null },
    { count: warning,  color: "#f59e0b", label: "Warning",  detail: names(ring.warning_services)  },
    { count: critical, color: "#ef4444", label: "Critical", detail: names(ring.critical_services) },
  ].filter(s => s.count > 0);

  let offsetAngle = 0;
  const paths = rawSegs.map((seg, i) => {
    const pct   = seg.count / total;
    const angle = pct * 360;
    const dash  = pct * circ;
    const gap   = circ - dash;
    const rotate = offsetAngle - 90;
    offsetAngle += angle;
    return (
      <circle
        key={i}
        cx="35" cy="35" r={r}
        fill="none"
        stroke={seg.color}
        strokeWidth={sw}
        strokeDasharray={`${dash} ${gap}`}
        strokeDashoffset={0}
        strokeLinecap="butt"
        transform={`rotate(${rotate} 35 35)`}
        style={{ cursor: "pointer" }}
        onMouseEnter={() => setTooltip({ label: seg.label, count: seg.count, color: seg.color, detail: seg.detail })}
        onMouseLeave={() => setTooltip(null)}
      />
    );
  });

  const centreColor = critical > 0 ? "#ef4444" : warning > 0 ? "#f59e0b" : "#22c55e";
  const summary = `${total} service${total !== 1 ? "s" : ""}: ${healthy} healthy, ${warning} warning, ${critical} critical`;

  return (
    <div className="h-ring-wrap" style={{ position: "relative" }} role="img" aria-label={summary} title={summary}>
      <svg width="70" height="70" viewBox="0 0 70 70">
        <circle cx="35" cy="35" r={r} fill="none" stroke="rgba(99,130,190,0.08)" strokeWidth={sw} />
        {paths}
      </svg>
      <div className="h-ring-label">
        <div className="h-ring-num" style={{ color: centreColor }}>{total}</div>
        <div className="h-ring-sub">services</div>
      </div>
      {tooltip && (
        <div style={{
          position: "absolute", bottom: "100%", left: "50%", transform: "translateX(-50%)",
          background: "var(--bg-elevated, #1e293b)",
          border: `1px solid ${tooltip.color}50`,
          borderRadius: 6, padding: "5px 10px",
          fontSize: 11, fontWeight: 600, whiteSpace: "nowrap",
          color: tooltip.color, pointerEvents: "none", zIndex: 10,
          marginBottom: 4, boxShadow: "0 4px 12px rgba(0,0,0,0.3)",
        }}>
          {tooltip.label}: {tooltip.count} service{tooltip.count !== 1 ? "s" : ""}
          {tooltip.detail ? ` (${tooltip.detail})` : ""}
        </div>
      )}
    </div>
  );
}

function IconAccounts() {
  return <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8"><path d="M3 21h18"/><path d="M6 21V7l6-4 6 4v14"/><path d="M10 21v-6h4v6"/><path d="M9 10h.01M15 10h.01M9 14h.01M15 14h.01"/></svg>;
}
function IconHealthy() {
  return <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8"><path d="M22 11.08V12a10 10 0 1 1-5.93-9.14"/><polyline points="22 4 12 14.01 9 11.01"/></svg>;
}
function IconWarning() {
  return <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8"><path d="M10.29 3.86 1.82 18a2 2 0 0 0 1.71 3h16.94a2 2 0 0 0 1.71-3L13.71 3.86a2 2 0 0 0-3.42 0z"/><line x1="12" y1="9" x2="12" y2="13"/><line x1="12" y1="17" x2="12.01" y2="17"/></svg>;
}
function IconCritical() {
  return <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8"><circle cx="12" cy="12" r="10"/><line x1="12" y1="8" x2="12" y2="12"/><line x1="12" y1="16" x2="12.01" y2="16"/></svg>;
}

// Skeleton placeholders shown ONLY on a genuine first-ever load (no
// cache to hydrate from yet) -- a shimmering approximation of the real
// layout communicates "this is actively loading" far more convincingly
// than a spinner + line of text, and avoids the summary tiles briefly
// showing a bare "0" that reads as a confirmed (rather than pending)
// count.
function SkeletonTile() {
  return (
    <div className="sum-tile sum-default">
      <span className="sum-icon sk-block" style={{ width: 32, height: 32 }} />
      <div className="sum-body">
        <div className="sk-block" style={{ width: 70, height: 10, marginBottom: 6 }} />
        <div className="sk-block" style={{ width: 40, height: 20 }} />
      </div>
    </div>
  );
}

function SkeletonAccountCard() {
  return (
    <div className="account-card" style={{ cursor: "default" }}>
      <div className="sk-block" style={{ width: "60%", height: 15, marginBottom: 8 }} />
      <div className="sk-block" style={{ width: "40%", height: 11, marginBottom: 12 }} />
      <div style={{ display: "flex", gap: 5, marginBottom: 14 }}>
        <div className="sk-block" style={{ width: 50, height: 16, borderRadius: 10 }} />
        <div className="sk-block" style={{ width: 64, height: 16, borderRadius: 10 }} />
      </div>
      <div className="acc-body">
        <div className="sk-block" style={{ width: 76, height: 76, borderRadius: "50%", flexShrink: 0 }} />
        <div className="acc-chips" style={{ flex: 1 }}>
          <div className="sk-block" style={{ width: "100%", height: 26, marginBottom: 6 }} />
          <div className="sk-block" style={{ width: "100%", height: 26, marginBottom: 6 }} />
          <div className="sk-block" style={{ width: "100%", height: 26, marginBottom: 6 }} />
          <div className="sk-block" style={{ width: "100%", height: 26 }} />
        </div>
      </div>
    </div>
  );
}

/** Firing-alert banner. Tone follows the worst severity present: red with a dot when anything is
 *  CRITICAL, amber (no dot) when there are only warnings, so a banner is never red without a critical. */

function SummaryTile({ icon, label, value, color, pulse, sub, onClick, hint }) {
  const clickable = typeof onClick === "function";
  return (
    <div
      className={`sum-tile sum-${color || "default"}${clickable ? " sum-clickable" : ""}`}
      style={{ position: "relative" }}
      {...(clickable ? {
        role: "button", tabIndex: 0, title: hint || "Click to see the list",
        onClick,
        onKeyDown: (e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); onClick(); } },
      } : {})}
    >
      {pulse && <span className="pulse-ring" />}
      <span className="sum-icon">{icon}</span>
      <div className="sum-body">
        <div className="sum-label">{label}</div>
        <div className="sum-value">{value}</div>
        {sub && <div className="sum-sub">{sub}</div>}
        {clickable && <div className="sum-more">{hint || "View list"} →</div>}
      </div>
    </div>
  );
}

/** Slide-over listing exactly what the "Resources Need Attention" tile counts. */

