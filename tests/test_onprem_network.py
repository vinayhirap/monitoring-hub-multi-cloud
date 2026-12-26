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
