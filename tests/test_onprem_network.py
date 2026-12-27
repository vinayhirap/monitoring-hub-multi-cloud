"""Network devices and service checks: validation, sample derivation and the collector's parsers."""
import importlib.util
import pathlib

import pytest
from fastapi import HTTPException

from tests.conftest import install_stub, load_module
from app.threshold_defaults import DEFAULT_THRESHOLDS

ROOT = pathlib.Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("collector", ROOT / "collector" / "cloudops_collector.py")
collector = importlib.util.module_from_spec(spec)
spec.loader.exec_module(collector)


@pytest.fixture
def onprem():
    install_stub("app.auth.authorization", get_accessible_account_ids=lambda user: None)
    install_stub("app.auth.permissions", require_permission=lambda perm: (lambda: None))
    install_stub("app.db", get_connection=lambda: None)
    install_stub("app.hostagents.settings", enabled=lambda: True)
    install_stub("app.hostagents.ingest", _authenticate=None, _bearer=None, _rate_limit=None, _read_capped=None)
    return load_module("app/api/onprem.py")


def body(onprem, **kw):
    return onprem.TargetBody(**{"aws_account_id": 1, "kind": "ping", "name": "x", "address": "10.0.0.1", **kw})


@pytest.mark.parametrize("kw", [{"address": "169.254.169.254"}, {"address": "-oProxy"}, {"address": "a b"},
                                {"kind": "tcp"}, {"kind": "http", "address": "file:///etc/passwd"},
                                {"kind": "http", "address": "http://u:p@host/"}])
def test_bad_targets_are_refused(onprem, kw):
    with pytest.raises(HTTPException):
        onprem.clean_target(body(onprem, **kw))


def test_port_down_alerts_only_for_ports_that_were_up(onprem):
    never = {"ok": True, "ports": [{"name": "Gi0/1", "up": False}]}
    samples, ports = onprem.derive_samples("snmp", never, [])
    assert "net_if_down_pct__Gi0-1" not in samples
    _, ports = onprem.derive_samples("snmp", {"ok": True, "ports": [{"name": "Gi0/1", "up": True}]}, ports)
    samples, _ = onprem.derive_samples("snmp", never, ports)
    assert samples["net_if_down_pct__Gi0-1"] == 100.0


def test_unreachable_device_keeps_its_port_table_and_bad_numbers_are_dropped(onprem):
    previous = [{"name": "Gi0/1", "seen_up": True}]
    samples, ports = onprem.derive_samples("snmp", {"ok": False, "metrics": {"net_cpu_percent": float("nan")}}, previous)
    assert samples == {"net_unreachable_pct": 100.0} and ports == previous


def test_certificate_levels_and_thresholds_exist(onprem):
    assert [onprem.cert_level(d) for d in (90, 20, 3)] == [0.0, 50.0, 100.0]
    sql = (ROOT / "db/migrations/144_onprem_network_monitoring.sql").read_text()
    for name in ("net_unreachable_pct", "net_if_down_pct", "check_failed_pct", "check_cert_expiring"):
        assert name in DEFAULT_THRESHOLDS and f"'{name}'" in sql


def test_collector_rates_skip_counter_resets():
    out = collector.port_rates((0, 1000, 5000, 2), (60, 751000, 10, 8), 1)
    assert out == {"in_bps": 100000.0, "in_util_pct": 10.0, "errors_per_min": 6.0}


def test_collector_parsers():
    text = "4 packets transmitted, 4 received, 0% packet loss\nrtt min/avg/max/mdev = 0.1/0.25/0.3/0.0 ms"
    assert collector.parse_ping(text) == (0.0, 0.25)
    assert collector.parse_walk('.1.2.1 "Gi0/1"\n.9.9 x', "1.2") == {"1": "Gi0/1"}
    conf = collector.snmp_conf({"username": "u", "auth_password": "a b", "priv_password": "c"})
    assert 'defAuthPassphrase "a b"' in conf
    with pytest.raises(collector.SnmpError):
        collector.snmp_conf({"username": 'u"\ndefCommunity public'})


def test_reports_are_split_below_the_hub_body_limit():
    results = [{"id": i, "ports": ["x" * 1000] * 10} for i in range(100)]
    parts = list(collector.batches(results))
    assert len(parts) > 1 and sum(len(p) for p in parts) == 100
    assert all(len(__import__("json").dumps({"results": p})) < 262144 for p in parts)


def test_charts_show_plain_names_and_the_real_interval():
    from app.metric_display import display_spec, polling_info
    assert display_spec("onprem", "netdevice", "net_if_in_bps__ens5", "Bits/Second")["title"] == "Traffic in · ens5"
    assert display_spec("onprem", "netcheck", "check_failed_pct")["title"] == "Check failed"
    assert polling_info("onprem", "netcheck", "check_failed_pct", "check_failed_pct")["interval_seconds"] == 60


UP = {"name": "Gi0/1", "up": True}
DOWN = {"name": "Gi0/1", "up": False}


@pytest.mark.parametrize("gap", [{"ok": True}, {"ok": True, "ports": []}, {"ok": True, "shut": ["Gi0/1"]}])
def test_a_port_that_was_up_is_remembered_across_a_gap(onprem, gap):
    _, ports = onprem.derive_samples("snmp", {"ok": True, "ports": [UP]}, [])
    for _ in range(2):
        _, ports = onprem.derive_samples("snmp", gap, ports)
    samples, _ = onprem.derive_samples("snmp", {"ok": True, "ports": [DOWN]}, ports)
    assert samples["net_if_down_pct__Gi0-1"] == 100.0
    assert onprem._public({"id": 1, "kind": "snmp", "ports_json": __import__("json").dumps(ports)})["ports"] == []


class _Cursor:
    def __init__(self):
        self.sql = []

    def execute(self, sql, params=()):
        assert sql.count("%s") == len(params)
        self.sql.append(sql)

    def fetchall(self):
        return [{"id": 7}]


def test_shut_ports_close_only_their_own_alerts(onprem):
    names = onprem.shut_series({"shut": ["Gi0/1"]})
    assert "net_if_down_pct__Gi0-1" in names and all(n.endswith("__Gi0-1") for n in names)
    cur = _Cursor()
    assert onprem.close_shut_ports(cur, 1, "netdevice:3", 9, names) == [7]
    assert "port_shut" in cur.sql[-1]
    assert onprem.close_shut_ports(_Cursor(), 1, "netdevice:3", 9, []) == []


class _FakeSnmp:
    tables = {}

    def __init__(self, *args):
        pass

    def get(self, oid):
        return "100"

    def read(self, oid):
        return self.tables.get(oid, {})

    def walk(self, oid):
        return self.read(oid) or {}

    def close(self):
        pass


def test_collector_reports_shut_ports_and_skips_an_unreadable_port_list(monkeypatch):
    monkeypatch.setattr(collector, "Snmp", _FakeSnmp)
    target = {"id": 1, "address": "10.0.0.1"}
    _FakeSnmp.tables = {collector.OID_IF_NAME: {"1": "Gi0/1", "2": "Gi0/2"},
                        collector.OID_IF_ADMIN: {"1": "1", "2": "2"}, collector.OID_IF_OPER: {"1": "1", "2": "2"}}
    result = collector.poll_snmp(target, {})
    assert [p["name"] for p in result["ports"]] == ["Gi0/1"] and result["shut"] == ["Gi0/2"]
    _FakeSnmp.tables[collector.OID_IF_OPER] = None          # read failed: must not report every port as down
    assert "ports" not in collector.poll_snmp(target, {})


def test_snmp_login_stays_inside_allowed_networks():
    assert collector.allowed_address("10.20.0.1", ["10.20.0.0/16"]) == "10.20.0.1"
    for address, nets in (("203.0.113.9", collector.DEFAULT_ALLOWED_NETWORKS), ("10.30.0.1", ["10.20.0.0/16"]),
                          ("10.20.0.1", []), ("10.20.0.1", ["rubbish"])):
        with pytest.raises(collector.SnmpError):
            collector.allowed_address(address, nets)
    result = collector.run_target({"id": 1, "kind": "snmp", "address": "203.0.113.9"}, {"profiles": {"default": {"username": "u"}}})
    assert result["ok"] is False and "allowed_networks" in result["error"]


def _target(i, parent=None, ok=1, enabled=1):
    return {"id": i, "aws_account_id": 1, "parent_id": parent, "kind": "snmp" if i == 1 else "ping",
            "name": f"d{i}", "enabled": enabled, "last_ok": ok}


@pytest.fixture
def maintenance():
    install_stub("app.db", get_connection=lambda: None)
    return load_module("app/collector/maintenance.py")


def test_everything_behind_a_down_parent_is_silenced(maintenance):
    out = maintenance.parent_silenced([_target(1, ok=0), _target(2, 1), _target(3, 2), _target(4)])
    assert set(out) == {(1, "netcheck:2"), (1, "netcheck:3")}
    assert out[(1, "netcheck:3")] == "Parent device down: d1"


def test_a_paused_or_healthy_parent_and_a_loop_silence_nothing(maintenance):
    assert maintenance.parent_silenced([_target(1, ok=0, enabled=0), _target(2, 1)]) == {}
    assert maintenance.parent_silenced([_target(1), _target(2, 1)]) == {}
    assert maintenance.parent_silenced([_target(1, 2), _target(2, 1)]) == {}


def test_parent_loops_and_strangers_are_refused(onprem):
    class Cur(_Cursor):
        def fetchall(self):
            return [{"id": 1, "parent_id": None}, {"id": 2, "parent_id": 1}]
    onprem.check_parent(Cur(), 1, 2, 1)
    for target_id, parent_id in ((1, 2), (1, 1), (2, 99)):
        with pytest.raises(HTTPException):
            onprem.check_parent(Cur(), 1, target_id, parent_id)


@pytest.mark.parametrize("reason,resolved", [("Parent device down: d1", True),
                                             ("Already open when parent went down: d1", False)])
def test_recovery_resolves_only_alerts_nobody_was_told_about(maintenance, monkeypatch, reason, resolved):
    class Cur(_Cursor):
        rowcount = 1

        def fetchall(self):
            if "FROM alerts" in self.sql[-1]:
                return [{"id": 7, "aws_account_id": 1, "resource_id": "netcheck:2", "silenced_reason": reason}]
            return []

        def close(self):
            pass

    cur = Cur()
    conn = type("Conn", (), {"cursor": lambda self, **kw: cur, "commit": lambda self: None,
                             "close": lambda self: None, "rollback": lambda self: None})()
    monkeypatch.setattr(maintenance, "get_connection", lambda: conn)
    maintenance.sync_maintenance_silencing()
    assert any("parent_recovered" in s for s in cur.sql) is resolved
    assert any("silenced = 0, silenced_reason = NULL" in s for s in cur.sql) is not resolved


class _Device:
    """A fake device: {oid: value} for get, {oid: {index: value}} for walk."""
    def __init__(self, vendor, tables=None, gets=None):
        self.tables = tables or {}
        self.gets = dict(gets or {}, **{collector.OID_SYS_OBJECT: f".1.3.6.1.4.1.{vendor}.1.1"})

    def get(self, oid):
        return self.gets.get(oid)

    def walk(self, oid):
        return self.tables.get(oid, {})


def test_cisco_failed_power_supply_and_absent_fan():
    env = collector.OID_CISCO_ENV
    metrics, faults = collector.hardware_health(_Device(9, {
        env + ".3.1.3": {"1": "41", "2": "55"}, env + ".4.1.3": {"1": "1", "2": "5"},
        env + ".5.1.3": {"1": "1", "2": "3"}}))
    assert metrics == {"net_temp_c": 55, "net_fan_fault_pct": 0, "net_psu_fault_pct": 100}
    assert faults == ["psu 2"]


def test_juniper_down_is_state_6_and_cpu_comes_from_the_routing_engine():
    jnx = collector.OID_JNX
    metrics, faults = collector.hardware_health(_Device(2636, {
        jnx + ".5": {"1": "Routing Engine 0", "2": "Fan Tray 0", "3": "Power Supply 0"},
        jnx + ".6": {"1": "2", "2": "6", "3": "7"}, jnx + ".7": {"1": "44", "2": "0"},
        jnx + ".8": {"1": "12", "2": "99"}, jnx + ".11": {"1": "37"}}))
    assert metrics["net_cpu_percent"] == 12 and metrics["net_mem_used_percent"] == 37
    assert metrics["net_fan_fault_pct"] == 100 and metrics["net_psu_fault_pct"] == 0
    assert faults == ["Fan Tray 0"]


def test_fortinet_and_hpe_readings():
    fgt, hp = collector.OID_FGT, collector.OID_HP
    metrics, _ = collector.hardware_health(_Device(12356, {
        fgt + ".3.2.1.2": {"1": "CPU Temp", "2": "Fan 1"}, fgt + ".3.2.1.3": {"1": "48.000", "2": "5200"},
        fgt + ".3.2.1.4": {"1": "0", "2": "1"}}, {fgt + ".1.3.0": "7", fgt + ".1.4.0": "61"}))
    assert metrics == {"net_temp_c": 48, "net_cpu_percent": 7, "net_mem_used_percent": 61,
                       "net_fan_fault_pct": 100, "net_sensor_fault_pct": 0}
    metrics, faults = collector.hardware_health(_Device(11, {
        hp + ".1.2.6.1.7": {"1": "Power Supply 1", "2": "Fan 1"}, hp + ".1.2.6.1.4": {"1": "2", "2": "5"},
        hp + ".5.1.1.2.2.1.1.5": {"1": "1000"}, hp + ".5.1.1.2.2.1.1.6": {"1": "250"}}))
    assert metrics == {"net_mem_used_percent": 75.0, "net_psu_fault_pct": 100}


def test_standard_sensor_is_scaled_and_an_unknown_device_reports_nothing():
    ent = collector.OID_ENT_SENSOR
    metrics, _ = collector.hardware_health(_Device(99999, {
        ent + ".1": {"1": "8"}, ent + ".2": {"1": "8"}, ent + ".3": {"1": "0"},
        ent + ".4": {"1": "42500"}, ent + ".5": {"1": "1"}}))
    assert metrics == {"net_temp_c": 42.5}
    assert collector.hardware_health(_Device(99999)) == ({}, [])


def test_hub_accepts_and_has_thresholds_for_every_health_metric(onprem):
    raw = {"net_temp_c": 50, "net_fan_fault_pct": 100, "net_psu_fault_pct": 0, "net_sensor_fault_pct": 0}
    samples, _ = onprem.derive_samples("snmp", {"ok": True, "metrics": raw}, [])
    assert raw.items() <= samples.items()


class _Tables:
    def __init__(self, tables):
        self.tables = tables

    def read(self, oid):
        return self.tables.get(oid, {})

    def walk(self, oid):
        return self.read(oid) or {}


def test_neighbours_from_lldp_and_cdp_are_merged():
    rem, cdp = collector.OID_LLDP_REM, collector.OID_CDP
    out = collector.read_neighbors(_Tables({
        rem + ".9": {"0.5.1": "access-sw1.site.local"}, rem + ".7": {"0.5.1": "Gi0/24"},
        collector.OID_LLDP_LOC_PORT + ".4": {"5": "Gi0/1"},
        collector.OID_LLDP_REM_ADDR: {"0.5.1.1.4.10.20.0.2": "2"},
        cdp + ".6": {"3.1": "access-sw1", "4.1": "ap-2"}, cdp + ".4": {"4.1": "0A 14 00 09 "},
    }), {"4": "Gi0/4"})
    assert out[0] == {"name": "access-sw1.site.local", "port": "Gi0/1", "remote_port": "Gi0/24",
                      "address": "10.20.0.2"}
    assert out[1] == {"name": "ap-2", "port": "Gi0/4", "remote_port": "", "address": "10.20.0.9"}
    assert len(out) == 2
    assert collector.read_neighbors(_Tables({rem + ".9": None}), {}) is None


def test_hub_keeps_old_neighbours_when_unknown_and_cuts_device_text(onprem):
    assert onprem.clean_neighbors({}) is None
    assert onprem.clean_neighbors({"neighbors": []}) == "[]"
    assert len(onprem.clean_neighbors({"neighbors": [{"name": "x" * 500}] * 200})) < 60000


def test_scan_stays_inside_allowed_networks():
    found = collector.scan("10.20.0.0/29", ["10.20.0.0/16"],
                           ping=lambda t: {"ok": t["address"].endswith(".2")})
    assert found == ["10.20.0.2"]
    for cidr, nets in (("10.30.0.0/24", ["10.20.0.0/16"]), ("10.0.0.0/8", ["10.0.0.0/8"]), ("junk", [])):
        with pytest.raises(SystemExit):
            collector.scan(cidr, nets, ping=lambda t: {"ok": True})


def test_syslog_and_trap_text_is_parsed():
    assert collector.parse_syslog(b"<187>link down\n") == (3, "link down")
    assert collector.parse_syslog(b"no priority") == (4, "no priority")
    line = ("TRAP|UDP: [10.20.0.2]:5000->[10.20.0.1]:162|.1.3.6.1.2.1.1.3.0 = Timeticks: (1) 0:00:00.01\t"
            ".1.3.6.1.6.3.1.1.4.1.0 = OID: .1.3.6.1.6.3.1.1.5.3\n")
    assert collector.parse_trap(line) == ("10.20.0.2", ".1.3.6.1.6.3.1.1.4.1.0 = OID: .1.3.6.1.6.3.1.1.5.3")
    assert collector.parse_trap("NET-SNMP version 5.9") is None


def test_only_monitored_senders_are_kept_and_unsent_messages_come_back():
    inbox = collector.Inbox()
    inbox.set_sources([{"id": 1, "kind": "snmp", "address": "10.20.0.2"}])
    inbox.received("10.20.0.99", "syslog", 3, "stranger")
    inbox.received("10.20.0.2", "syslog", 3, "first")
    inbox.received("10.20.0.2", "syslog", 3, "second")
    events = inbox.drain(1)
    inbox.requeue([{"id": 1, "events": events}])
    assert [e["message"] for e in inbox.drain(1)] == ["first", "second"]


def test_config_backup_reports_only_real_changes(monkeypatch, tmp_path):
    monkeypatch.setattr(collector, "STATE_DIR", str(tmp_path))
    target = {"id": 3, "address": "10.20.0.2"}
    base = "\n".join(f"line {i}" for i in range(8))
    text = {"now": "! Last configuration change at 1\n" + base}

    def run():
        return collector.backup_one(target, {"user": "u"}, ["10.0.0.0/8"], fetch=lambda a, d: text["now"])
    assert run() == "First config backup saved"
    text["now"] = "! Last configuration change at 2\n" + base
    assert run() is None
    text["now"] = base + "\nsnmp-server community public"
    assert run() == "Configuration changed: 1 lines added, 0 removed"
    assert len(list((tmp_path / "configs").iterdir())) == 2
    text["now"] = "error"
    with pytest.raises(RuntimeError):
        run()


def test_hub_stores_only_well_formed_events(onprem):
    class Cur:
        rows = []

        def executemany(self, sql, rows):
            self.rows = rows

        def execute(self, sql, params=()):
            pass
    cur = Cur()
    onprem.store_events(cur, 1, 2, {"events": [
        {"source": "syslog", "severity": 3, "message": "x" * 900}, {"source": "evil", "severity": 3},
        {"source": "trap", "severity": "3"}, "junk"]}, None)
    assert len(cur.rows) == 1 and len(cur.rows[0][5]) == 500
