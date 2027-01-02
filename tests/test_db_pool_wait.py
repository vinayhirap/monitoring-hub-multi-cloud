"""Audit 01-C: a busy DB pool waits briefly, then the API answers 503."""
import asyncio

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from mysql.connector import pooling
from mysql.connector.errors import PoolError

from tests.conftest import load_module


class _Conn:
    def close(self):
        pass


class _Pool:
    def __init__(self, busy_times=0, error="Failed getting connection; pool exhausted", **_):
        self.busy_times, self.error, self.calls = busy_times, error, 0

    def get_connection(self):
        self.calls += 1
        if self.calls <= self.busy_times:
            raise PoolError(self.error)
        return _Conn()


def _load(monkeypatch, wait="1", **pool):
    monkeypatch.setenv("DB_PASSWORD", "x")
    monkeypatch.setenv("DB_POOL_WAIT_SECONDS", wait)
    fake = _Pool(**pool)
    monkeypatch.setattr(pooling, "MySQLConnectionPool", lambda **kw: fake)
    return load_module("app/db.py"), fake


def test_waits_until_a_connection_is_returned(monkeypatch):
    db, pool = _load(monkeypatch, busy_times=3)
    db.get_connection().close()
    assert pool.calls == 4


def test_gives_up_after_the_limit(monkeypatch):
    db, pool = _load(monkeypatch, wait="0.1", busy_times=10_000)
    with pytest.raises(PoolError):
        db.get_connection()
    assert 1 < pool.calls < 20


def test_zero_wait_keeps_the_old_behaviour(monkeypatch):
    db, pool = _load(monkeypatch, wait="0", busy_times=1)
    with pytest.raises(PoolError):
        db.get_connection()
    assert pool.calls == 1


def test_never_sleeps_on_the_event_loop(monkeypatch):
    db, pool = _load(monkeypatch, busy_times=1)

    async def call():
        db.get_connection()

    with pytest.raises(PoolError):
        asyncio.run(call())
    assert pool.calls == 1


def test_other_pool_errors_are_not_retried(monkeypatch):
    db, pool = _load(monkeypatch, busy_times=5, error="something else")
    with pytest.raises(PoolError):
        db.get_connection()
    assert pool.calls == 1


@pytest.mark.parametrize("in_middleware", [False, True])
def test_api_answers_503_with_retry_after(in_middleware):
    errors = load_module("app/errors.py")
    app = FastAPI()
    errors.install(app)

    def busy():
        raise PoolError("Failed getting connection; pool exhausted")

    if in_middleware:
        @app.middleware("http")
        async def mw(request, call_next):
            busy()

    @app.get("/x")
    def x():
        busy()

    r = TestClient(app, raise_server_exceptions=False).get("/x")
    assert r.status_code == 503 and r.headers["Retry-After"] == "2"
    assert r.json()["error"]["code"] == "unavailable"
