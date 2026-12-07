# tests/test_cloud_stack_check.py
"""
scripts/cloud_stack_check.py: the Azure + GCP stack check run before onboarding. DB logic is tested with a fake cursor;
the SDK list is pinned against what the provider code actually imports, so it cannot drift.
"""
import importlib.util
import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import app.providers.gcp.metric_catalog_data  # noqa: E402,F401  (load the REAL app package before any stub)
import app.providers.azure.metric_catalog_data  # noqa: E402,F401
import types  # noqa: E402


@pytest.fixture(autouse=True)
def _isolated_db_and_credentials(monkeypatch):
    """The real app.db opens a MySQL pool on import, so give app.credentials a throw-away app.db, and remove both
    again afterwards so no other test ever sees them."""
    had_db, had_cred = "app.db" in sys.modules, "app.credentials" in sys.modules
    if not had_db:
        fake = types.ModuleType("app.db")
        fake.get_connection = lambda: None
        monkeypatch.setitem(sys.modules, "app.db", fake)
    import app.credentials  # noqa: F401
    yield
    if not had_cred:
        sys.modules.pop("app.credentials", None)
        if hasattr(sys.modules.get("app"), "credentials"):
            delattr(sys.modules["app"], "credentials")


def _script():
    spec = importlib.util.spec_from_file_location("cloud_stack_check_under_test", ROOT / "scripts" / "cloud_stack_check.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    mod.FAILS = 0
    return mod


class _Cur:
    """Answers the script's queries from a dict keyed by a distinctive SQL fragment."""
    def __init__(self, answers):
        self.answers, self._out = answers, []

    def execute(self, sql, params=None):
        n = " ".join(sql.split())
        for frag, rows in self.answers:
            if frag in n:
                self._out = rows
                return
        self._out = []

    def fetchall(self):
        return self._out

    def fetchone(self):
        return self._out[0] if self._out else None


def _all_columns():
    sc = _script()
    rows = []
    for t, cols in sc.REQUIRED_COLUMNS.items():
        for c in cols:
            ty = "enum('aws','azure','gcp')" if c == "provider" else "varchar(10)"
            rows.append({"table_name": t, "column_name": c, "column_type": ty})
    return rows


def test_sdk_list_covers_every_azure_and_gcp_module_the_code_imports():
    sc = _script()
    listed = {m for mods in sc.SDK_MODULES.values() for m in mods}
    imported = set()
    for path in [*(ROOT / "app" / "providers" / "azure").glob("*.py"), *(ROOT / "app" / "providers" / "gcp").glob("*.py"),
                 ROOT / "app" / "collector" / "cspm.py", ROOT / "app" / "cloud_cost.py"]:
        src = path.read_text()
        for m in re.finditer(r"^\s*from (google\.cloud|azure\.[a-z.]+|google\.oauth2|googleapiclient)(?:\.([a-z_0-9.]+))?"
                             r" import ([A-Za-z_0-9, ]+)", src, re.M):
            base, sub, names = m.groups()
            if base == "google.cloud" and not sub:
                for n in names.split(","):
                    n = n.strip().split(" as ")[0].strip()
                    if n.endswith(("_v1", "_v2", "_v3", "_v4", "bigquery")) or n in ("storage",):
                        imported.add(f"google.cloud.{n}")
            else:
                imported.add(base if not sub else f"{base}.{sub}")
    # a listed module may be a parent of an import (azure.mgmt.resourcegraph.models -> azure.mgmt.resourcegraph)
    uncovered = {i for i in imported if not any(i == l or i.startswith(l + ".") or l.startswith(i + ".") or l.startswith(i)
                                                 for l in listed)}
    assert not uncovered, uncovered


def test_schema_check_passes_when_columns_and_enums_are_there(capsys):
    sc = _script()
    sc.check_schema(_Cur([("information_schema.columns", _all_columns())]))
    assert sc.FAILS == 0, capsys.readouterr().out


def test_schema_check_accepts_upper_case_keys_as_mysql_8_returns_them(capsys):
    sc = _script()
    rows = [{k.upper(): v for k, v in r.items()} for r in _all_columns()]
    sc.check_schema(_Cur([("information_schema.columns", rows)]))
    assert sc.FAILS == 0, capsys.readouterr().out


def test_schema_check_fails_on_missing_column_and_on_enum_without_gcp(capsys):
    sc = _script()
    rows = [r for r in _all_columns() if not (r["table_name"] == "resources" and r["column_name"] == "last_seen_at")]
    for r in rows:
        if r["table_name"] == "metric_catalog" and r["column_name"] == "provider":
            r["column_type"] = "enum('aws','azure')"
    sc.check_schema(_Cur([("information_schema.columns", rows)]))
    out = capsys.readouterr().out
    assert sc.FAILS == 2 and "last_seen_at" in out and "no ['gcp']" in out


def test_migrations_check_reports_unapplied_files(capsys):
    sc = _script()
    files = sorted(p.name for p in (ROOT / "db" / "migrations").glob("*.sql") if not p.name.endswith("_rollback.sql"))
    sc.check_migrations(_Cur([("schema_migrations", [{"filename": f} for f in files])]))
    assert sc.FAILS == 0
    sc.check_migrations(_Cur([("schema_migrations", [{"filename": f} for f in files[:-2]])]))
    assert sc.FAILS == 1 and files[-1] in capsys.readouterr().out


def test_catalogue_check_compares_row_counts_with_the_code(capsys):
    sc = _script()
    want, _ = sc._catalogue_counts()
    sc.check_catalogue(_Cur([("FROM metric_catalog", [{"provider": "gcp", "n": want["gcp"]}, {"provider": "azure", "n": want["azure"]}])]))
    assert sc.FAILS == 0
    sc.check_catalogue(_Cur([("FROM metric_catalog", [{"provider": "gcp", "n": want["gcp"]}])]))
    assert sc.FAILS == 1 and "azure: 0 rows" in capsys.readouterr().out


def test_accounts_check_flags_enabled_metrics_without_a_threshold_row(capsys, monkeypatch):
    sc = _script()
    import app.credentials as creds
    monkeypatch.setattr(creds, "load_credential", lambda i: "secret")
    acct = {"id": 7, "account_name": "g", "account_id": "p", "provider": "gcp", "tenant_id": None, "subscription_id": None,
            "client_id": None, "project_id": "p", "service_account_email": "a@b", "credential_ref": "r",
            "default_region": "asia-south1", "status": "active"}

    class Cur(_Cur):
        def fetchone(self):
            n = self._last
            if "FROM resources WHERE" in n: return {"n": 3}
            if "enabled=1 AND NOT EXISTS" in n: return {"n": 2}
            if "t.enabled=1 AND NOT EXISTS" in n: return {"n": 0}
            return {"n": 5}

        def execute(self, sql, params=None):
            self._last = " ".join(sql.split())
            super().execute(sql, params)
    sc.check_accounts(Cur([("FROM aws_accounts", [acct])]))
    out = capsys.readouterr().out
    assert sc.FAILS == 1 and "2 enabled metrics have NO threshold row" in out and "stored credential decrypts" in out


def test_accounts_check_fails_when_the_stored_secret_cannot_be_decrypted(capsys, monkeypatch):
    sc = _script()
    import app.credentials as creds

    def boom(i): raise ValueError("bad token")
    monkeypatch.setattr(creds, "load_credential", boom)
    acct = {"id": 1, "account_name": "a", "account_id": "s", "provider": "azure", "tenant_id": "t", "subscription_id": "s",
            "client_id": "c", "project_id": None, "service_account_email": None, "credential_ref": "r",
            "default_region": "centralindia", "status": "active"}

    class Cur(_Cur):
        def fetchone(self): return {"n": 1}
    sc.check_accounts(Cur([("FROM aws_accounts", [acct])]))
    assert sc.FAILS >= 1 and "does not decrypt" in capsys.readouterr().out


def test_no_accounts_is_not_a_failure(capsys):
    sc = _script()
    sc.check_accounts(_Cur([("FROM aws_accounts", [])]))
    assert sc.FAILS == 0 and "no Azure/GCP account onboarded yet" in capsys.readouterr().out


def test_credential_check_round_trips_with_an_env_key(capsys, monkeypatch):
    from cryptography.fernet import Fernet
    monkeypatch.setenv("CREDENTIAL_ENCRYPTION_KEY", Fernet.generate_key().decode())
    sc = _script()
    sc.check_credential_encryption()
    out = capsys.readouterr().out
    assert sc.FAILS == 0 and "round trip encrypt/decrypt works" in out


def test_credential_check_fails_on_a_group_readable_key_file(capsys, monkeypatch, tmp_path):
    from cryptography.fernet import Fernet
    monkeypatch.delenv("CREDENTIAL_ENCRYPTION_KEY", raising=False)
    import app.credentials as creds
    kf = tmp_path / "credential.key"
    kf.write_bytes(Fernet.generate_key())
    kf.chmod(0o644)
    monkeypatch.setattr(creds, "_KEY_FILE", kf)
    sc = _script()
    sc.check_credential_encryption()
    assert sc.FAILS == 1 and "chmod 600" in capsys.readouterr().out


def test_frontend_check_fails_when_the_build_lacks_the_gcp_call(capsys, monkeypatch, tmp_path):
    sc = _script()
    (tmp_path / "frontend" / "dist" / "assets").mkdir(parents=True)
    (tmp_path / "frontend" / "dist" / "assets" / "a.js").write_text("test-azure-credentials subscription_id")
    monkeypatch.setattr(sc, "ROOT", tmp_path)
    sc.check_frontend()
    out = capsys.readouterr().out
    assert "lacks the GCP onboarding call" in out and "lacks the GCP form field" in out
