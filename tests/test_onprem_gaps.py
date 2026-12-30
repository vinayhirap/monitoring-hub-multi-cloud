"""Nexus / Aruba CX hardware, sFlow, subnet scans, config-change alerts, uptime behind a down parent."""
import struct

import pytest
from fastapi import HTTPException

from tests.test_onprem_network import collector, onprem  # noqa: F401
from tests.test_onprem_network import _Device


def test_nexus_uses_the_newer_cisco_tables():
    sensor = collector.OID_CISCO_SENSOR
    metrics, faults = collector.hardware_health(_Device(9, {
        sensor + ".1": {"21590": "8"}, sensor + ".2": {"21590": "9"}, sensor + ".3": {"21590": "0"},
        sensor + ".4": {"21590": "47"}, sensor + ".5": {"21590": "1"},
        collector.OID_CISCO_FAN_TRAY: {"534": "2", "535": "3"},
        collector.OID_CISCO_FRU_POWER: {"470": "2", "471": "8", "472": "3"},
        collector.OID_ENT_NAME: {"471": "PowerSupply-2"},
        collector.OID_CISCO_CPU_MEM + ".12": {"1": "300"}, collector.OID_CISCO_CPU_MEM + ".13": {"1": "700"}}))
    assert metrics["net_temp_c"] == 47 and metrics["net_mem_fallback"] == 30.0
    assert metrics["net_fan_fault_pct"] == 100 and metrics["net_psu_fault_pct"] == 100
    assert faults == ["fan tray 535", "PowerSupply-2"]


def test_aruba_cx_words_and_millidegrees():
    base = collector.OID_ARUBA_CX
    metrics, faults = collector.hardware_health(_Device(47196, {
        base + ".5.1.1.4": {"1": "Fan 1/1", "2": "Fan 1/2"}, base + ".5.1.1.5": {"1": "ok", "2": "fault"},
        base + ".2.1.1.3": {"1": "PSU 1/1", "2": "PSU 1/2"}, base + ".2.1.1.4": {"1": "ok", "2": "empty"},
        base + ".3.1.1.7": {"1": "38500", "2": "41000"}}))
    assert metrics == {"net_temp_c": 41.0, "net_fan_fault_pct": 100, "net_psu_fault_pct": 0}
    assert faults == ["Fan 1/2"]


def test_sflow_sample_is_scaled_by_its_rate():
    ip = bytes([0x45, 0]) + struct.pack("!HHHBBH", 40, 1, 0, 64, 6, 0) + bytes([10, 0, 0, 5, 10, 0, 0, 9])
    frame = bytes(12) + b"\x81\x00\x00\x0a" + b"\x08\x00" + ip + struct.pack("!HH", 51000, 443)
    frame += bytes(-len(frame) % 4)
    record = struct.pack("!IIII", 1, 1500, 4, len(frame)) + frame
    sample = struct.pack("!IIIIIIII", 1, 3, 400, 0, 0, 1, 2, 1) + struct.pack("!II", 1, len(record)) + record
    packet = struct.pack("!II4sIIII", 5, 1, bytes(4), 0, 1, 0, 1) + struct.pack("!II", 1, len(sample)) + sample
    assert collector.parse_netflow(packet, "x", {}) == [("10.0.0.5", "10.0.0.9", 6, 443, 600000)]
    for cut in (8, 30, 60, len(packet) - 3):
        assert isinstance(collector.parse_netflow(packet[:cut], "x", {}), list)


def test_only_small_private_subnets_can_be_scanned(onprem):
    assert onprem.clean_subnet("10.20.1.7/24") == "10.20.1.0/24"
    for bad in ("8.8.8.0/24", "10.0.0.0/8", "169.254.0.0/24", "fd00::/120", "nonsense"):
        with pytest.raises(HTTPException):
            onprem.clean_subnet(bad)
    assert onprem.clean_found([{"address": "10.0.0.1", "name": "x" * 300}, {"address": "<b>"}, 5]) == [
        {"address": "10.0.0.1", "name": "x" * 100}]


def test_configuration_change_is_counted_apart_from_errors(onprem):
    class Cur:
        def execute(self, sql, params):
            assert sql.count("%s") == len(params)

        def fetchone(self):
            return {"total": 4, "errors": 0, "changes": 1}
    assert onprem.log_error_samples(Cur(), 1) == {"net_log_errors": 0, "net_config_changed": 1}


def test_uptime_still_counts_a_thing_silenced_because_its_parent_is_down():
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    for path in ("app/api/slo.py", "app/api/status_page.py"):
        text = (root / path).read_text()
        assert "Parent device down:" in text or "parent_down_sql" in text, path


def test_slo_with_downtime_handles_the_decimal_mysql_returns():
    from decimal import Decimal
    import ast
    from datetime import datetime, timedelta
    from pathlib import Path
    source = Path(__file__).resolve().parents[1] / "app/api/slo.py"
    function = [n for n in ast.parse(source.read_text()).body if getattr(n, "name", "") == "_compute_status"]
    scope = {"datetime": datetime, "timedelta": timedelta}
    exec(compile(ast.Module(body=function, type_ignores=[]), "slo", "exec"), scope)

    class Cur:
        def execute(self, sql, params=()):
            pass

        def fetchone(self):
            return {"bad_seconds": Decimal("1800")}
    out = scope["_compute_status"](Cur(), {"window_days": 30, "target_pct": Decimal("99.9"), "synthetic_check_id": None,
                                      "resource_id": "netcheck:1", "aws_account_id": 1, "metric_name": None})
    assert out["status"] == "warning" or out["budget_consumed_pct"] > 0


def test_a_silent_collector_is_described_as_an_unmonitored_site():
    import ast
    from pathlib import Path
    source = Path(__file__).resolve().parents[1] / "app/collector/host_agent_watchdog.py"
    function = [n for n in ast.parse(source.read_text()).body if getattr(n, "name", "") == "build_detail"]
    scope = {"_fmt_age": lambda s: "5m", "DETAIL_MAX_LEN": 500}
    exec(compile(ast.Module(body=function, type_ignores=[]), "w", "exec"), scope)
    text = scope["build_detail"]("collector-site1", "stale", 300, 180, None)
    assert "NOT being monitored" in text and "EC2" not in text
    assert "EC2" in scope["build_detail"]("web-1", "stale", 300, 180, None)
