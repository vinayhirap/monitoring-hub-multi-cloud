"""Offline buffering, NetFlow parsing, SNMPv3 trap users, late readings and server parents."""
import json
import struct
import urllib.error

import pytest

from tests.test_onprem_network import collector, load_module, install_stub, onprem  # noqa: F401


@pytest.fixture
def site(monkeypatch, tmp_path):
    monkeypatch.setattr(collector, "STATE_DIR", str(tmp_path))
    sent, hub = [], {"up": False}

    def request(config, path, body=None, token=None):
        if not hub["up"]:
            raise urllib.error.URLError("down")
        if path.split("?")[0].endswith("targets"):
            return {"targets": [{"id": 1, "kind": "ping", "address": "10.0.0.1"}]}
        sent.extend(body["results"])
        return {}
    monkeypatch.setattr(collector, "hub_request", request)
    return sent, hub


def test_readings_survive_an_outage_and_arrive_oldest_first(site, monkeypatch):
    sent, hub = site
    clock = {"now": 1000.0}
    monkeypatch.setattr(collector.time, "time", lambda: clock["now"])
    for at in (1000, 1060):
        clock["now"] = at
        with pytest.raises(urllib.error.URLError):
            collector.deliver({"token": "t"}, [{"id": 1, "ok": True, "at": at}])
    hub["up"], clock["now"] = True, 1120.0
    collector.deliver({"token": "t"}, [{"id": 1, "ok": True, "at": 1120}])
    assert [r["age"] for r in sent] == [120, 60, 0] and all("at" not in r for r in sent)
    assert collector.spool_files() == []


def test_polling_carries_on_from_the_cached_list_but_not_after_revocation(site, monkeypatch):
    _, hub = site
    hub["up"] = True
    assert collector.load_targets({"token": "t"})[0]["id"] == 1
    hub["up"] = False
    assert collector.load_targets({"token": "t"})[0]["id"] == 1

    def refused(*a, **k):
        raise urllib.error.HTTPError("u", 401, "no", {}, None)
    monkeypatch.setattr(collector, "hub_request", refused)
    with pytest.raises(urllib.error.HTTPError):
        collector.load_targets({"token": "t"})


def _v5(octets):
    header = struct.pack("!HHIIIIBBH", 5, 1, 0, 0, 0, 0, 0, 0, 0)
    record = (bytes([10, 0, 0, 5]) + bytes([10, 0, 0, 9]) + bytes(8) + struct.pack("!IIII", 1, octets, 0, 0)
              + struct.pack("!HHBBBB", 51000, 443, 0, 0, 6, 0) + bytes(8))
    return header + record


def test_netflow_v5_and_garbage():
    assert collector.parse_netflow(_v5(900), "x", {}) == [("10.0.0.5", "10.0.0.9", 6, 443, 900)]
    for junk in (b"", b"\x00\x09abc", b"\x00\x0a\x00\xff" + bytes(40), _v5(1)[:30]):
        assert isinstance(collector.parse_netflow(junk, "x", {}), list)


def test_netflow_v9_needs_its_template_first():
    fields = [(8, 4), (12, 4), (4, 1), (7, 2), (11, 2), (1, 4)]
    template = struct.pack("!HH", 256, len(fields)) + b"".join(struct.pack("!HH", *f) for f in fields)
    record = bytes([10, 0, 0, 5]) + bytes([10, 0, 0, 9]) + struct.pack("!BHHI", 17, 53000, 53, 512)

    def packet(set_id, body):
        return struct.pack("!HHIIII", 9, 1, 0, 0, 0, 7) + struct.pack("!HH", set_id, 4 + len(body)) + body
    templates = {}
    assert collector.parse_netflow(packet(256, record), "x", templates) == []
    collector.parse_netflow(packet(0, template), "x", templates)
    assert collector.parse_netflow(packet(256, record), "x", templates) == [("10.0.0.5", "10.0.0.9", 17, 53, 512)]


def test_flows_are_added_up_and_only_the_biggest_reported():
    flows = collector.Flows()
    flows.add(1, [("a", "b", 6, port, port) for port in range(1, 40)] + [("a", "b", 6, 1, 1000)])
    top = flows.drain(1)
    assert len(top) == 20 and top[0] == ["a", "b", 6, 1, 1001] and flows.drain(1) == []


def test_trap_users_are_checked_and_linkdown_is_an_error():
    good = {"engine_id": "0x80001F8880AABBCCDD", "username": "ops", "auth_password": "authpass1",
            "priv_password": "privpass1"}
    conf = collector.trap_config([good, dict(good, username="bad", auth_password='x" y')])
    assert "createUser -e 0x80001F8880AABBCCDD ops SHA authpass1 AES privpass1" in conf and "bad" not in conf
    assert collector.trap_severity("OID: .1.3.6.1.6.3.1.1.5.3; x") == 3
    assert collector.trap_severity("OID: .1.3.6.1.6.3.1.1.5.4") == 4


class _Cursor:
    def __init__(self):
        self.sql, self.rows = [], []

    def execute(self, sql, params=()):
        assert sql.count("%s") == len(params)
        self.sql.append(sql)

    def executemany(self, sql, rows):
        self.sql.append(sql)
        self.rows = rows

    def fetchone(self):
        return {"id": 5, "total": 3, "errors": 2}


def test_a_late_reading_only_fills_history(onprem):
    cur = _Cursor()
    onprem.store_history(cur, 1, {"id": 1, "kind": "ping"}, {"ok": True, "metrics": {}}, None)
    assert any("metric_history" in s for s in cur.sql)
    assert not any("INTO metrics" in s or "UPDATE onprem_targets" in s for s in cur.sql)
    assert onprem.reading_age({"age": 500}) == 500
    for bad in ({}, {"age": -5}, {"age": "9"}, {"age": True}):
        assert onprem.reading_age(bad) == 0


def test_hub_checks_flow_fields_and_counts_errors(onprem):
    cur = _Cursor()
    onprem.store_flows(cur, 1, 2, {"flows": [["10.0.0.1", "10.0.0.2", 6, 443, 10], ["<b>", "x", 6, 1, 1], [1]]}, None)
    assert len(cur.rows) == 1
    assert onprem.log_error_samples(_Cursor(), 2) == {"net_log_errors": 2, "net_config_changed": 0}


def test_a_server_behind_a_down_switch_is_silenced():
    install_stub("app.db", get_connection=lambda: None)
    m = load_module("app/collector/maintenance.py")
    switch = {"id": 1, "aws_account_id": 1, "parent_id": None, "kind": "snmp", "name": "sw", "enabled": 1,
              "last_ok": 0}
    host = {"aws_account_id": 1, "resource_id": "host:web1", "onprem_parent_id": 1}
    assert m.parent_silenced([switch], [host]) == {(1, "host:web1"): "Parent device down: sw"}
    assert m.parent_silenced([dict(switch, last_ok=1)], [host]) == {}
