# tests/test_gcp_readiness.py
"""
GCP readiness audit (2026-12), Patch C: provider preflight, the live readiness script's offline logic, and the
runbook. Mirrors tests/test_azure_readiness.py.
"""
import importlib.util
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import app.providers.gcp.provider  # noqa: E402,F401  (load the REAL packages before install_stub can create bare ones)
import app.providers.gcp.metric_catalog_data  # noqa: E402,F401
from tests.conftest import load_module, install_stub  # noqa: E402

_STUBBED = {"app.db": ("get_connection",), "app.credentials": ("load_credential",)}


@pytest.fixture(autouse=True)
def _restore_real_module_attrs():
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


def _script():
    install_stub("app.db", get_connection=lambda: None)
    install_stub("app.credentials", load_credential=lambda a: None)
    install_stub("dotenv", load_dotenv=lambda *a, **k: None)
    install_stub("app.collector.metrics_writer", write_metrics_batch=lambda r: None,
                 write_metric_history_batch=lambda r: None)
    install_stub("app.providers.gcp.metrics_extended", EXTENDED_RESOLVERS={})
    spec = importlib.util.spec_from_file_location("gcp_readiness_check_t", ROOT / "scripts" / "gcp_readiness_check.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# ── catalogue diff ───────────────────────────────────────────────────────────────────────────────────────────────

def _full_db_rows():
    from app.providers.gcp.metric_catalog_data import CURATED, DIRECTORY, directory_service_key
    rows = [{"service": s, "namespace": v[1], "metric_name": m[0], "category": v[2]}
            for s, v in CURATED.items() for m in v[3]]
    curated_ns = {v[1] for v in CURATED.values()}
    rows += [{"service": directory_service_key(ns), "namespace": ns, "metric_name": "", "category": "directory"}
             for _n, ns in DIRECTORY if ns not in curated_ns]
    return rows


def test_catalog_diff_is_clean_when_db_equals_code():
    sc = _script()
    assert sc.catalog_diff(_full_db_rows()) == ([], [], [], [])


def test_catalog_diff_flags_a_moved_namespace_a_missing_row_and_a_stale_directory_row():
    sc = _script()
    rows = _full_db_rows()
    victim = next(r for r in rows if r["service"] == "cloud_run_service" and r["metric_name"] == "request_count")
    rows.remove(victim)
    rows.append(dict(victim, namespace="run.googleapis.com/container"))              # the pre-fix namespace
    rows.append({"service": "oldsvc", "namespace": "old.googleapis.com/x", "metric_name": "", "category": "directory"})
    stale_c, missing_c, stale_d, missing_d = sc.catalog_diff(rows)
    assert stale_c == [("cloud_run_service", "run.googleapis.com/container", "request_count")]
    assert missing_c == [("cloud_run_service", "run.googleapis.com", "request_count")]
    assert stale_d == [("oldsvc", "old.googleapis.com/x")] and missing_d == []


# ── unit expectations ────────────────────────────────────────────────────────────────────────────────────────────

def test_unit_expectations_match_the_collector_conversions():
    sc = _script()
    f = sc.expected_descriptor_unit_ok
    assert f("compute_instance", "cpu/utilization", "Percent", "1")[0]
    assert f("cloud_run_service", "container/cpu/utilizations", "Percent", "10^2.%")[0]
    assert not f("compute_instance", "cpu/utilization", "Percent", "%")[0]           # 0-100 already -> would be x100 twice
    assert f("redis_instance", "stats/cpu_utilization", "Percent", "s{CPU}")[0]
    assert not f("redis_instance", "stats/cpu_utilization", "Percent", "1")[0]
    assert f("cloudfunctions_function", "execution_times", "MilliSeconds", "ns")[0]
    assert not f("cloudfunctions_function", "execution_times", "MilliSeconds", "ms")[0]
    assert f("gcs_bucket", "total_bytes", "Bytes", "By")[0]                          # unit-agnostic metrics always pass


def test_script_keeps_the_connection_closed_and_exits_nonzero_on_fail():
    src = (ROOT / "scripts" / "gcp_readiness_check.py").read_text(encoding="utf-8")
    assert "conn.close()" in src and "finally:" in src
    assert "return 1 if FAILS else 0" in src and "sys.exit(main())" in src
    assert "INSERT" not in src and "UPDATE " not in src and "DELETE" not in src.replace("DELETE_", "")   # read-only


# ── preflight ────────────────────────────────────────────────────────────────────────────────────────────────────

class _Cur:
    def __init__(self, n):
        self.n = n

    def execute(self, *a, **k):
        pass

    def fetchone(self):
        return (self.n,)

    def close(self):
        pass


class _Conn:
    def __init__(self, n):
        self.n = n

    def cursor(self):
        return _Cur(self.n)

    def close(self):
        pass


def _provider(monkeypatch, seeded):
    install_stub("app.db", get_connection=lambda: _Conn(seeded))
    install_stub("app.credentials", load_credential=lambda a: None)
    from app.providers.gcp.provider import GCPProvider
    return GCPProvider()


def test_preflight_warns_when_catalogue_is_empty_and_never_raises(monkeypatch):
    p = _provider(monkeypatch, 0)
    out = p.preflight({"project_id": "p", "service_account_key": "not json"})
    assert any("metric catalog is empty" in w and "seed_multicloud_metric_catalog" in w for w in out)
    assert any("Preflight could not run" in w for w in out)           # bad key reported, not raised


def test_preflight_warns_on_partial_seed(monkeypatch):
    p = _provider(monkeypatch, 10)
    out = p.preflight({"project_id": "p", "service_account_key": "x"})
    assert any("10 of" in w and "re-run" in w for w in out)


def test_preflight_clean_when_everything_is_reachable(monkeypatch):
    from app.providers.gcp.metric_catalog_data import CURATED
    p = _provider(monkeypatch, sum(len(v[3]) for v in CURATED.values()))

    class Creds:
        @staticmethod
        def from_service_account_info(info, scopes=None):
            return object()
    install_stub("google.oauth2.service_account", Credentials=Creds)

    class Req:
        def execute(self):
            return {"services": [{"config": {"name": a}, "state": "ENABLED"} for a, _w in p.REQUIRED_APIS]}

    class Svc:
        def batchGet(self, parent, names):
            return Req()

    class Su:
        def services(self):
            return Svc()
    install_stub("googleapiclient.discovery", build=lambda *a, **k: Su())

    class MC:
        def __init__(self, credentials=None):
            pass

        def list_metric_descriptors(self, request=None):
            return iter([])
    install_stub("google.cloud.monitoring_v3", MetricServiceClient=MC)

    class AC:
        def __init__(self, credentials=None):
            pass

        def list_assets(self, request=None):
            return iter([])
    install_stub("google.cloud.asset_v1", AssetServiceClient=AC,
                 ListAssetsRequest=lambda **k: k, ContentType=type("CT", (), {"RESOURCE": 1}))
    assert p.preflight({"project_id": "p", "service_account_key": json.dumps({"type": "service_account"})}) == []


def test_preflight_names_each_missing_api_and_permission(monkeypatch):
    from app.providers.gcp.metric_catalog_data import CURATED
    p = _provider(monkeypatch, sum(len(v[3]) for v in CURATED.values()))

    class Creds:
        @staticmethod
        def from_service_account_info(info, scopes=None):
            return object()
    install_stub("google.oauth2.service_account", Credentials=Creds)

    class Req:
        def execute(self):
            return {"services": [{"config": {"name": "monitoring.googleapis.com"}, "state": "ENABLED"},
                                 {"config": {"name": "cloudasset.googleapis.com"}, "state": "DISABLED"}]}

    class Svc:
        def batchGet(self, parent, names):
            return Req()

    class Su:
        def services(self):
            return Svc()
    install_stub("googleapiclient.discovery", build=lambda *a, **k: Su())

    class MC:
        def __init__(self, credentials=None):
            pass

        def list_metric_descriptors(self, request=None):
            raise PermissionError("403 monitoring.metricDescriptors.list denied")
    install_stub("google.cloud.monitoring_v3", MetricServiceClient=MC)

    class AC:
        def __init__(self, credentials=None):
            pass

        def list_assets(self, request=None):
            raise PermissionError("403 cloudasset.assets.listResource denied")
    install_stub("google.cloud.asset_v1", AssetServiceClient=AC,
                 ListAssetsRequest=lambda **k: k, ContentType=type("CT", (), {"RESOURCE": 1}))
    out = p.preflight({"project_id": "p", "service_account_key": json.dumps({"type": "service_account"})})
    joined = " | ".join(out)
    assert "cloudasset.googleapis.com is not enabled" in joined and "gcloud services enable cloudasset.googleapis.com" in joined
    assert "cloudresourcemanager.googleapis.com is not enabled" in joined       # absent from the response == not enabled
    assert "roles/monitoring.viewer" in joined and "roles/cloudasset.viewer" in joined


# ── wiring ───────────────────────────────────────────────────────────────────────────────────────────────────────

def test_test_gcp_credentials_returns_preflight_warnings_and_the_ui_shows_them():
    acc = (ROOT / "app" / "api" / "admin" / "accounts.py").read_text(encoding="utf-8")
    gcp = acc.split("def test_gcp_credentials", 1)[1].split("@router.post", 1)[0]
    assert 'get_provider("gcp").preflight(' in gcp and 'result["warnings"]' in gcp
    ui = (ROOT / "frontend" / "src" / "pages" / "AccountOnboarding.jsx").read_text(encoding="utf-8")
    gcp_ui = ui.split('provider === "gcp"', 1)[1].split("} catch (err)", 1)[0]
    assert "r.warnings" in gcp_ui


def test_directory_service_key_is_shared_by_seed_and_script():
    seed = (ROOT / "scripts" / "seed_multicloud_metric_catalog.py").read_text(encoding="utf-8")
    assert "directory_key_fn=gcp_directory_service_key" in seed
    from app.providers.gcp.metric_catalog_data import directory_service_key
    assert directory_service_key("dns.googleapis.com/managed_zone") == "dns"
    assert directory_service_key("kubernetes.io/pod") == "kubernetes"


def test_runbook_exists_and_documents_the_essentials():
    doc = (ROOT / "docs" / "GCP_ONBOARDING_READINESS.md").read_text(encoding="utf-8")
    for needle in ("seed_multicloud_metric_catalog.py", "gcloud iam service-accounts create",
                   "roles/monitoring.viewer", "roles/cloudasset.viewer", "roles/viewer",
                   "gcloud services enable", "gcp_readiness_check.py", "GCP_DISCOVERY_INTERVAL_SECONDS",
                   "Known limits"):
        assert needle in doc, needle


# ── the no-account path of the script, end to end (this is the only part dev can run) ───────────────────────────

class _ScriptCur:
    """Cursor for the offline path: no active GCP account, metric_catalog equal to the code."""
    def __init__(self, rows):
        self.rows, self._out = rows, []

    def execute(self, sql, params=None):
        n = " ".join(sql.split())
        self._out = self.rows if "FROM metric_catalog" in n else []

    def fetchall(self):
        return self._out


def test_offline_path_runs_to_completion_and_exits_zero_when_db_matches_code(capsys):
    sc = _script()
    rc = sc._run(_ScriptCur(_full_db_rows()), [])
    out = capsys.readouterr().out
    assert rc == 0 and "CATALOGUE OK" in out and "FAIL" not in out
    # the shared-type line (gce_persistent_disk repeats compute_instance's disk metrics) must be OK, not a crash or FAIL
    assert "metric types shared by two services" in out


def test_offline_path_exits_one_on_a_stale_curated_row(capsys):
    sc = _script()
    sc.FAILS = 0
    rows = _full_db_rows() + [{"service": "cloud_run_service", "namespace": "run.googleapis.com/container",
                               "metric_name": "request_count", "category": "core"}]
    assert sc._run(_ScriptCur(rows), []) == 1
    assert "stale curated rows in DB" in capsys.readouterr().out
