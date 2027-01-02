// src/components/Layout.jsx
import { Suspense } from "react";
import { Outlet, NavLink, useNavigate, useLocation } from "react-router-dom";
import { useAuth } from "../auth/AuthContext";
import { useState, useEffect, useRef, useCallback } from "react";
import AlertToast from "./AlertToast";
import { useTimezone } from "../contexts/TimezoneContext";
import { useWebSocket } from "../hooks/useWebSocket";
import "./Layout.css";
import "./shared-controls.css";
import ErrorBoundary from "./ErrorBoundary";
import ChangePasswordDialog from "./ChangePasswordDialog";
import { Breadcrumb, LiveChip, UserMenu, ScopeSwitcher, NotificationBell, CommandPalette } from "./shell";
import { useAccountsIndex } from "../hooks/useAccountsIndex";
import { StatusBeacon } from "./ui";
import { useSearchHotkey } from "../hooks/useSearchHotkey";
import { getAlertCounts, getEnvironmentSummary } from "../api/api";
import { useAlertSync } from "../hooks/useAlertSync";

// Role-based nav visibility:
// admin   → all items
// editor  → overview, alerts, compliance, settings (NO onboarding, NO user mgmt)
// viewer  → overview, alerts, compliance (NO onboarding, NO user mgmt, NO settings)
// `roles` stays the filter for general app pages (unrelated to the
// RBAC permission matrix below). User Management is the one item this
// spec's permission model actually covers, so it's filtered by
// `perm` (checked via hasPermission from AuthContext) instead of a
// role array -- see visibleNav below. This is the intended pattern
// going forward: add `perm: "some.code"` to a nav item instead of
// widening `roles`, as more of the app gets its own permission codes.
const NAV_ITEMS = [
  // Overview
  { group: "Overview", to: "/overview", label: "Overview", icon: OverviewIcon, roles: ["admin","editor","viewer"] },
  // Infrastructure (the per-account/region tree is injected live from the accounts index)
  { group: "Infrastructure", to: "/onboarding", label: "Account Onboarding", icon: OnboardIcon, roles: ["admin","editor"], perm: "accounts.onboard" },
  { group: "Infrastructure", to: "/resources", label: "Resources", icon: ReportsIcon, roles: ["admin","editor","viewer"], perm: "resources.view" },
  { group: "Infrastructure", to: "/environments", label: "Environments", icon: EnvironmentsIcon, roles: ["admin","editor","viewer"], perm: "environments.view", envBadge: true },
  { group: "Infrastructure", to: "/host-agents", label: "Host Agents", icon: HostAgentsIcon, roles: ["admin","editor","viewer"], perm: "hostagents.view" },
  { group: "Infrastructure", to: "/onprem", label: "On-Prem Monitoring", icon: OnPremIcon, roles: ["admin","editor","viewer"], perm: "hostagents.view" },
  // Monitoring
  { group: "Monitoring", to: "/slos",                label: "SLOs",                icon: SloIcon,         roles: ["admin","editor","viewer"], perm: "slo.view" },
  { group: "Monitoring", to: "/synthetic-checks",    label: "Synthetic Checks",    icon: SyntheticIcon,   roles: ["admin","editor","viewer"], perm: "synthetic.view" },
  { group: "Monitoring", to: "/security-findings",   label: "Security Findings",   icon: SecurityIcon,    roles: ["admin","editor","viewer"], perm: "security.view" },
  { group: "Monitoring", to: "/maintenance-windows", label: "Maintenance Windows", icon: MaintenanceIcon, roles: ["admin","editor","viewer"], perm: "maintenance.view" },
  // Alerts & Incidents
  { group: "Alerts & Incidents", to: "/alerts",               label: "Alerts",              icon: AlertIcon,      roles: ["admin","editor","viewer"], badge: true },
  { group: "Alerts & Incidents", to: "/escalation-policies",  label: "Escalation Policies", icon: EscalationIcon, roles: ["admin","editor","viewer"], perm: "escalation.view" },
  { group: "Alerts & Incidents", to: "/status-page-admin",    label: "Status Page",         icon: StatusPageIcon, roles: ["admin","editor"],          perm: "status_page.manage" },
  // Intelligence
  { group: "Intelligence", to: "/search", label: "Smart Search", icon: SearchNavIcon, roles: ["admin","editor","viewer"], perm: "search.query" },
  // Reports
  { group: "Reports", to: "/reports",    label: "Reports",    icon: ReportsIcon,    roles: ["admin","editor","viewer"], perm: "reports.view", feature: "reports" },
  { group: "Reports", to: "/email-center", label: "Email & Reports", icon: EmailCenterIcon, roles: ["admin","editor"], perm: "emailcenter.view", feature: "email_center" },
  { group: "Reports", to: "/compliance", label: "Compliance", icon: ComplianceIcon, roles: ["admin","editor","viewer"], perm: "environments.view" },
  // Administration
  { group: "Administration", to: "/access", label: "Access Control", icon: UsersIcon, roles: ["admin","editor","viewer"], perm: "users.view" },
  { group: "Administration", to: "/settings",   label: "Settings",            icon: SettingsIcon, roles: ["admin","editor"] },
  { group: "Administration", to: "/api-cost",   label: "Cloud Cost",          icon: CostIcon,     roles: ["admin","editor"], perm: "usage.view" },
  // Help (every role; the page itself only receives the sections the server allows this user to read)
  { group: "Help", to: "/help", label: "Help", icon: HelpIcon, roles: ["admin","editor","viewer"], perm: "help.view" },
  // Hidden (route + page + backend intact, not linked): /op-events (Operational Events,
  // perm operations.view) and /deploy-risk (Deploy Risk, perm deploy_risk.view). To
  // re-enable, add the entry here (and the route in App.jsx for Deploy Risk).
];

const GROUP_ORDER = ["Overview", "Infrastructure", "Monitoring", "Alerts & Incidents", "Intelligence", "Reports", "Administration", "Help"];
const INFRA_MAX = 6;   // account/region links shown in the sidebar before "All accounts"
const STATUS_RANK = { critical: 0, warning: 1, healthy: 2 };
const TONE = { critical: "crit", warning: "warn", healthy: "ok" };

export default function Layout() {
  const { user, logout, hasPermission, hasFeature } = useAuth();
  const navigate          = useNavigate();
  const location          = useLocation();
  const { timezone, setTimezone, ianaName } = useTimezone();
  const role              = (user?.role || "viewer").toLowerCase();
  const [now, setNow]     = useState(new Date());
  const [alertCount, setAlertCount] = useState(0);
  const [envQueue, setEnvQueue] = useState(0);   // resources waiting in Environments > Needs classification
  const [dark, setDark]   = useState(() => localStorage.getItem("theme") !== "light");
  // Sidebar: >=1280px opens expanded (persisted choice), 900-1279 opens as the icon rail,
  // <900 is an off-canvas drawer that always starts closed.
  const [navOpen, setNavOpen] = useState(() => {
    if (typeof window === "undefined" || window.innerWidth < 900) return false;
    let pref = null; try { pref = localStorage.getItem("mh:nav"); } catch { /* storage unavailable */ }
    return pref ? pref === "full" : window.innerWidth >= 1280;
  });
  const toggleNav = useCallback(() => setNavOpen(o => {
    const n = !o;
    if (window.innerWidth >= 900) { try { localStorage.setItem("mh:nav", n ? "full" : "rail"); } catch { /* ignore */ } }
    return n;
  }), []);
  const closeDrawer = () => { if (window.innerWidth < 900) setNavOpen(false); };
  const [compact, setCompact] = useState(() => { try { return localStorage.getItem("mh:density") === "compact"; } catch { return false; } });
  const [paletteOpen, setPaletteOpen] = useState(false);
  const [pwOpen, setPwOpen] = useState(false);
  const accountRows = useAccountsIndex(true);
  const [lastOkAt, setLastOkAt] = useState(null);   // last successful counts poll (drives the Live/Stale chip)
  const { isConnected: wsUp } = useWebSocket("alerts");

  useEffect(() => {
    document.documentElement.setAttribute("data-theme", dark ? "dark" : "light");
    localStorage.setItem("theme", dark ? "dark" : "light");
  }, [dark]);

  useEffect(() => {
    if (compact) document.documentElement.setAttribute("data-density", "compact");
    else document.documentElement.removeAttribute("data-density");
    try { localStorage.setItem("mh:density", compact ? "compact" : "comfortable"); } catch { /* ignore */ }
  }, [compact]);

  useEffect(() => {
    const t = setInterval(() => setNow(new Date()), 1000);
    return () => clearInterval(t);
  }, []);

  // Sidebar alert badge. The fetch lives inside the effect (as before) and is
  // exposed through a ref so useAlertSync can trigger the same refresh.
  const refreshBadgeRef = useRef(() => {});
  useEffect(() => {
    async function fetchCount() {
      try {
        // Uncapped, authoritative count -- see app/api/alerts.py's /counts
        // endpoint (the old client-side count of the LIMIT-capped
        // /api/alerts/open list undercounted). Routed through apiFetch via
        // getAlertCounts() so a 401 bounces to /login instead of failing
        // silently forever against a dead session.
        const data = await getAlertCounts();
        setAlertCount(data.active ?? 0);
        setLastOkAt(Date.now());
      } catch {}
    }
    refreshBadgeRef.current = fetchCount;
    fetchCount();
    const t = setInterval(fetchCount, 15000);   // safety net; changes arrive via useAlertSync
    return () => clearInterval(t);
  }, []);

  // Needs-classification count for the Environments nav item. Only for users who can open that
  // page, once a minute, and a failure just leaves the previous number (it is a hint, not data).
  const canSeeEnvQueue = hasPermission("environments.view");
  useEffect(() => {
    if (!canSeeEnvQueue) return undefined;
    let live = true;
    const tick = () => getEnvironmentSummary()
      .then(d => { if (live) setEnvQueue(d.needs_classification ?? 0); }).catch(() => {});
    tick();
    const t = setInterval(tick, 60000);
    return () => { live = false; clearInterval(t); };
  }, [canSeeEnvQueue]);

  // same-tick refresh with every other page when alert state changes
  useAlertSync(() => refreshBadgeRef.current());

  function handleLogout() {
    logout();
    navigate("/login", { replace: true });
  }

  // Respects the IST/UTC selector in the topbar (TimezoneContext) —
  // previously hardcoded to Asia/Kolkata regardless of any preference.
  const timeStr = now.toLocaleTimeString("en-US", {
    hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false,
    timeZone: ianaName,
  });

  // An item with a `perm` must pass the real permission check (not just
  // the role array) -- role stays a coarse first filter for everything
  // else, `perm` is the actual RBAC-spec authorization decision where
  // it's defined. Backend enforcement (app/auth/permissions.py) is
  // independent of this either way; this only controls what's shown.
  // An item with a `feature` must ALSO pass that per-environment flag
  // (GET /api/permissions/me's features field) -- e.g. Reports is
  // hidden entirely on any box with REPORTS_ENABLED=false, not just
  // permission-gated, so dev shows no dead nav entry for a feature
  // that isn't running there.
  const visibleNav = NAV_ITEMS.filter(item =>
    item.roles.includes(role) &&
    (!item.perm || hasPermission(item.perm)) &&
    (!item.feature || hasFeature(item.feature))
  );

  // Grouped nav in the fixed IA order. Infrastructure also lists the live account/region
  // tree (sorted worst-first); it exists only when the user actually has accounts or items.
  const infraRows = [...accountRows].sort((x, y) =>
    (STATUS_RANK[x.status] ?? 3) - (STATUS_RANK[y.status] ?? 3) || String(x.account_name).localeCompare(String(y.account_name)) || String(x.region).localeCompare(String(y.region)));
  const navGroups = GROUP_ORDER.map(name => ({ name, items: visibleNav.filter(i => i.group === name) }))
    .filter(g => g.items.length || (g.name === "Infrastructure" && infraRows.length));

  // Browser tab title follows the current page.
  const activeItem = visibleNav.find(n => location.pathname.startsWith(n.to));
  useEffect(() => {
    const m = location.pathname.match(/^\/accounts\/(\d+)(?:\/([^/]+))?/);
    let label = activeItem ? activeItem.label : location.pathname.startsWith("/op-events") ? "Operational Events" : "Overview";
    if (m) {
      const SUB = { services: "Services", topology: "Topology", incidents: "Incidents" };
      const row = accountRows.find(r => String(r.id) === m[1]);
      label = `${m[2] ? (SUB[m[2]] || m[2].toUpperCase()) : "Account"} \u00b7 ${row ? row.account_name : `Account ${m[1]}`}`;
    }
    document.title = `${label} \u00b7 CloudOps`;
  }, [activeItem, location.pathname, accountRows]);

  const openPalette = useCallback(() => setPaletteOpen(true), []);
  useSearchHotkey(openPalette);

  return (
    <div className={`layout ${navOpen ? "nav-open" : ""}`}>
      <a href="#main-content" className="skip-link" onClick={e => { e.preventDefault(); document.getElementById("main-content")?.focus(); }}>Skip to main content</a>
      <div className="sidebar-scrim" onClick={() => setNavOpen(false)} aria-hidden="true" />
      <aside className="sidebar">
        <nav className="sidebar-nav" aria-label="Primary">
          {navGroups.map(g => (
            <div className="nav-group" key={g.name} role="group" aria-label={g.name}>
              {!(g.items.length === 1 && g.items[0].label === g.name && g.name !== "Infrastructure") && <div className="nav-group-label">{g.name}</div>}
              {g.name === "Infrastructure" && infraRows.slice(0, INFRA_MAX).map(r => (
                <NavLink
                  key={`acct-${r.id}`}
                  to={`/accounts/${r.id}/services`}
                  title={`${r.account_name} · ${r.region}`}
                  onClick={closeDrawer}
                  className={() => `nav-item nav-acct ${location.pathname === `/accounts/${r.id}` || location.pathname.startsWith(`/accounts/${r.id}/`) ? "nav-active" : ""}`}
                >
                  <span className="nav-icon"><StatusBeacon tone={TONE[r.status] || "mute"} /></span>
                  <span className="nav-label nav-acct-label">{r.account_name}<span className="nav-acct-region">{r.region}</span></span>
                </NavLink>
              ))}
              {g.name === "Infrastructure" && infraRows.length > INFRA_MAX && (
                <NavLink to="/overview" onClick={closeDrawer} className="nav-item nav-more" title="All accounts">
                  <span className="nav-icon"><OverviewIcon /></span>
                  <span className="nav-label">All accounts ({new Set(infraRows.map(r => r.account_id)).size})</span>
                </NavLink>
              )}
              {g.items.map(({ to, label, icon: Icon, badge, envBadge }) => (
                <NavLink
                  key={to}
                  to={to}
                  title={label}
                  onClick={closeDrawer}
                  className={({ isActive }) => `nav-item ${isActive ? "nav-active" : ""}`}
                >
                  <span className="nav-icon"><Icon /></span>
                  <span className="nav-label">{label}</span>
                  {badge && alertCount > 0 && (
                    <span className="nav-badge">{alertCount}</span>
                  )}
                  {envBadge && envQueue > 0 && (
                    <span className="nav-badge" title="Resources waiting to be classified">{envQueue}</span>
                  )}
                </NavLink>
              ))}
            </div>
          ))}
        </nav>
      </aside>

      <div className="main-wrap">
        <header className="topbar">
          <button
            className="btn-nav-toggle"
            onClick={toggleNav}
            aria-label={navOpen ? "Close navigation menu" : "Open navigation menu"}
            aria-expanded={navOpen}
            title={navOpen ? "Collapse sidebar" : "Expand sidebar"}
          >
            <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2">
              <line x1="3" y1="6" x2="21" y2="6"/>
              <line x1="3" y1="12" x2="21" y2="12"/>
              <line x1="3" y1="18" x2="21" y2="18"/>
            </svg>
          </button>
          <div className="topbar-brand">
            <div className="sidebar-logo">
              <svg width="24" height="24" viewBox="0 0 512 512" xmlns="http://www.w3.org/2000/svg" aria-label="CloudOps">
                <rect width="512" height="512" rx="112" fill="#0b1220" />
                <g transform="translate(-891.82,2.79) scale(0.8064)">
                  <path fill="#2bb3ac" d="M1331.98,222.58c41.39-41.42,103.91-48.88,152.93-22.35l53.65-53.65c-79.15-54.58-188.41-46.67-258.82,23.77-70.44,70.4-78.35,179.67-23.77,258.82l53.65-53.65c-26.53-49.02-19.07-111.55,22.35-152.93Z" />
                  <path fill="#2bb3ac" d="M1567.06,457.66c70.44-70.44,78.35-179.7,23.73-258.85l-53.65,53.65c26.53,49.02,19.07,111.55-22.32,152.97-41.42,41.39-103.95,48.85-152.93,22.32l-53.65,53.65c79.15,54.62,188.38,46.71,258.82-23.73Z" />
                </g>
              </svg>
            </div>
            <div className="sidebar-brand-text">
              <div className="sidebar-brand-sub">AURIONPRO</div>
              <div className="sidebar-brand-name">CloudOps</div>
            </div>
          </div>
          <Breadcrumb pathname={location.pathname} navItems={NAV_ITEMS} />
          <div className="topbar-right">
            <ScopeSwitcher rows={accountRows} />
            <button type="button" className="tb-search" onClick={openPalette} aria-label="Search and jump (Ctrl+K)">
              <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" aria-hidden="true"><circle cx="11" cy="11" r="8"/><line x1="21" y1="21" x2="16.65" y2="16.65"/></svg>
              <span>Search</span><kbd>Ctrl K</kbd>
            </button>
            <LiveChip connected={wsUp} lastOkAt={lastOkAt} now={now.getTime()} />
            <NotificationBell count={alertCount} />
            <div className="topbar-clock">
              {timeStr} <span className="topbar-tz">{timezone}</span>
            </div>
            <UserMenu
              username={user?.username ?? "admin"}
              role={role}
              dark={dark}
              onToggleTheme={() => setDark(d => !d)}
              compact={compact}
              onToggleDensity={() => setCompact(c => !c)}
              timezone={timezone}
              onTimezone={setTimezone}
              onChangePassword={() => setPwOpen(true)}
              onLogout={handleLogout}
            />
          </div>
        </header>
        <main className="main-content" id="main-content" tabIndex={-1}>
          <div className="page-frame"><ErrorBoundary key={location.pathname}><Suspense fallback={<div className="ui-sub" role="status" style={{ padding: 24 }}>Loading…</div>}><Outlet /></Suspense></ErrorBoundary></div>
          <AlertToast />
        </main>
        <CommandPalette open={paletteOpen} onClose={() => setPaletteOpen(false)} pages={visibleNav} rows={accountRows}
          canSmartSearch={visibleNav.some(n => n.to === "/search")} />
        {pwOpen && <ChangePasswordDialog username={user?.username ?? ""} onClose={() => setPwOpen(false)} />}
      </div>
    </div>
  );
}

function OverviewIcon()    { return <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2"><rect x="3" y="3" width="7" height="7"/><rect x="14" y="3" width="7" height="7"/><rect x="14" y="14" width="7" height="7"/><rect x="3" y="14" width="7" height="7"/></svg>; }
function AlertIcon()       { return <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2"><path d="M18 8A6 6 0 0 0 6 8c0 7-3 9-3 9h18s-3-2-3-9"/><path d="M13.73 21a2 2 0 0 1-3.46 0"/></svg>; }
function OnboardIcon()     { return <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2"><circle cx="12" cy="12" r="10"/><line x1="12" y1="8" x2="12" y2="16"/><line x1="8" y1="12" x2="16" y2="12"/></svg>; }
function UsersIcon()       { return <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2"><path d="M17 21v-2a4 4 0 0 0-4-4H5a4 4 0 0 0-4 4v2"/><circle cx="9" cy="7" r="4"/><path d="M23 21v-2a4 4 0 0 0-3-3.87"/><path d="M16 3.13a4 4 0 0 1 0 7.75"/></svg>; }
// Compliance = audit trail / controls -> shield with a check. Reports = generated documents -> page with a bar chart.
// (They used to be two near-identical text-page glyphs, indistinguishable in the sidebar.)
function ComplianceIcon()  { return <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"><path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z"/><polyline points="9 12 11 14 15 10"/></svg>; }
function SettingsIcon()    { return <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2"><circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.65 1.65 0 0 0 .33 1.82l.06.06a2 2 0 0 1-2.83 2.83l-.06-.06a1.65 1.65 0 0 0-1.82-.33 1.65 1.65 0 0 0-1 1.51V21a2 2 0 0 1-4 0v-.09A1.65 1.65 0 0 0 9 19.4a1.65 1.65 0 0 0-1.82.33l-.06.06a2 2 0 0 1-2.83-2.83l.06-.06A1.65 1.65 0 0 0 4.68 15a1.65 1.65 0 0 0-1.51-1H3a2 2 0 0 1 0-4h.09A1.65 1.65 0 0 0 4.6 9a1.65 1.65 0 0 0-.33-1.82l-.06-.06a2 2 0 0 1 2.83-2.83l.06.06A1.65 1.65 0 0 0 9 4.68a1.65 1.65 0 0 0 1-1.51V3a2 2 0 0 1 4 0v.09a1.65 1.65 0 0 0 1 1.51 1.65 1.65 0 0 0 1.82-.33l.06-.06a2 2 0 0 1 2.83 2.83l-.06.06A1.65 1.65 0 0 0 19.4 9a1.65 1.65 0 0 0 1.51 1H21a2 2 0 0 1 0 4h-.09a1.65 1.65 0 0 0-1.51 1z"/></svg>; }
// Added alongside the Op Events / Escalation Policies pages (roadmap
// phases 5/9) -- these pages existed with working routes but no nav
// entry at all, so they were only reachable by typing the URL directly.
function OpEventsIcon()    { return <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2"><polyline points="22 12 18 12 15 21 9 3 6 12 2 12"/></svg>; }
function EnvironmentsIcon() { return <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2"><rect x="3" y="4" width="18" height="5" rx="1"/><rect x="3" y="11" width="18" height="5" rx="1"/><line x1="7" y1="19" x2="17" y2="19"/></svg>; }
function OnPremIcon()      { return <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"><rect x="9" y="3" width="6" height="6" rx="1"/><rect x="3" y="15" width="6" height="6" rx="1"/><rect x="15" y="15" width="6" height="6" rx="1"/><path d="M12 9v3M6 15v-3h12v3"/></svg>; }
function HostAgentsIcon()  { return <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"><rect x="2" y="3" width="20" height="14" rx="2"/><line x1="8" y1="21" x2="16" y2="21"/><line x1="12" y1="17" x2="12" y2="21"/><polyline points="6 10 9 10 11 7 13 13 15 10 18 10"/></svg>; }
function EscalationIcon()  { return <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2"><line x1="12" y1="19" x2="12" y2="5"/><polyline points="5 12 12 5 19 12"/></svg>; }
function SyntheticIcon()   { return <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2"><polyline points="22 12 18 12 15 21 9 3 6 12 2 12"/></svg>; }
function SloIcon()         { return <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2"><line x1="12" y1="3" x2="12" y2="21"/><path d="M5 8 2 15a3 3 0 0 0 6 0Z"/><path d="M19 8l-3 7a3 3 0 0 0 6 0Z"/><path d="M7 8h10"/><path d="M12 3 7 8"/><path d="M12 3l5 5"/></svg>; }
function SecurityIcon()    { return <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2"><path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10Z"/></svg>; }
function MaintenanceIcon() { return <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2"><path d="M14.7 6.3a4 4 0 0 1-4.9 5.4l-6 6a2 2 0 0 0 2.8 2.8l6-6a4 4 0 0 1 5.4-4.9l-3-3Z"/></svg>; }
function DeployRiskIcon()  { return <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2"><polygon points="13 2 3 14 12 14 11 22 21 10 12 10 13 2"/></svg>; }
function SearchNavIcon()   { return <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2"><circle cx="11" cy="11" r="8"/><line x1="21" y1="21" x2="16.65" y2="16.65"/></svg>; }
function StatusPageIcon()  { return <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2"><circle cx="12" cy="12" r="10"/><line x1="2" y1="12" x2="22" y2="12"/><path d="M12 2a15.3 15.3 0 0 1 4 10 15.3 15.3 0 0 1-4 10 15.3 15.3 0 0 1-4-10 15.3 15.3 0 0 1 4-10Z"/></svg>; }
function EmailCenterIcon() { return <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"><path d="M4 4h16a2 2 0 0 1 2 2v12a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2V6a2 2 0 0 1 2-2Z"/><polyline points="22 6 12 13 2 6"/></svg>; }
function ReportsIcon()     { return <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"><path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/><polyline points="14 2 14 8 20 8"/><line x1="8" y1="18" x2="8" y2="14"/><line x1="12" y1="18" x2="12" y2="11"/><line x1="16" y1="18" x2="16" y2="16"/></svg>; }
function HelpIcon()        { return <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"><circle cx="12" cy="12" r="10"/><path d="M9.09 9a3 3 0 0 1 5.83 1c0 2-3 3-3 3"/><line x1="12" y1="17" x2="12.01" y2="17"/></svg>; }
// Receipt with a dollar sign (Lucide "receipt", ISC licence): an invoice reads as "what was actually billed", which is what
// this page now leads with. The old bare dollar glyph looked like a currency toggle.
function CostIcon()        { return <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"><path d="M4 2v20l2-1 2 1 2-1 2 1 2-1 2 1 2-1 2 1V2l-2 1-2-1-2 1-2-1-2 1-2-1-2 1Z"/><path d="M16 8h-6a2 2 0 1 0 0 4h4a2 2 0 1 1 0 4H8"/><path d="M12 17.5v-11"/></svg>; }
function RbacIcon()        { return <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2"><rect x="3" y="11" width="18" height="11" rx="2"/><path d="M7 11V7a5 5 0 0 1 10 0v4"/></svg>; }
