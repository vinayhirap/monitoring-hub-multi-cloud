# tests/test_enable_multicloud_env.py
import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _mod():
    spec = importlib.util.spec_from_file_location("enable_env_under_test", ROOT / "scripts" / "enable_multicloud_env.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def test_adds_missing_keys_and_replaces_existing_in_place():
    m = _mod()
    out, acts = m.apply("A=1\nACTUAL_COST_ENABLED=false\n# GCP_BILLING_EXPORT_TABLE=\nB=2\n",
                        {"ACTUAL_COST_ENABLED": "1", "GCP_BILLING_EXPORT_TABLE": "p.d.t"})
    assert acts == {"ACTUAL_COST_ENABLED": "changed", "GCP_BILLING_EXPORT_TABLE": "added"}
    lines = out.splitlines()
    assert lines[:2] == ["A=1", "ACTUAL_COST_ENABLED=1"] and "# GCP_BILLING_EXPORT_TABLE=" in lines   # comment kept
    assert lines[-1] == "GCP_BILLING_EXPORT_TABLE=p.d.t" and out.endswith("\n")


def test_is_idempotent():
    m = _mod()
    out, _ = m.apply("X=1\n", {"ACTUAL_COST_ENABLED": "1"})
    out2, acts = m.apply(out, {"ACTUAL_COST_ENABLED": "1"})
    assert acts == {"ACTUAL_COST_ENABLED": "unchanged"} and out2 == out


def test_cli_writes_a_backup_and_never_touches_other_keys(tmp_path, capsys):
    m = _mod()
    env = tmp_path / ".env"
    env.write_text("DB_PASSWORD=secret\nACTUAL_COST_ENABLED=0\n")
    assert m.main(["--env-file", str(env), "--gcp-billing-table", "`p.d.t`"]) == 0
    text = env.read_text()
    assert "DB_PASSWORD=secret" in text and "ACTUAL_COST_ENABLED=1" in text and "GCP_BILLING_EXPORT_TABLE=p.d.t" in text
    assert len(list(tmp_path.glob(".env.bak.*"))) == 1
    out = capsys.readouterr().out
    assert "secret" not in out and "systemctl restart" in out
    assert m.main(["--env-file", str(env), "--gcp-billing-table", "p.d.t"]) == 0
    assert "no restart needed" in capsys.readouterr().out and len(list(tmp_path.glob(".env.bak.*"))) == 1


def test_dry_run_writes_nothing_and_bad_table_is_refused(tmp_path, capsys):
    m = _mod()
    env = tmp_path / ".env"
    env.write_text("A=1\n")
    assert m.main(["--env-file", str(env), "--dry-run"]) == 0
    assert env.read_text() == "A=1\n" and not list(tmp_path.glob(".env.bak.*"))
    assert m.main(["--env-file", str(env), "--gcp-billing-table", "just_a_table"]) == 2
    assert env.read_text() == "A=1\n"


def test_no_cost_flag_leaves_cost_alone_on_dev(tmp_path):
    m = _mod()
    env = tmp_path / ".env"
    env.write_text("A=1\n")
    assert m.main(["--env-file", str(env), "--no-cost"]) == 0     # nothing to set
    assert env.read_text() == "A=1\n"
