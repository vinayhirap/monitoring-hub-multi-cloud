"""On-prem network devices and service checks.

Two audiences:
  * the UI (session auth, hostagents.view / hostagents.manage, account-scoped) manages targets;
  * the site collector (the same Bearer token as a host agent, enrolled into an on-prem project) fetches its
    target list and reports readings.
Readings go into the ordinary resources / metrics / metric_history tables, so charts, thresholds, alerts and
notifications treat them like any other resource. SNMP credentials never reach this server.
"""
import ipaddress
import json
import logging
import math
import re
from datetime import datetime, timedelta
from typing import Optional
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict, Field
from starlette.concurrency import run_in_threadpool

from app.auth.authorization import get_accessible_account_ids
from app.auth.permissions import require_permission
from app.db import get_connection
from app.hostagents import settings
from app.hostagents.ingest import _authenticate, _bearer, _rate_limit, _read_capped

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/onprem", tags=["On-Prem"])

COLLECTOR_DIR_NAME = "collector"
MAX_TARGETS_PER_PROJECT = 500
MAX_PORTS = 128
HOSTNAME_RE = re.compile(r"^[A-Za-z0-9]([A-Za-z0-9._:-]{0,253}[A-Za-z0-9])?$")
RESOURCE_TYPE = {"snmp": "netdevice", "ping": "netcheck", "tcp": "netcheck", "http": "netcheck"}
DEVICE_METRICS = ("net_cpu_percent", "net_mem_used_percent", "net_uptime_seconds", "net_temp_c",
                  "net_fan_fault_pct", "net_psu_fault_pct", "net_sensor_fault_pct")
CHECK_METRICS = ("check_latency_ms", "check_packet_loss_pct", "check_cert_days_left")
PORT_METRICS = {"in_bps": "net_if_in_bps", "out_bps": "net_if_out_bps", "in_util_pct": "net_if_in_util_pct",
                "out_util_pct": "net_if_out_util_pct", "errors_per_min": "net_if_errors_per_min"}


def _require_enabled():
    if not settings.enabled():
        raise HTTPException(404, "Not Found")


# ── validation ───────────────────────────────────────────────────────────

class TargetBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    aws_account_id: int = Field(ge=1)
    kind: str = Field(pattern="^(snmp|ping|tcp|http)$")
    name: str = Field(min_length=1, max_length=100)
    address: str = Field(min_length=1, max_length=255)
    port: Optional[int] = Field(default=None, ge=1, le=65535)
    credential_profile: Optional[str] = Field(default=None, max_length=50, pattern=r"^[A-Za-z0-9_-]*$")
    enabled: bool = True
    parent_id: Optional[int] = Field(default=None, ge=1)


def clean_target(body: TargetBody) -> dict:
    """Normalised column values, or HTTP 400. Link-local addresses (cloud metadata) are refused."""
    name, address = body.name.strip(), body.address.strip()
    if not name:
        raise HTTPException(400, "Name is required")
    if body.kind == "http":
        parts = urlsplit(address)
        if parts.scheme not in ("http", "https") or not parts.hostname or parts.username or parts.password:
            raise HTTPException(400, "Enter a full http:// or https:// URL without a username or password")
        host = parts.hostname
    else:
        host = address
    if not HOSTNAME_RE.match(host):
        raise HTTPException(400, "Enter a hostname or IP address")
    if host.startswith("169.254.") or host.lower().startswith("fe80:"):
        raise HTTPException(400, "Link-local addresses are not allowed")
    if body.kind == "tcp" and not body.port:
        raise HTTPException(400, "A port is required for a TCP check")
    return {"kind": body.kind, "name": name, "address": address,
            "port": body.port if body.kind in ("tcp", "snmp") else None,
            "credential_profile": (body.credential_profile or "default") if body.kind == "snmp" else None,
            "enabled": 1 if body.enabled else 0}


def check_parent(cur, account_id, target_id, parent_id):
    """The parent must be in the same project and must not sit behind this device (no loops)."""
    if parent_id is None:
        return
    cur.execute("SELECT id, parent_id FROM onprem_targets WHERE aws_account_id = %s", (account_id,))
    parents = {r["id"]: r["parent_id"] for r in cur.fetchall()}
    if parent_id not in parents:
        raise HTTPException(400, "Choose a parent from the same project")
    seen, node = set(), parent_id
    while node is not None and node not in seen:
        if node == target_id:
            raise HTTPException(400, "That parent would create a loop")
        seen.add(node)
        node = parents.get(node)


def port_key(name: str) -> str:
    """'GigabitEthernet0/1' -> 'GigabitEthernet0-1'. Safe inside a metric name and short enough for it."""
    return re.sub(r"[^A-Za-z0-9.]+", "-", str(name)).strip("-")[-60:]


def _number(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    value = float(value)
    return value if math.isfinite(value) and 0 <= value < 1e16 else None


def cert_level(days_left):
    return 100.0 if days_left < 7 else 50.0 if days_left < 30 else 0.0


def derive_samples(kind: str, result: dict, previous_ports: list):
    """One collector result -> ({metric_name: value}, port table). Pure, so it is unit tested."""
    ok = bool(result.get("ok"))
    raw = result.get("metrics") if isinstance(result.get("metrics"), dict) else {}
    samples = {"net_unreachable_pct" if kind == "snmp" else "check_failed_pct": 0.0 if ok else 100.0}
    for name in (DEVICE_METRICS if kind == "snmp" else CHECK_METRICS):
        value = _number(raw.get(name))
        if value is not None:
            samples[name] = value
    if "check_cert_days_left" in samples:
        samples["check_cert_expiring"] = cert_level(samples["check_cert_days_left"])
    if kind != "snmp" or not ok:
        return samples, previous_ports

    seen_up = {p["name"]: p.get("seen_up", False) for p in previous_ports}
    ports = []
    for item in (result.get("ports") or [])[:MAX_PORTS]:
        if not isinstance(item, dict) or not port_key(item.get("name", "")):
            continue
        name, up = str(item["name"])[:100], bool(item.get("up"))
        row = {"name": name, "up": up, "seen_up": up or seen_up.get(name, False),
               "speed_mbps": _number(item.get("speed_mbps"))}
        key = port_key(name)
        # A port that has never been up (nothing plugged in) must not alert forever.
        if row["seen_up"]:
            samples[f"net_if_down_pct__{key}"] = 0.0 if up else 100.0
        for field, metric in PORT_METRICS.items():
            value = _number(item.get(field))
            if value is not None:
                row[field] = round(value, 2)
                samples[f"{metric}__{key}"] = value
        ports.append(row)
    # Remember ports missing from this reading (failed read, or shut on purpose) so "was up" is never forgotten.
    listed = {p["name"] for p in ports}
    ports += [{"name": p["name"], "seen_up": True, "hidden": True}
              for p in previous_ports if p.get("seen_up") and p["name"] not in listed][:MAX_PORTS]
    return samples, ports


def shut_series(result) -> list:
    """Metric names belonging to ports that were shut on purpose."""
    shut = result.get("shut")
    if not isinstance(shut, list):
        return []
    keys = [port_key(name) for name in shut[:512] if isinstance(name, str)]
    return [f"{metric}__{key}" for key in keys if key
            for metric in ("net_if_down_pct", *PORT_METRICS.values())]


def close_shut_ports(cur, account_id, resource_id, rid, names) -> list:
    """Drops the last readings of shut ports and resolves their open alerts. Returns the resolved alert ids."""
    if not names:
        return []
    marks = ",".join(["%s"] * len(names))
    cur.execute(f"DELETE FROM metrics WHERE resource_id = %s AND metric_name IN ({marks})", (rid, *names))
    cur.execute(f"DELETE FROM alert_pending WHERE aws_account_id = %s AND resource_id = %s "
                f"AND metric_name IN ({marks})", (account_id, resource_id, *names))
    cur.execute(f"SELECT id FROM alerts WHERE aws_account_id = %s AND resource_id = %s AND metric_name IN ({marks}) "
                f"AND status IN ('active', 'acknowledged')", (account_id, resource_id, *names))
    ids = [r["id"] for r in cur.fetchall()]
    if ids:
        cur.execute(f"UPDATE alerts SET status = 'resolved', resolved_at = UTC_TIMESTAMP(), "
                    f"resolution_reason = 'port_shut', resolved_by = 'system' "
                    f"WHERE id IN ({','.join(['%s'] * len(ids))})", tuple(ids))
    return ids


# ── UI routes ────────────────────────────────────────────────────────────

def _check_scope(user, account_id):
    accessible = get_accessible_account_ids(user)
    if accessible is not None and account_id not in accessible:
        raise HTTPException(403, "You do not have access to this project")


def _require_onprem_project(cur, account_id):
    cur.execute("SELECT 1 AS x FROM aws_accounts WHERE id = %s AND provider = 'onprem' AND status = 'active'",
                (account_id,))
    if not cur.fetchone():
        raise HTTPException(400, "Choose an active on-prem project")


def _run(work, commit=False):
    conn = get_connection()
    try:
        cur = conn.cursor(dictionary=True)
        try:
            out = work(cur)
            if commit:
                conn.commit()
            return out
        except Exception:
            conn.rollback()
            raise
        finally:
            cur.close()
    finally:
        conn.close()


def _public(row):
    row = dict(row)
    try:
        row["ports"] = [p for p in json.loads(row.pop("ports_json", None) or "[]") if not p.get("hidden")]
    except ValueError:
        row["ports"] = []
    try:
        row["neighbors"] = json.loads(row.pop("neighbors_json", None) or "[]")
    except ValueError:
        row["neighbors"] = []
    if row.get("last_checked_at"):
        row["last_checked_at"] = row["last_checked_at"].isoformat() + "Z"
    row.pop("created_at", None)
    row["resource_type"] = RESOURCE_TYPE[row["kind"]]
    row["resource_id"] = f"{row['resource_type']}:{row['id']}"
    return row


@router.get("/targets")
def list_targets(current_user: dict = Depends(require_permission("hostagents.view"))):
    _require_enabled()
    accessible = get_accessible_account_ids(current_user)

    def work(cur):
        cur.execute("SELECT t.*, a.account_name, a.default_region AS site FROM onprem_targets t "
                    "JOIN aws_accounts a ON a.id = t.aws_account_id AND a.status = 'active' "
                    "ORDER BY a.account_name, t.name")
        return [_public(r) for r in cur.fetchall() if accessible is None or r["aws_account_id"] in accessible]
    return _run(work)


@router.get("/events")
def list_events(current_user: dict = Depends(require_permission("hostagents.view"))):
    _require_enabled()
    accessible = get_accessible_account_ids(current_user)

    def work(cur):
        where, params = "", []
        if accessible is not None:
            if not accessible:
                return []
            where = f"WHERE e.aws_account_id IN ({','.join(['%s'] * len(accessible))}) "
            params = list(accessible)
        cur.execute("SELECT e.id, e.aws_account_id, t.name, e.received_at, e.source, e.severity, e.message "
                    "FROM onprem_events e JOIN onprem_targets t ON t.id = e.target_id " + where +
                    "ORDER BY e.id DESC LIMIT 100", tuple(params))
        return [dict(r, received_at=r["received_at"].isoformat() + "Z") for r in cur.fetchall()]
    return _run(work)


@router.get("/flows")
def list_flows(current_user: dict = Depends(require_permission("hostagents.view"))):
    """The busiest conversations of the last hour."""
    _require_enabled()
    accessible = get_accessible_account_ids(current_user)

    def work(cur):
        where, params = "", []
        if accessible is not None:
            if not accessible:
                return []
            where = f"AND f.aws_account_id IN ({','.join(['%s'] * len(accessible))}) "
            params = list(accessible)
        cur.execute("SELECT f.aws_account_id, t.name, f.src, f.dst, f.protocol, f.port, SUM(f.bytes) AS bytes "
                    "FROM onprem_flows f JOIN onprem_targets t ON t.id = f.target_id "
                    "WHERE f.received_at >= UTC_TIMESTAMP() - INTERVAL 1 HOUR " + where +
                    "GROUP BY f.aws_account_id, t.id, t.name, f.src, f.dst, f.protocol, f.port "
                    "ORDER BY bytes DESC LIMIT 20", tuple(params))
        return [dict(r, bytes=int(r["bytes"])) for r in cur.fetchall()]
    return _run(work)


class ParentBody(BaseModel):
    parent_id: Optional[int] = Field(default=None, ge=1)


@router.get("/hosts")
def list_hosts(current_user: dict = Depends(require_permission("hostagents.view"))):
    """Host Agent servers of on-prem projects (collectors excluded), with the device each sits behind."""
    _require_enabled()
    accessible = get_accessible_account_ids(current_user)

    def work(cur):
        cur.execute("SELECT h.id, h.aws_account_id, h.hostname, h.onprem_parent_id AS parent_id, a.account_name "
                    "FROM host_agents h JOIN aws_accounts a ON a.id = h.aws_account_id AND a.provider = 'onprem' "
                    "AND a.status = 'active' WHERE h.status = 'active' AND h.hostname NOT LIKE 'collector-%' "
                    "ORDER BY a.account_name, h.hostname")
        return [r for r in cur.fetchall() if accessible is None or r["aws_account_id"] in accessible]
    return _run(work)


@router.put("/hosts/{host_id}/parent")
def set_host_parent(host_id: int, body: ParentBody,
                    current_user: dict = Depends(require_permission("hostagents.manage"))):
    _require_enabled()

    def work(cur):
        cur.execute("SELECT h.aws_account_id FROM host_agents h JOIN aws_accounts a ON a.id = h.aws_account_id "
                    "AND a.provider = 'onprem' WHERE h.id = %s", (host_id,))
        host = cur.fetchone()
        if not host:
            raise HTTPException(404, "Not found")
        _check_scope(current_user, host["aws_account_id"])
        check_parent(cur, host["aws_account_id"], None, body.parent_id)
        cur.execute("UPDATE host_agents SET onprem_parent_id = %s WHERE id = %s", (body.parent_id, host_id))
        return {"status": "saved"}
    return _run(work, commit=True)


def _register_alerting(account_id, resource_type):
    """Selects the default metrics and creates their thresholds. Additive: never re-enables what a user turned off."""
    try:
        from app.api.metric_catalog import enable_metrics_for_services
        enable_metrics_for_services(account_id, {resource_type}, provider="onprem", source="discovered")
    except Exception as e:
        logger.warning("on-prem alert defaults failed [account %s, %s]: %s", account_id, resource_type, e)


@router.post("/targets")
def create_target(body: TargetBody, current_user: dict = Depends(require_permission("hostagents.manage"))):
    _require_enabled()
    _check_scope(current_user, body.aws_account_id)
    row = clean_target(body)

    def work(cur):
        _require_onprem_project(cur, body.aws_account_id)
        cur.execute("SELECT COUNT(*) AS n FROM onprem_targets WHERE aws_account_id = %s", (body.aws_account_id,))
        if cur.fetchone()["n"] >= MAX_TARGETS_PER_PROJECT:
            raise HTTPException(400, f"A project can hold {MAX_TARGETS_PER_PROJECT} devices and checks")
        cur.execute("SELECT 1 AS x FROM onprem_targets WHERE aws_account_id = %s AND name = %s",
                    (body.aws_account_id, row["name"]))
        if cur.fetchone():
            raise HTTPException(409, "That name is already used in this project")
        check_parent(cur, body.aws_account_id, None, body.parent_id)
        cur.execute("INSERT INTO onprem_targets (aws_account_id, kind, name, address, port, credential_profile, "
                    "enabled, parent_id) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)", (body.aws_account_id, row["kind"],
                    row["name"], row["address"], row["port"], row["credential_profile"], row["enabled"],
                    body.parent_id))
        return {"id": cur.lastrowid}
    out = _run(work, commit=True)
    _register_alerting(body.aws_account_id, RESOURCE_TYPE[row["kind"]])
    return out


def remove_resource(cur, account_id, resource_type, resource_id):
    cur.execute("SELECT id FROM resources WHERE aws_account_id = %s AND resource_type = %s AND resource_id = %s",
                (account_id, resource_type, resource_id))
    found = cur.fetchone()
    if not found:
        return
    rid = found["id"]
    # alerts.resource_id is the external text id; metrics / metric_history use the numeric resources.id
    cur.execute("UPDATE alerts SET status = 'resolved', resolved_at = UTC_TIMESTAMP(), "
                "resolution_reason = 'target_removed' "
                "WHERE aws_account_id = %s AND resource_id = %s AND status <> 'resolved'", (account_id, resource_id))
    cur.execute("DELETE FROM metrics WHERE resource_id = %s", (rid,))
    cur.execute("DELETE FROM metric_history WHERE resource_id = %s", (rid,))
    cur.execute("DELETE FROM resources WHERE id = %s", (rid,))


@router.put("/targets/{target_id}")
def update_target(target_id: int, body: TargetBody,
                  current_user: dict = Depends(require_permission("hostagents.manage"))):
    _require_enabled()
    _check_scope(current_user, body.aws_account_id)
    row = clean_target(body)

    def work(cur):
        cur.execute("SELECT aws_account_id, kind FROM onprem_targets WHERE id = %s", (target_id,))
        old = cur.fetchone()
        if not old or old["aws_account_id"] != body.aws_account_id:
            raise HTTPException(404, "Not found")
        if old["kind"] != row["kind"]:
            raise HTTPException(400, "The type cannot change. Delete it and add a new one.")
        cur.execute("SELECT 1 AS x FROM onprem_targets WHERE aws_account_id = %s AND name = %s AND id <> %s",
                    (body.aws_account_id, row["name"], target_id))
        if cur.fetchone():
            raise HTTPException(409, "That name is already used in this project")
        check_parent(cur, body.aws_account_id, target_id, body.parent_id)
        cur.execute("UPDATE onprem_targets SET name = %s, address = %s, port = %s, credential_profile = %s, "
                    "enabled = %s, parent_id = %s WHERE id = %s", (row["name"], row["address"], row["port"],
                    row["credential_profile"], row["enabled"], body.parent_id, target_id))
        if not row["enabled"]:
            kind = RESOURCE_TYPE[row["kind"]]
            remove_resource(cur, body.aws_account_id, kind, f"{kind}:{target_id}")
        return {"id": target_id}
    return _run(work, commit=True)


@router.delete("/targets/{target_id}")
def delete_target(target_id: int, current_user: dict = Depends(require_permission("hostagents.manage"))):
    _require_enabled()

    def work(cur):
        cur.execute("SELECT aws_account_id, kind FROM onprem_targets WHERE id = %s", (target_id,))
        old = cur.fetchone()
        if not old:
            raise HTTPException(404, "Not found")
        _check_scope(current_user, old["aws_account_id"])
        kind = RESOURCE_TYPE[old["kind"]]
        remove_resource(cur, old["aws_account_id"], kind, f"{kind}:{target_id}")
        cur.execute("UPDATE onprem_targets SET parent_id = NULL WHERE parent_id = %s", (target_id,))
        cur.execute("DELETE FROM onprem_events WHERE target_id = %s", (target_id,))
        cur.execute("DELETE FROM onprem_flows WHERE target_id = %s", (target_id,))
        cur.execute("UPDATE host_agents SET onprem_parent_id = NULL WHERE onprem_parent_id = %s", (target_id,))
        cur.execute("DELETE FROM onprem_targets WHERE id = %s", (target_id,))
        return {"status": "deleted"}
    return _run(work, commit=True)


# ── collector routes ─────────────────────────────────────────────────────

async def _collector(request: Request) -> dict:
    _require_enabled()
    agent = await run_in_threadpool(_authenticate, _bearer(request))
    if not agent:
        raise HTTPException(401, "invalid or missing agent token")
    if agent.get("provider") != "onprem":
        raise HTTPException(403, "this token does not belong to an on-prem project")
    await run_in_threadpool(_rate_limit, agent["host_agent_id"])
    return agent


@router.get("/collector/targets")
async def collector_targets(request: Request):
    agent = await _collector(request)

    def work(cur):
        cur.execute("SELECT id, kind, address, port, credential_profile FROM onprem_targets "
                    "WHERE aws_account_id = %s AND enabled = 1 ORDER BY id", (agent["aws_account_id"],))
        rows = cur.fetchall()
        version = request.query_params.get("version", "")
        if re.fullmatch(r"[0-9][0-9.]{0,20}", version):          # an upgraded file reports its new version
            cur.execute("UPDATE host_agents SET agent_version = %s WHERE id = %s", (version, agent["host_agent_id"]))
        scans = claim_scan(cur, agent)
        _touch(cur, agent)
        return {"targets": rows, "scans": scans}
    return await run_in_threadpool(_run, work, True)


# ── subnet scans: asked for on the page, run by the project's collector ──

def claim_scan(cur, agent) -> list:
    """Hands the oldest waiting scan to this collector, once."""
    cur.execute("SELECT id, cidr FROM onprem_scans WHERE aws_account_id = %s AND status = 'pending' "
                "ORDER BY id LIMIT 1 FOR UPDATE", (agent["aws_account_id"],))
    job = cur.fetchone()
    if not job:
        return []
    cur.execute("UPDATE onprem_scans SET status = 'running', host_agent_id = %s WHERE id = %s",
                (agent["host_agent_id"], job["id"]))
    return [{"id": job["id"], "cidr": job["cidr"]}]


def clean_subnet(text: str) -> str:
    """A private IPv4 subnet of at most 1024 addresses. The collector checks its own allowed list too."""
    try:
        network = ipaddress.ip_network(str(text).strip(), strict=False)
    except ValueError:
        raise HTTPException(400, "Enter a subnet like 10.20.1.0/24")
    if network.version != 4 or not network.is_private or network.is_link_local or network.num_addresses > 1024:
        raise HTTPException(400, "Use a private IPv4 subnet of /22 or smaller")
    return str(network)


def clean_found(raw) -> list:
    out = []
    for item in (raw if isinstance(raw, list) else [])[:1024]:
        try:
            out.append({"address": str(ipaddress.ip_address(item["address"])), "name": str(item.get("name") or "")[:100]})
        except (KeyError, TypeError, ValueError):
            continue
    return out


@router.post("/collector/scan-result")
async def collector_scan_result(request: Request):
    agent = await _collector(request)
    try:
        body = json.loads(await _read_capped(request))
        scan_id = int(body["id"])
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(400, "body must be JSON with the scan id")
    error = str(body.get("error") or "")[:250] or None

    def work(cur):
        cur.execute("UPDATE onprem_scans SET status = %s, error = %s, found_json = %s, finished_at = UTC_TIMESTAMP() "
                    "WHERE id = %s AND aws_account_id = %s AND host_agent_id = %s AND status = 'running'",
                    ("failed" if error else "done", error, json.dumps(clean_found(body.get("found"))), scan_id,
                     agent["aws_account_id"], agent["host_agent_id"]))
        return {"status": "saved"}
    return await run_in_threadpool(_run, work, True)


class ScanBody(BaseModel):
    aws_account_id: int = Field(ge=1)
    cidr: str = Field(min_length=7, max_length=18)


@router.post("/scans")
def request_scan(body: ScanBody, current_user: dict = Depends(require_permission("hostagents.manage"))):
    _require_enabled()
    _check_scope(current_user, body.aws_account_id)
    cidr = clean_subnet(body.cidr)

    def work(cur):
        cur.execute("SELECT id FROM aws_accounts WHERE id = %s AND provider = 'onprem' AND status = 'active'",
                    (body.aws_account_id,))
        if not cur.fetchone():
            raise HTTPException(404, "Not found")
        cur.execute("SELECT id FROM onprem_scans WHERE aws_account_id = %s AND status IN ('pending','running') "
                    "AND requested_at >= UTC_TIMESTAMP() - INTERVAL 10 MINUTE", (body.aws_account_id,))
        if cur.fetchone():
            raise HTTPException(409, "A scan is already running for this project")
        cur.execute("DELETE FROM onprem_scans WHERE aws_account_id = %s", (body.aws_account_id,))
        cur.execute("INSERT INTO onprem_scans (aws_account_id, cidr, status, requested_at) "
                    "VALUES (%s, %s, 'pending', UTC_TIMESTAMP())", (body.aws_account_id, cidr))
        return {"status": "queued"}
    return _run(work, commit=True)


@router.get("/scans")
def list_scans(current_user: dict = Depends(require_permission("hostagents.view"))):
    _require_enabled()
    accessible = get_accessible_account_ids(current_user)

    def work(cur):
        cur.execute("SELECT id, aws_account_id, cidr, status, error, found_json, "
                    "requested_at < UTC_TIMESTAMP() - INTERVAL 10 MINUTE AS expired FROM onprem_scans ORDER BY id")
        out = []
        for row in cur.fetchall():
            if accessible is not None and row["aws_account_id"] not in accessible:
                continue
            if row.pop("expired") and row["status"] in ("pending", "running"):
                row.update(status="failed", error="No collector answered. Check that it is running and up to date.")
            try:
                row["found"] = json.loads(row.pop("found_json", None) or "[]")
            except ValueError:
                row["found"] = []
            out.append(row)
        return out
    return _run(work)


COLLECTOR_SILENT_SECONDS = 180


def current_collector_version() -> str:
    """The version this server hands out."""
    import pathlib
    source = pathlib.Path(__file__).resolve().parents[2] / COLLECTOR_DIR_NAME / "cloudops_collector.py"
    try:
        found = re.search(r'^VERSION = "([^"]+)"', source.read_text(), re.M)
    except OSError:
        return ""
    return found.group(1) if found else ""


@router.get("/collectors")
def list_collectors(current_user: dict = Depends(require_permission("hostagents.view"))):
    """Is each site's collector reporting, and is it up to date?"""
    _require_enabled()
    accessible = get_accessible_account_ids(current_user)
    latest = current_collector_version()

    def work(cur):
        cur.execute("SELECT h.aws_account_id, h.hostname, h.agent_version AS version, "
                    "TIMESTAMPDIFF(SECOND, COALESCE(h.last_seen_at, h.enrolled_at), UTC_TIMESTAMP()) AS age_seconds "
                    "FROM host_agents h JOIN aws_accounts a ON a.id = h.aws_account_id AND a.provider = 'onprem' "
                    "WHERE h.status = 'active' AND h.hostname LIKE 'collector-%' ORDER BY age_seconds")
        return [dict(r, silent=r["age_seconds"] > COLLECTOR_SILENT_SECONDS,
                     outdated=bool(latest and r["version"] != latest), latest=latest)
                for r in cur.fetchall() if accessible is None or r["aws_account_id"] in accessible]
    return _run(work)


def _touch(cur, agent):
    cur.execute("UPDATE host_agents SET last_seen_at = UTC_TIMESTAMP() WHERE id = %s AND status = 'active'",
                (agent["host_agent_id"],))
    cur.execute("UPDATE aws_accounts SET last_synced_at = NOW() WHERE id = %s", (agent["aws_account_id"],))


def clean_neighbors(result):
    """JSON to store, or None to keep the last answer. The text comes from the devices: cut it to size."""
    raw = result.get("neighbors")
    if not isinstance(raw, list):
        return None
    out = [{k: str(n.get(k) or "")[:100] for k in ("name", "port", "remote_port", "address")}
           for n in raw[:64] if isinstance(n, dict) and n.get("name")]
    while len(json.dumps(out)) > 60000:            # TEXT column
        out.pop()
    return json.dumps(out)


def store_events(cur, account_id, target_id, result, now):
    """Keeps 7 days per device. The text comes from devices: check every field."""
    raw = result.get("events")
    if not isinstance(raw, list):
        return
    rows = [(account_id, target_id, now, e["source"], e["severity"], str(e.get("message") or "")[:500])
            for e in raw[:20] if isinstance(e, dict) and e.get("source") in ("syslog", "trap", "config")
            and isinstance(e.get("severity"), int) and 0 <= e["severity"] <= 7]
    if not rows:
        return
    cur.executemany("INSERT INTO onprem_events (aws_account_id, target_id, received_at, source, severity, message) "
                    "VALUES (%s, %s, %s, %s, %s, %s)", rows)
    cur.execute("DELETE FROM onprem_events WHERE target_id = %s AND received_at < UTC_TIMESTAMP() - INTERVAL 7 DAY",
                (target_id,))


LIVE_SECONDS, BACKFILL_SECONDS = 180, 86400
LOG_ERROR_WINDOW_MINUTES = 15
CONFIG_CHANGE_WINDOW_MINUTES = 30


def reading_age(result) -> int:
    """Seconds since the collector took this reading (it computes this on its own clock). 0 = just now."""
    age = result.get("age")
    return int(age) if isinstance(age, (int, float)) and not isinstance(age, bool) and 0 < age < 10**9 else 0


def log_error_samples(cur, target_id) -> dict:
    """Error messages from the device in the last few minutes, so they can raise an alert. Empty for a
    device that has never sent anything."""
    cur.execute("SELECT COUNT(*) AS total, SUM(severity <= 3 AND received_at >= UTC_TIMESTAMP() - INTERVAL %s MINUTE) "
                "AS errors, SUM(source = 'config' AND message LIKE %s AND received_at >= UTC_TIMESTAMP() - "
                "INTERVAL %s MINUTE) AS changes FROM onprem_events WHERE target_id = %s",
                (LOG_ERROR_WINDOW_MINUTES, "Configuration changed%", CONFIG_CHANGE_WINDOW_MINUTES, target_id))
    row = cur.fetchone() or {}
    if not row.get("total"):
        return {}
    return {"net_log_errors": int(row.get("errors") or 0), "net_config_changed": int(row.get("changes") or 0)}


def store_flows(cur, account_id, target_id, result, now):
    """Top conversations from NetFlow / IPFIX, kept for a day."""
    raw = result.get("flows")
    if not isinstance(raw, list):
        return
    rows = []
    for item in raw[:20]:
        try:
            src, dst, proto, port, octets = item
            rows.append((account_id, target_id, now, str(ipaddress.ip_address(src)), str(ipaddress.ip_address(dst)),
                         max(0, min(255, int(proto))), max(0, min(65535, int(port))),
                         max(0, min(10**15, int(octets)))))
        except (TypeError, ValueError, OverflowError):
            continue
    if not rows:
        return
    cur.executemany("INSERT INTO onprem_flows (aws_account_id, target_id, received_at, src, dst, protocol, port, bytes) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s)", rows)
    cur.execute("DELETE FROM onprem_flows WHERE target_id = %s AND received_at < UTC_TIMESTAMP() - INTERVAL 1 DAY",
                (target_id,))


def store_history(cur, account_id, target, result, taken):
    """A late reading, kept while the hub was unreachable: it fills the charts but never changes the current
    state or raises alerts."""
    try:
        previous = json.loads(target.get("ports_json") or "[]")
    except ValueError:
        previous = []
    samples, _ = derive_samples(target["kind"], result, previous)
    kind = RESOURCE_TYPE[target["kind"]]
    cur.execute("SELECT id FROM resources WHERE aws_account_id = %s AND resource_type = %s AND resource_id = %s",
                (account_id, kind, f"{kind}:{target['id']}"))
    found = cur.fetchone()
    if found:
        cur.executemany("INSERT IGNORE INTO metric_history (resource_id, metric_name, metric_value, metric_timestamp) "
                        "VALUES (%s, %s, %s, %s)",
                        [(found["id"], name, round(value, 4), taken) for name, value in sorted(samples.items())])


def store_result(cur, account_id, target, result, now, resolved=None):
    """Returns (resource_type, series names) so the caller can register per-port thresholds after commit."""
    try:
        previous = json.loads(target.get("ports_json") or "[]")
    except ValueError:
        previous = []
    samples, ports = derive_samples(target["kind"], result, previous)
    samples.update(log_error_samples(cur, target["id"]))
    kind = RESOURCE_TYPE[target["kind"]]
    resource_id = f"{kind}:{target['id']}"
    cur.execute("INSERT INTO resources (aws_account_id, resource_type, resource_id, name, tags, instance_state, "
                "last_seen_at) VALUES (%s, %s, %s, %s, %s, %s, NOW()) ON DUPLICATE KEY UPDATE name = VALUES(name), "
                "tags = VALUES(tags), instance_state = VALUES(instance_state), last_seen_at = NOW()",
                (account_id, kind, resource_id, target["name"],
                 json.dumps({"_address": target["address"], "_check": target["kind"]}),
                 "up" if result.get("ok") else "down"))
    cur.execute("SELECT id FROM resources WHERE aws_account_id = %s AND resource_type = %s AND resource_id = %s",
                (account_id, kind, resource_id))
    rid = cur.fetchone()["id"]
    rows = [(rid, name, round(value, 4), now) for name, value in sorted(samples.items())]
    cur.executemany("INSERT INTO metrics (resource_id, metric_name, metric_value, metric_timestamp) "
                    "VALUES (%s, %s, %s, %s) ON DUPLICATE KEY UPDATE metric_value = VALUES(metric_value), "
                    "metric_timestamp = VALUES(metric_timestamp)", rows)
    cur.executemany("INSERT INTO metric_history (resource_id, metric_name, metric_value, metric_timestamp) "
                    "VALUES (%s, %s, %s, %s) ON DUPLICATE KEY UPDATE metric_value = VALUES(metric_value)", rows)
    if target["kind"] == "snmp" and result.get("ok"):
        ids = close_shut_ports(cur, account_id, resource_id, rid, shut_series(result))
        if resolved is not None:
            resolved.extend(ids)
    info = result.get("info")
    cur.execute("UPDATE onprem_targets SET last_ok = %s, last_error = %s, last_checked_at = %s, "
                "info = COALESCE(%s, info), ports_json = %s, neighbors_json = COALESCE(%s, neighbors_json) "
                "WHERE id = %s",
                (1 if result.get("ok") else 0, str(result.get("error") or "")[:255] or None, now,
                 str(info)[:255] if info else None, json.dumps(ports), clean_neighbors(result), target["id"]))
    return kind, list(samples)


@router.post("/collector/report")
async def collector_report(request: Request):
    agent = await _collector(request)
    try:
        body = json.loads(await _read_capped(request))
        results = body["results"]
        assert isinstance(results, list) and len(results) <= MAX_TARGETS_PER_PROJECT
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(400, "body must be JSON with a 'results' list")
    return await run_in_threadpool(process_report, agent, results)


def process_report(agent, results):
    account_id, now = agent["aws_account_id"], datetime.utcnow().replace(microsecond=0)
    series, resolved = {}, []

    def work(cur):
        cur.execute("SELECT * FROM onprem_targets WHERE aws_account_id = %s AND enabled = 1", (account_id,))
        targets = {t["id"]: t for t in cur.fetchall()}
        accepted = 0
        for result in results:
            target = targets.get(result.get("id")) if isinstance(result, dict) else None
            if not target:                       # another project's id, or deleted since the collector asked
                continue
            age = reading_age(result)
            if age > BACKFILL_SECONDS:
                continue
            taken = now - timedelta(seconds=age)
            store_events(cur, account_id, target["id"], result, taken)      # before the error count below
            store_flows(cur, account_id, target["id"], result, taken)
            if age > LIVE_SECONDS:
                store_history(cur, account_id, target, result, taken)
            else:
                kind, names = store_result(cur, account_id, target, result, now, resolved)
                series.setdefault(kind, set()).update(names)
            accepted += 1
        _touch(cur, agent)
        return accepted
    accepted = _run(work, commit=True)

    from app.hostagents.catalog import ensure_host_metrics_registered
    for kind, names in series.items():
        ensure_host_metrics_registered(account_id, kind, sorted(names))
    _announce_resolved(account_id, resolved)
    return {"accepted": accepted}


def _announce_resolved(account_id, alert_ids):
    """After commit: refresh caches and open screens. Never fails the report."""
    if not alert_ids:
        return
    try:
        from app.collector import alert_evaluator as ev
        ev.invalidate_accounts_cache()
        ev._invalidate_cache()
        for alert_id in alert_ids:
            ev.publish_alert_resolved(alert_id=alert_id, account_id=account_id)
    except Exception as e:
        logger.warning("on-prem resolved-alert refresh failed [account %s]: %s", account_id, e)


# ── collector download (no secrets in these files) ───────────────────────

@router.get("/collector/{filename}")
def download(filename: str):
    _require_enabled()
    if filename not in ("cloudops_collector.py", "install.sh"):
        raise HTTPException(404, "Not Found")
    import pathlib
    path = pathlib.Path(__file__).resolve().parents[2] / COLLECTOR_DIR_NAME / filename
    return FileResponse(path, media_type="text/plain", filename=filename)
