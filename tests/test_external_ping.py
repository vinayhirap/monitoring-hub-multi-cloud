"""Audit 01-B: external "I'm alive" ping."""
import contextlib
import types

import pytest

from tests.conftest import load_module, install_stub

URL = "https://hc-ping.example/secret-id"


def _item(job, status, failures=0):
    return {"job": job, "status": status, "consecutive_failures": failures}


def _report(*items, status="ok"):
    return {"status": status, "problems": [], "items": list(items)}


def _load(monkeypatch, report, send_error=None):
    sent, failed = [], []

    @contextlib.contextmanager
    def beat(job):
        yield types.SimpleNamespace(fail=failed.append)

    mod = load_module("app/collector/external_ping.py")
    fake = types.SimpleNamespace(report=lambda: report, beat=beat)
    pkg = install_stub("app.collector", heartbeat=fake)
    assert pkg.heartbeat is fake

    class _Response:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def urlopen(request, timeout):
        if send_error:
            raise send_error
        sent.append((request.full_url, request.data))
        return _Response()

    monkeypatch.setattr(mod.urllib.request, "urlopen", urlopen)
    return mod, sent, failed


def test_healthy_jobs_ping_the_plain_url(monkeypatch):
    mod, sent, _ = _load(monkeypatch, _report(_item("aws.standard", "ok"), _item("aws.low", "pending")))
    mod.check_and_ping(URL, 0)
    assert sent == [(URL, b"")]


@pytest.mark.parametrize("item", [
    _item("escalation", "stale"), _item("escalation", "stuck"), _item("escalation", "failing", 3)])
def test_unhealthy_job_pings_fail_with_job_names_only(monkeypatch, item):
    mod, sent, _ = _load(monkeypatch, _report(item, status="degraded"))
    mod.check_and_ping(URL, 0)
    assert sent == [(URL + "/fail", b"jobs: escalation")]


def test_single_failure_and_own_failure_do_not_report_down(monkeypatch):
    mod, sent, _ = _load(monkeypatch, _report(_item("escalation", "failing", 2), _item("external_ping", "stale")))
    mod.check_and_ping(URL, 0)
    assert sent == [(URL, b"")]


def test_unreadable_job_table_reports_down_only_on_the_third_check(monkeypatch):
    mod, sent, _ = _load(monkeypatch, _report(status="unknown"))
    count = mod.check_and_ping(URL, 0)
    count = mod.check_and_ping(URL, count)
    assert sent == []
    mod.check_and_ping(URL, count)
    assert sent[0][0] == URL + "/fail"


def test_delivery_failure_is_recorded_without_the_url(monkeypatch, caplog):
    mod, _, failed = _load(monkeypatch, _report(), send_error=OSError(URL))
    mod.check_and_ping(URL, 0)
    assert failed == ["OSError"]
    assert "secret-id" not in caplog.text


def test_plain_http_is_refused(monkeypatch):
    mod, sent, _ = _load(monkeypatch, _report())
    with pytest.raises(ValueError):
        mod.send("http://example/x", [])
    assert sent == []
