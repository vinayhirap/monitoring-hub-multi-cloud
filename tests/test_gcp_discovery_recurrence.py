# tests/test_gcp_discovery_recurrence.py
"""
GCP readiness audit (2026-12), Patch B: discovery correctness, recurring discovery, stale handling.

  * Asset Inventory asset types are classified by an authoritative map, not by metric namespaces (Cloud SQL used to be
    missed; Run Revisions / BigQuery Tables / Compute Disks were filed as their parent service).
  * The generic sweep no longer writes a SECOND row for resources the 16 dedicated discoverers already cover.
  * The bookkeeping key `extended_via_asset_inventory` never reaches enable_metrics_for_services.
  * GCP discovery recurs (like AWS / Azure) and ONLY THEN does the collector skip rows not seen for 48 h.
"""
import importlib
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest

SCHED = Path(__file__).resolve().parent.parent / "app" / "collector" / "multicloud_scheduler.py"


_STUBBED = {"app.db": ("get_connection",), "app.credentials": ("load_credential",),
            "app.collector.metrics_writer": ("write_metrics_batch", "write_metric_history_batch")}


@pytest.fixture(autouse=True)
def _restore_real_module_attrs():
    """install_stub mutates modules that are already imported -- put the real attributes back afterwards."""
    saved = {}
    for name, attrs in _STUBBED.items():
        mod = sys.modules.get(name)
        if mod is not None:
            saved[name] = {a: getattr(mod, a) for a in attrs if hasattr(mod, a)}
    yield
    for name, attrs in saved.items():
        mod = sys.modules.get(name)
        if mod is not None:
            for a, v in attrs.items():
                setattr(mod, a, v)


def _collector():
    from tests.conftest import load_module, install_stub
    install_stub("app.db", get_connection=lambda: None)
    install_stub("app.credentials", load_credential=lambda a: "{}")
    install_stub("google.cloud.monitoring_v3", MetricsQueryResult=object)
    install_stub("google.oauth2.service_account", Credentials=object())
    install_stub("app.collector.metrics_writer", write_metrics_batch=lambda r: None,
                 write_metric_history_batch=lambda r: None)
    install_stub("app.providers.gcp.metrics_extended", EXTENDED_RESOLVERS={})
    return load_module("app/providers/gcp/metrics_collector.py")


def _disc():
    return importlib.import_module("app.providers.gcp.discovery")


# ── classification ───────────────────────────────────────────────────────────────────────────────────────────────

EXACT = {"dns.googleapis.com/managedzone": "dns", "cloudkms.googleapis.com/cryptokey": "cloudkms"}
DOMAIN = {"dns.googleapis.com": "dns", "cloudkms.googleapis.com": "cloudkms", "monitoring.googleapis.com": "monitoring"}


@pytest.mark.parametrize("asset_type,expected", [
    ("sqladmin.googleapis.com/Instance", "cloudsql_instance"),          # was None: namespace is cloudsql.googleapis.com/database
    ("compute.googleapis.com/Instance", "compute_instance"),
    ("compute.googleapis.com/Disk", "gce_persistent_disk"),
    ("storage.googleapis.com/Bucket", "gcs_bucket"),
    ("run.googleapis.com/Service", "cloud_run_service"),
    ("container.googleapis.com/Cluster", "gke_cluster"),
    ("container.googleapis.com/NodePool", "gke_node"),
    ("pubsub.googleapis.com/Topic", "pubsub_topic"),
    ("pubsub.googleapis.com/Subscription", "pubsub_subscription"),
    ("compute.googleapis.com/ForwardingRule", "cloud_lb"),
    ("compute.googleapis.com/GlobalForwardingRule", "cloud_lb"),
    ("redis.googleapis.com/Instance", "redis_instance"),
    ("bigquery.googleapis.com/Dataset", "bigquery_project"),
    ("spanner.googleapis.com/Instance", "spanner_instance"),
    ("firestore.googleapis.com/Database", "firestore_database"),
    ("cloudfunctions.googleapis.com/CloudFunction", "cloudfunctions_function"),
])
def test_curated_asset_types_map_to_their_service(asset_type, expected):
    assert _disc()._match_asset_type(asset_type, EXACT, DOMAIN) == expected


@pytest.mark.parametrize("asset_type", [
    "run.googleapis.com/Revision",              # a revision is not a service
    "bigquery.googleapis.com/Table", "bigquery.googleapis.com/Model", "bigquery.googleapis.com/Routine",
    "spanner.googleapis.com/Database", "spanner.googleapis.com/Backup",
    "pubsub.googleapis.com/Snapshot",
    "compute.googleapis.com/Network", "compute.googleapis.com/Subnetwork", "compute.googleapis.com/Firewall",
    "compute.googleapis.com/Router", "compute.googleapis.com/BackendService",
    "storage.googleapis.com/Object",
])
def test_non_instance_asset_types_on_curated_domains_are_not_guessed(asset_type):
    # EXACT/DOMAIN deliberately contain a curated-looking entry to prove the curated domains are never fallen back on
    exact = dict(EXACT, **{asset_type.lower(): "should_not_be_used"})
    domain = dict(DOMAIN, **{asset_type.split("/", 1)[0].lower(): "should_not_be_used"})
    assert _disc()._match_asset_type(asset_type, exact, domain) is None


def test_directory_services_still_match_by_namespace_then_domain():
    d = _disc()
    assert d._match_asset_type("dns.googleapis.com/ManagedZone", EXACT, DOMAIN) == "dns"
    assert d._match_asset_type("cloudkms.googleapis.com/KeyRing", EXACT, DOMAIN) == "cloudkms"
    assert d._match_asset_type("unknown.googleapis.com/Thing", EXACT, DOMAIN) is None


def test_every_curated_service_with_an_asset_type_is_mapped_to_a_real_curated_key():
    from app.providers.gcp.metric_catalog_data import CURATED
    d = _disc()
    assert set(d._CURATED_ASSET_TYPES.values()) <= set(CURATED)
    # the only curated service without an Asset-Inventory type is NAT (a sub-object of a Router)
    assert set(CURATED) - set(d._CURATED_ASSET_TYPES.values()) == {"nat_gateway"}


# ── no duplicate rows; no bookkeeping key ────────────────────────────────────────────────────────────────────────

class _Asset:
    def __init__(self, asset_type, name):
        self.asset_type, self.name = asset_type, name
        self.resource = None


class _Cur:
    def __init__(self):
        self.upserts = []

    def execute(self, sql, params=None):
        n = " ".join(sql.split())
        self._rows = []
        if "FROM metric_catalog" in n:
            self._rows = [("dns", "dns.googleapis.com/managedzone"), ("compute_instance", "compute.googleapis.com/instance")]
        elif n.startswith("INSERT INTO resources"):
            self.upserts.append(params)

    def fetchall(self):
        return self._rows


def _patch_assets(monkeypatch, d, assets):
    class Client:
        def __init__(self, credentials=None):
            pass

        def list_assets(self, request=None):
            return iter(assets)
    monkeypatch.setattr(d.asset_v1, "AssetServiceClient", Client)
    monkeypatch.setattr(d.asset_v1, "ListAssetsRequest", lambda **kw: kw)


ASSETS = [
    _Asset("compute.googleapis.com/Instance", "//compute.googleapis.com/projects/p/zones/z/instances/vm1"),
    _Asset("storage.googleapis.com/Bucket", "//storage.googleapis.com/b1"),
    _Asset("run.googleapis.com/Revision", "//run.googleapis.com/projects/p/locations/l/services/s/revisions/r1"),
    _Asset("sqladmin.googleapis.com/Instance", "//sqladmin.googleapis.com/projects/p/instances/db1"),
    _Asset("dns.googleapis.com/ManagedZone", "//dns.googleapis.com/projects/p/managedZones/zone1"),
]


def test_sweep_writes_only_directory_services_not_a_second_copy_of_curated_ones(monkeypatch):
    d = _disc()
    _patch_assets(monkeypatch, d, ASSETS)
    enabled = []
    import types
    monkeypatch.setitem(sys.modules, "app.api.metric_catalog", types.SimpleNamespace(
        enable_metrics_for_services=lambda acct, keys, provider=None, source=None:
            enabled.append(set(keys)) or {"added": 0, "services": []}))
    cur = _Cur()
    out = d.discover_extended_via_asset_inventory(object(), "p", 5, cur)
    assert [u[1] for u in cur.upserts] == ["dns"]                         # resource_type column
    assert out["matched"] == 1
    assert enabled == [{"dns"}]


def test_onboarding_preview_detects_cloud_sql_and_curated_services_without_writing(monkeypatch):
    d = _disc()
    _patch_assets(monkeypatch, d, ASSETS)
    cur = _Cur()
    assert d.detect_extended_service_keys(object(), "p", cur) == {
        "compute_instance", "gcs_bucket", "cloudsql_instance", "dns"}      # Revision is NOT cloud_run_service
    assert cur.upserts == []


def test_detected_service_keys_excludes_the_bookkeeping_total():
    d = _disc()
    counts = {"compute_instance": 3, "gcs_bucket": 0, "cloudsql_instance": 1, "extended_via_asset_inventory": 7}
    assert d.detected_service_keys(counts) == {"compute_instance", "cloudsql_instance"}
    assert d.detected_service_keys({}) == set() and d.detected_service_keys(None) == set()


def test_every_onboarding_and_discovery_caller_uses_the_helper():
    root = Path(__file__).resolve().parent.parent / "app"
    for f in ("providers/gcp/provider.py", "api/admin/accounts.py"):
        src = (root / f).read_text(encoding="utf-8")
        assert "detected_service_keys(counts)" in src, f
        assert "{k for k, v in counts.items() if v}" not in src or "gcp" not in src.split("{k for k, v in counts.items() if v}")[0][-400:], f


# ── recurrence + stale handling ──────────────────────────────────────────────────────────────────────────────────

def test_gcp_discovery_is_scheduled_before_the_metric_passes():
    src = SCHED.read_text(encoding="utf-8")
    assert "def _run_gcp_discovery" in src
    assert 'last["gcp_discovery"]' in src and "_run_gcp_discovery()" in src
    assert src.index("_run_gcp_discovery()") < src.index('_run_gcp_pass("critical"')      # fresh rows before collection
    assert 'get_provider("gcp").discover_resources()' in src
    assert "sync_after_discovery" in src.split("def _run_gcp_discovery")[1].split("def _run_gcp_pass")[0]


def test_gcp_discovery_interval_default_and_floor(monkeypatch):
    sched = importlib.import_module("app.collector.multicloud_scheduler")
    monkeypatch.delenv("GCP_DISCOVERY_INTERVAL_SECONDS", raising=False)
    assert sched._gcp_discovery_interval() == 900
    monkeypatch.setenv("GCP_DISCOVERY_INTERVAL_SECONDS", "10")
    assert sched._gcp_discovery_interval() == 300            # floor
    monkeypatch.setenv("GCP_DISCOVERY_INTERVAL_SECONDS", "junk")
    assert sched._gcp_discovery_interval() == 900


def test_collector_skips_rows_not_seen_for_48h_and_discovery_recurs_to_back_it():
    mc = _collector()
    assert mc.STALE_RESOURCE_HOURS == 48
    seen = {}

    class Cur:
        def execute(self, sql, params=None):
            seen["sql"], seen["params"] = " ".join(sql.split()), params

        def fetchall(self):
            return []
    mc._build_resource_maps(Cur(), 9, {"gcs_bucket"})
    assert "last_seen_at IS NULL OR last_seen_at >= DATE_SUB(NOW(), INTERVAL %s HOUR)" in seen["sql"]
    assert seen["params"] == (9, "gcs_bucket", 48)
    # the stale rule is only legitimate while discovery refreshes last_seen_at: they ship together
    assert "_run_gcp_discovery()" in SCHED.read_text(encoding="utf-8")
