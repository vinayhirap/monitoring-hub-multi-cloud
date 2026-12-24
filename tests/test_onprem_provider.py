"""On-Prem provider: the guards that keep AWS code away from on-prem rows, and two regressions."""
import importlib
import pathlib
import re

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]


def _src(path):
    return (ROOT / path).read_text(encoding="utf-8-sig")


def test_watchdog_imports_only_names_the_classifier_has():
    # it imported IGNORE / UNKNOWN after they were removed, so no host-offline alert could be raised
    classifier = importlib.import_module("app.environment_classifier")
    lines = re.findall(r"from app\.environment_classifier import (.+)", _src("app/collector/host_agent_watchdog.py"))
    assert lines
    for line in lines:
        for name in line.split(","):
            assert hasattr(classifier, name.strip()), name


@pytest.mark.parametrize("path", ["app/collector/discovery_ec2.py", "app/aws/cloudtrail_collector.py",
                                  "app/aws/describe_polling.py"])
def test_aws_only_loops_filter_by_provider(path):
    for clause in re.findall(r"WHERE status = 'active'[^\n]*", _src(path)):
        assert "provider = 'aws'" in clause


def test_boto3_choke_point_refuses_non_aws_rows():
    assert 'if (account.get("provider") or "aws") != "aws":' in _src("app/aws/sts.py")


def test_migration_covers_every_cloud_enum_and_seeds_server_metrics():
    sql = _src("db/migrations/143_onprem_provider.sql")
    for table in ("aws_accounts", "metric_catalog", "access_scopes", "group_policies", "rbac_scopes",
                  "rbac_service_catalog"):
        assert re.search(rf"ALTER TABLE {table}\s+MODIFY", sql), table
    for metric in ("host_cpu_percent", "mem_used_percent", "disk_used_percent"):
        assert f"'{metric}'" in sql
