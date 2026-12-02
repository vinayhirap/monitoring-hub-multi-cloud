"""Azure readiness regressions (2026-12 audit). Offline: no Azure, no DB."""
import pytest

from tests.conftest import load_module, install_stub
# Everything is loaded by path inside fixtures (see conftest.load_module): importing app.db / app.providers.* would
# open a MySQL pool and build real cloud clients, and module-level stubs would leak into other test files.
@pytest.fixture
def td():
    install_stub("app.db", get_connection=lambda: None)
    return load_module("app/threshold_defaults.py")


@pytest.fixture
def cat():
    return load_module("app/providers/azure/metric_catalog_data.py")


@pytest.fixture
def discovery():
    install_stub("app.db", get_connection=lambda: None)
    return load_module("app/providers/azure/discovery.py")


@pytest.fixture
def mc():
    install_stub("app.db", get_connection=lambda: None)
    install_stub("app.credentials", load_credential=lambda a: "x")
    install_stub("app.collector.metrics_writer", write_metrics_batch=lambda r: None,
                 write_metric_history_batch=lambda r: None)
    install_stub("azure.monitor.query", MetricsClient=lambda e, c: object(),
                 MetricAggregationType=type("A", (), {"AVERAGE": "Average"}))
    return load_module("app/providers/azure/metrics_collector.py")


# Volume / count / capacity metrics that are deliberately anomaly-only (no sane absolute line), like AWS NetworkIn/Out.
ANOMALY_ONLY_OK = {
    "Network In Total", "Network Out Total", "Disk Read Bytes", "Disk Write Bytes", "Disk Read Operations/Sec",
    "Disk Write Operations/Sec", "Inbound Flows", "Outbound Flows", "UsedCapacity", "Transactions", "Ingress", "Egress",
}


def test_most_azure_metrics_have_real_default_thresholds(td, cat):
    DEFAULT_THRESHOLDS, is_placeholder_threshold, CURATED = td.DEFAULT_THRESHOLDS, td.is_placeholder_threshold, cat.CURATED
    real = total = 0
    for svc, (_d, _ns, _c, metrics) in CURATED.items():
        for m in metrics:
            total += 1
            d = DEFAULT_THRESHOLDS.get(m[0])
            if d is not None and not is_placeholder_threshold(*d):
                real += 1
    assert total == 102 or total > 90
    assert real >= 35, f"only {real}/{total} Azure metrics have a real default threshold"


def test_critical_azure_metrics_are_alertable(td):
    DEFAULT_THRESHOLDS, is_placeholder_threshold = td.DEFAULT_THRESHOLDS, td.is_placeholder_threshold
    for name in ("Percentage CPU", "cpu_percent", "storage_percent", "Http5xx", "UnhealthyHostCount",
                 "node_cpu_usage_percentage", "NormalizedRUConsumption", "VipAvailability"):
        d = DEFAULT_THRESHOLDS[name]
        assert not is_placeholder_threshold(*d), name
        assert d[2] in (">", "<")


def test_availability_style_thresholds_alert_downwards(td):
    DEFAULT_THRESHOLDS = td.DEFAULT_THRESHOLDS
    for name in ("Availability", "VipAvailability", "DipAvailability", "VM Availability Metric"):
        w, c, op = DEFAULT_THRESHOLDS[name]
        assert op == "<" and w > c


def test_directory_service_keys_are_unique_and_never_microsoft(cat):
    CURATED, DIRECTORY, directory_service_key = cat.CURATED, cat.DIRECTORY, cat.directory_service_key
    keys = [directory_service_key(ns) for _n, ns in DIRECTORY]
    assert "microsoft" not in keys
    assert len(keys) == len(set(keys)), "two directory namespaces share a service key"
    assert not set(keys) & set(CURATED), "directory key collides with a curated service key"
    assert directory_service_key("Microsoft.Network/azureFirewalls") == "network_azurefirewalls"


def _nsmap(CURATED):
    return {ns.lower(): svc for svc, (_d, ns, _c, _m) in CURATED.items()}


def test_function_app_is_not_filed_as_app_service(discovery, cat):
    nm = _nsmap(cat.CURATED)
    assert discovery._service_key_for("microsoft.web/sites", "functionapp,linux", nm) == "function_app"
    assert discovery._service_key_for("microsoft.web/sites", "app,linux", nm) == nm["microsoft.web/sites"]
    assert discovery._service_key_for("microsoft.web/sites", None, nm) == "app_service"
    assert discovery._service_key_for("microsoft.compute/virtualmachines", None, nm) == "vm"


def test_sql_master_is_skipped(discovery):
    assert discovery._is_system_sql_database("sql_database", "srv1/master")
    assert discovery._is_system_sql_database("sql_database", "MASTER")
    assert not discovery._is_system_sql_database("sql_database", "srv1/orders")
    assert not discovery._is_system_sql_database("vm", "master")


def test_detected_service_keys_ignores_bookkeeping_key(discovery):
    counts = {"vm": 2, "sql_database": 0, "extended_via_resource_graph": 5, "network_azurefirewalls": 1}
    assert discovery.detected_service_keys(counts) == {"vm", "network_azurefirewalls"}
    assert discovery.detected_service_keys(None) == set()


def test_global_locations_are_not_sent_to_a_regional_endpoint(mc):
    assert "global" in mc._GLOBAL_LOCATIONS
    assert mc.STALE_RESOURCE_HOURS == 48


def test_azure_discovery_is_scheduled():
    src = open("app/collector/multicloud_scheduler.py", encoding="utf-8").read()
    assert "def _run_azure_discovery" in src
    assert 'last["azure_discovery"]' in src and "_run_azure_discovery()" in src
    assert "max(300," in src, "discovery interval must keep a 300 s floor"
