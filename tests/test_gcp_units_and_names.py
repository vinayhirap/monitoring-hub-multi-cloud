# tests/test_gcp_units_and_names.py
"""
GCP readiness audit (2026-12): units, scaling, metric names and default thresholds.

Pinned here so the bugs the audit found cannot silently come back:
  * Cloud Monitoring reports utilization / ratio metrics as 0-1 fractions; the catalogue calls them "Percent"
    (0-100) -- the collector must scale them, once, before storing.
  * Cloud Run / Cloud Storage metric types were built from the wrong namespace ("run.googleapis.com/container/
    request_count" and "storage.googleapis.com/storage/api/request_count" do not exist).
  * Deprecated Pub/Sub metrics and the legacy Firestore names must not be curated.
  * Every alertable GCP metric has a real default threshold; volume metrics deliberately have none.
"""
import json
import sys

sys.path.insert(0, __file__.rsplit("/tests/", 1)[0])
import pytest
from tests.conftest import load_module, install_stub

from app.providers.gcp.metric_catalog_data import CURATED, DIRECTORY


_STUBBED = {"app.db": ("get_connection",), "app.credentials": ("load_credential",),
            "app.collector.metrics_writer": ("write_metrics_batch", "write_metric_history_batch")}


@pytest.fixture(autouse=True)
def _restore_real_module_attrs():
    """install_stub mutates a module that is ALREADY imported (e.g. the real app.db) instead of replacing it, so a
    stub installed here would leak into every later test -- put the real attributes back afterwards."""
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


# ── catalogue shape ──────────────────────────────────────────────────────────────────────────────────────────────

def _collector():
    install_stub("app.db", get_connection=lambda: None)
    install_stub("app.credentials", load_credential=lambda a: "{}")
    install_stub("google.cloud.monitoring_v3", MetricsQueryResult=object)
    install_stub("google.oauth2.service_account", Credentials=object())
    install_stub("app.collector.metrics_writer", write_metrics_batch=lambda r: None,
                 write_metric_history_batch=lambda r: None)
    install_stub("app.providers.gcp.metrics_extended", EXTENDED_RESOLVERS={})
    return load_module("app/providers/gcp/metrics_collector.py")


def _all_types():
    """{metric type the collector actually queries: (service, catalogue row)}"""
    mod = _collector()
    return {mod.metric_type_for(svc, ns, m[0]): (svc, m) for svc, (_d, ns, _c, ms) in CURATED.items() for m in ms}


def test_metric_type_is_unique_except_the_unresolved_persistent_disk_service():
    """gce_persistent_disk repeats compute_instance's four disk/* metric types under another namespace split. It has
    no resolver (documented gap in metrics_extended.py), so it is never queried -- the only allowed duplicate."""
    seen = {}
    mod = _collector()
    for svc, (_d, ns, _c, ms) in CURATED.items():
        for m in ms:
            t = mod.metric_type_for(svc, ns, m[0])
            if t in seen:
                assert {seen[t], svc} == {"compute_instance", "gce_persistent_disk"}, (t, seen[t], svc)
            seen[t] = svc


def test_cloud_run_and_storage_metric_types_are_the_real_ones():
    types = set(_all_types())
    # real Cloud Monitoring metric types (docs.cloud.google.com/monitoring/api/metrics_gcp_*)
    for t in ("run.googleapis.com/request_count", "run.googleapis.com/request_latencies",
              "run.googleapis.com/container/cpu/utilizations", "run.googleapis.com/container/memory/utilizations",
              "run.googleapis.com/container/instance_count", "run.googleapis.com/container/billable_instance_time",
              "run.googleapis.com/container/startup_latencies",
              "storage.googleapis.com/api/request_count", "storage.googleapis.com/network/sent_bytes_count",
              "storage.googleapis.com/storage/total_bytes", "storage.googleapis.com/storage/object_count",
              "storage.googleapis.com/storage/total_byte_seconds"):
        assert t in types, t
    # the made-up types the old namespaces produced
    for t in ("run.googleapis.com/container/request_count", "run.googleapis.com/container/request_latencies",
              "storage.googleapis.com/storage/api/request_count",
              "storage.googleapis.com/storage/network/sent_bytes_count"):
        assert t not in types, t
    # the catalogue rows keep their (pinned) names; only the queried type differs for the two API/network metrics
    gcs = {m[0] for m in CURATED["gcs_bucket"][3]}
    assert {"total_bytes", "object_count", "total_byte_seconds", "api/request_count", "network/sent_bytes_count"} == gcs


def test_deprecated_and_legacy_metrics_are_not_curated():
    types = set(_all_types())
    for t in ("pubsub.googleapis.com/topic/send_message_operation_count",
              "pubsub.googleapis.com/subscription/pull_ack_message_operation_count",
              "firestore.googleapis.com/document/read_count", "firestore.googleapis.com/document/write_count",
              "firestore.googleapis.com/document/delete_count"):
        assert t not in types, t
    for t in ("pubsub.googleapis.com/topic/send_request_count",
              "pubsub.googleapis.com/subscription/pull_ack_request_count",
              "firestore.googleapis.com/document/read_ops_count", "firestore.googleapis.com/document/write_ops_count",
              "firestore.googleapis.com/document/delete_ops_count"):
        assert t in types, t


def test_units_match_what_the_api_reports():
    types = _all_types()
    unit = lambda t: types[t][1][1]
    assert unit("spanner.googleapis.com/api/request_latencies") == "Seconds"        # API unit: s
    assert unit("spanner.googleapis.com/api/request_count") == "Count/Second"       # API unit: 1/s (a GAUGE rate)
    assert unit("bigquery.googleapis.com/query/execution_times") == "Seconds"       # API unit: s
    assert unit("run.googleapis.com/request_latencies") == "MilliSeconds"           # API unit: ms


def test_summed_not_averaged_across_labels():
    """total_bytes / object_count come once per storage class, instance_count once per state -> summed."""
    types = _all_types()
    for t in ("storage.googleapis.com/storage/total_bytes", "storage.googleapis.com/storage/object_count",
              "run.googleapis.com/container/instance_count"):
        assert types[t][1][2] == "Total", t


def test_directory_does_not_shadow_a_curated_namespace_prefix():
    curated_ns = {v[1] for v in CURATED.values()}
    for _display, ns in DIRECTORY:
        assert ns not in curated_ns, ns


# ── default thresholds ───────────────────────────────────────────────────────────────────────────────────────────

class _TD:
    """Fresh copy of app/threshold_defaults.py: other tests replace DEFAULT_THRESHOLDS on the shared module."""
    def __getattr__(self, name):
        return getattr(load_module("app/threshold_defaults.py"), name)


td = _TD()

ALERTABLE = {
    "cpu/utilization", "memory/utilization", "disk/utilization", "up",
    "mysql/replication/seconds_behind_master", "postgresql/replication/replica_byte_lag",
    "container/cpu/utilizations", "container/memory/utilizations", "request_latencies",
    "cpu/limit_utilization", "memory/limit_utilization", "restart_count",
    "cpu/allocatable_utilization", "memory/allocatable_utilization",
    "num_undelivered_messages", "oldest_unacked_message_age", "total_latencies", "backend_latencies",
    "stats/memory/usage_ratio", "stats/cpu_utilization", "instance/cpu/utilization", "api/request_latencies",
    "nat_allocation_failed", "dropped_sent_packets_count",
}


def test_alertable_gcp_metrics_have_a_real_default():
    curated_names = {m[0] for _s, (_d, _n, _c, ms) in CURATED.items() for m in ms}
    assert ALERTABLE <= curated_names, ALERTABLE - curated_names
    for name in ALERTABLE:
        warn, crit, comp = td.DEFAULT_THRESHOLDS[name]
        assert not td.is_placeholder_threshold(warn, crit, comp), name
        assert comp in (">", "<"), name
        # '>' lines escalate upwards, '<' lines downwards
        assert (crit >= warn) if comp == ">" else (crit <= warn), name


def test_percent_defaults_are_on_the_0_to_100_scale():
    types = _all_types()
    percent_names = {m[0] for _t, (_s, m) in types.items() if m[1] == "Percent"}
    for name in percent_names & set(td.DEFAULT_THRESHOLDS):
        warn, crit, _c = td.DEFAULT_THRESHOLDS[name]
        assert 1 < warn <= 100 and 1 < crit <= 100, (name, warn, crit)


def test_volume_metrics_stay_anomaly_only():
    for name in ("network/received_bytes_count", "network/sent_bytes_count", "disk/read_bytes_count",
                 "total_bytes", "object_count", "container/billable_instance_time",
                 "document/read_ops_count", "send_request_count"):
        assert name not in td.DEFAULT_THRESHOLDS, name


def test_gcp_threshold_keys_do_not_shadow_aws_or_azure_names():
    """A GCP key identical to an AWS / Azure metric name would silently change that cloud's default."""
    from app.aws.metric_catalog_data import CURATED as AWS
    from app.providers.azure.metric_catalog_data import CURATED as AZ
    other = {m[0] for cat in (AWS, AZ) for (_d, _n, _c, ms) in cat.values() for m in ms}
    for name in ALERTABLE:
        assert name not in other, name


# ── collector: scaling ───────────────────────────────────────────────────────────────────────────────────────────

class _Val:
    def __init__(self, v):
        self.double_value = v

        class Pb:
            def WhichOneof(_s, _n):
                return "double_value"
        self._pb = Pb()


class _Pt:
    def __init__(self, v, ts="t"):
        self.value = _Val(v)

        class I:
            end_time = ts
        self.interval = I()


class _Res:
    def __init__(self, labels):
        self.labels = labels


class _Series:
    def __init__(self, labels, values):
        self.resource = _Res(labels)
        self.points = [_Pt(v) for v in values]


class _Cur:
    def __init__(self, enabled, resources):
        self.enabled, self.resources, self._n = enabled, resources, []

    def execute(self, sql, params=None):
        n = " ".join(sql.split())
        if "FROM metric_catalog" in n:
            self._n = self.enabled
        elif "FROM resources" in n:
            self._n = self.resources.get(params[1], [])
        else:
            self._n = []

    def fetchall(self):
        return self._n

    def close(self):
        pass


class _Conn:
    def __init__(self, enabled, resources):
        self.enabled, self.resources = enabled, resources

    def cursor(self, dictionary=True):
        return _Cur(self.enabled, self.resources)

    def close(self):
        pass


def _run(enabled, resources, series):
    written = {"latest": [], "history": []}

    class Client:
        def __init__(self, credentials=None):
            pass

        def list_time_series(self, request):
            return series

    class View:
        FULL = "FULL"

    class Req:
        TimeSeriesView = View

    class Creds:
        def from_service_account_info(self, info, scopes=None):
            return object()

    install_stub("app.db", get_connection=lambda: _Conn(enabled, resources))
    install_stub("app.credentials", load_credential=lambda a: json.dumps({"type": "service_account"}))
    install_stub("google.cloud.monitoring_v3", MetricServiceClient=Client, TimeInterval=lambda d: d,
                 ListTimeSeriesRequest=Req)
    install_stub("google.oauth2.service_account", Credentials=Creds())
    install_stub("app.collector.metrics_writer",
                 write_metrics_batch=lambda rows: written["latest"].extend(rows),
                 write_metric_history_batch=lambda rows: written["history"].extend(rows))
    install_stub("app.providers.gcp.metrics_extended", EXTENDED_RESOLVERS={})
    mod = load_module("app/providers/gcp/metrics_collector.py")
    mod.collect_account_metrics({"id": 1, "project_id": "p"})
    return written


def test_fraction_percent_metric_is_stored_on_a_0_to_100_scale():
    enabled = [{"namespace": "cloudsql.googleapis.com/database", "service": "cloudsql_instance",
                "metric_name": "cpu/utilization"}]
    resources = {"cloudsql_instance": [{"id": 7, "resource_id": "projects/p/instances/prod-db", "tags": None}]}
    # real Cloud SQL series carry database_id = "project:instance"
    series = [_Series({"database_id": "p:prod-db"}, [0.5, 0.25])]
    out = _run(enabled, resources, series)
    assert out["latest"] == [(7, "cpu/utilization", 50.0)]
    assert [h[2] for h in out["history"]] == [50.0, 25.0]


def test_non_percent_metric_is_not_scaled():
    enabled = [{"namespace": "storage.googleapis.com/storage", "service": "gcs_bucket",
                "metric_name": "object_count"}]
    resources = {"gcs_bucket": [{"id": 9, "resource_id": "projects/p/buckets/b", "tags": None}]}
    out = _run(enabled, resources, [_Series({"bucket_name": "b"}, [1234.0])])
    assert out["latest"] == [(9, "object_count", 1234.0)]


def test_cloud_functions_execution_times_are_converted_from_nanoseconds_to_ms():
    # extended resolvers are stubbed empty in _run, so check the pure helper
    install_stub("app.db", get_connection=lambda: None)
    install_stub("app.credentials", load_credential=lambda a: "{}")
    install_stub("google.cloud.monitoring_v3", MetricsQueryResult=object)
    install_stub("google.oauth2.service_account", Credentials=object())
    install_stub("app.collector.metrics_writer", write_metrics_batch=lambda r: None,
                 write_metric_history_batch=lambda r: None)
    install_stub("app.providers.gcp.metrics_extended", EXTENDED_RESOLVERS={})
    mod = load_module("app/providers/gcp/metrics_collector.py")
    assert mod._scale_for("cloudfunctions_function", "execution_times") == 1e-6
    assert mod._scale_for("compute_instance", "cpu/utilization") == 100.0
    assert mod._scale_for("redis_instance", "stats/memory/usage_ratio") == 100.0
    assert mod._scale_for("cloud_run_service", "request_count") == 1.0
    assert mod._scale_for("gcs_bucket", "network/sent_bytes_count") == 1.0
    assert mod._scale_for("unknown_service", "whatever") == 1.0


def test_every_percent_catalogue_metric_is_scaled_and_nothing_else_is():
    install_stub("app.db", get_connection=lambda: None)
    install_stub("app.credentials", load_credential=lambda a: "{}")
    install_stub("google.cloud.monitoring_v3", MetricsQueryResult=object)
    install_stub("google.oauth2.service_account", Credentials=object())
    install_stub("app.collector.metrics_writer", write_metrics_batch=lambda r: None,
                 write_metric_history_batch=lambda r: None)
    install_stub("app.providers.gcp.metrics_extended", EXTENDED_RESOLVERS={})
    mod = load_module("app/providers/gcp/metrics_collector.py")
    for svc, (_d, _ns, _c, ms) in CURATED.items():
        for m in ms:
            scale = mod._scale_for(svc, m[0])
            if (svc, m[0]) in mod._VALUE_SCALE:
                assert scale == mod._VALUE_SCALE[(svc, m[0])]
            elif m[1] == "Percent":
                assert scale == 100.0, (svc, m[0])
            else:
                assert scale == 1.0, (svc, m[0])


def test_rate_aggregation_for_cpu_seconds_metric():
    install_stub("app.db", get_connection=lambda: None)
    install_stub("app.credentials", load_credential=lambda a: "{}")
    install_stub("google.cloud.monitoring_v3", MetricsQueryResult=object)
    install_stub("google.oauth2.service_account", Credentials=object())
    install_stub("app.collector.metrics_writer", write_metrics_batch=lambda r: None,
                 write_metric_history_batch=lambda r: None)
    install_stub("app.providers.gcp.metrics_extended", EXTENDED_RESOLVERS={})
    mod = load_module("app/providers/gcp/metrics_collector.py")
    assert mod._choose_aligner("DELTA", "DOUBLE", "Average", rate=True) == ("ALIGN_RATE", "REDUCE_MEAN")
    # unchanged for everything else
    assert mod._choose_aligner("DELTA", "DOUBLE", "Average") == ("ALIGN_MEAN", "REDUCE_MEAN")
    assert "redis.googleapis.com/stats/cpu_utilization" in mod._RATE_METRIC_TYPES


def test_cloudsql_resolver_accepts_project_prefixed_and_bare_database_id():
    install_stub("app.db", get_connection=lambda: None)
    install_stub("app.credentials", load_credential=lambda a: "{}")
    install_stub("google.cloud.monitoring_v3", MetricsQueryResult=object)
    install_stub("google.oauth2.service_account", Credentials=object())
    install_stub("app.collector.metrics_writer", write_metrics_batch=lambda r: None,
                 write_metric_history_batch=lambda r: None)
    install_stub("app.providers.gcp.metrics_extended", EXTENDED_RESOLVERS={})
    mod = load_module("app/providers/gcp/metrics_collector.py")
    m = {"projects/p/instances/db1": 5}
    assert mod._resolve_cloudsql_instance("p", {"database_id": "p:db1"}, m, {}) == 5
    assert mod._resolve_cloudsql_instance("p", {"database_id": "db1"}, m, {}) == 5
    assert mod._resolve_cloudsql_instance("p", {"database_id": "p:other"}, m, {}) is None


def test_firestore_resolver_uses_database_id_label():
    ext = load_module("app/providers/gcp/metrics_extended.py")
    m = {"projects/p/databases/(default)": 11}
    assert ext._resolve_firestore_database("p", {"database_id": "(default)"}, m, {}) == 11
    assert ext._resolve_firestore_database("p", {"database": "(default)"}, m, {}) == 11      # legacy spelling
    assert ext._resolve_firestore_database("p", {}, m, {}) is None


# ── seed prune ───────────────────────────────────────────────────────────────────────────────────────────────────

def test_prune_catches_a_metric_moved_to_another_namespace():
    install_stub("app.db", get_connection=lambda: None)
    seed = load_module("scripts/seed_multicloud_metric_catalog.py") if False else None
    import importlib.util, pathlib
    path = pathlib.Path(__file__).resolve().parent.parent / "scripts" / "seed_multicloud_metric_catalog.py"
    spec = importlib.util.spec_from_file_location("seed_mc", path)
    seed = importlib.util.module_from_spec(spec)
    install_stub("dotenv", load_dotenv=lambda *a, **k: None)
    spec.loader.exec_module(seed)

    class Cur:
        def __init__(self):
            self.deleted = []
            self._rows = [
                # (id, service, namespace, metric_name, n_sel)
                (1, "cloud_run_service", "run.googleapis.com/container", "request_count", 0),   # old namespace -> stale
                (2, "cloud_run_service", "run.googleapis.com", "request_count", 0),             # current
                (3, "cloud_run_service", "run.googleapis.com/container", "cpu/utilizations", 4),  # stale but selected
            ]

        def execute(self, sql, params=None):
            if sql.lstrip().startswith("DELETE"):
                self.deleted.append(params[0])

        def fetchall(self):
            return self._rows

    cur = Cur()
    curated = {"cloud_run_service": ("Cloud Run", "run.googleapis.com", "core",
                                     [("request_count", "Count", "Total", True, "")])}
    removed, kept = seed.prune_stale_curated(cur, "gcp", curated)
    assert cur.deleted == [1] and removed == 1
    assert kept == [("cloud_run_service", "cpu/utilizations")]
