# app/db.py
"""
See apply_db_pool_leak_and_leader_election_fix.py's module docstring
for the full incident writeup (Sep 5 2026 pool-exhaustion outage) this
file's leak-guard and larger pool_size were written to fix.
"""
import asyncio
import os
import logging
import time
import weakref
import mysql.connector
from mysql.connector import pooling
from contextlib import contextmanager

logger = logging.getLogger(__name__)

# Raised from 10: with `--workers N` each worker now also holds one
# permanent connection for its leader-election lock (app/collector/
# leader.py), on top of normal request + background-collector traffic.
# Override via DB_POOL_SIZE if you change --workers count.
_POOL_SIZE = int(os.getenv("DB_POOL_SIZE", 20))


# How long a caller waits for a free connection before giving up (audit 01-C). 0 = fail at once.
_POOL_WAIT_SECONDS = float(os.getenv("DB_POOL_WAIT_SECONDS", 3))


def _require_db_password() -> str:
    """DB_PASSWORD must be set in the environment -- deliberately NO
    insecure fallback default, same reasoning as JWT_SECRET in
    app/auth/security.py: a shared/guessable default DB password
    defeats the point of having one."""
    pw = os.getenv("DB_PASSWORD")
    if not pw:
        raise RuntimeError(
            "DB_PASSWORD is not set. Set it in .env -- there is no default."
        )
    return pw


_pool = pooling.MySQLConnectionPool(
    pool_name="monitoring_pool",
    pool_size=_POOL_SIZE,
    pool_reset_session=True,
    host=os.getenv("DB_HOST", "127.0.0.1"),
    port=int(os.getenv("DB_PORT", 3307)),      # 3307 = Docker local, 3306 = EC2 prod
    user=os.getenv("DB_USER", "root"),         # root = Docker local, monitor = EC2 prod
    password=_require_db_password(),
    database=os.getenv("DB_NAME", "monitoring_hub"),
    use_pure=True,
    connection_timeout=10,
)


def _on_event_loop() -> bool:
    try:
        asyncio.get_running_loop()
        return True
    except RuntimeError:
        return False


def _take_from_pool():
    """
    mysql-connector raises "pool exhausted" at once instead of waiting, so a
    short burst became errors. Wait briefly for a connection to come back.

    Never waits on the asyncio event loop thread: sleeping there would freeze
    every request, including the ones that need to finish to free a connection.
    """
    deadline = None
    delay = 0.02
    while True:
        try:
            return _pool.get_connection()
        except mysql.connector.errors.PoolError as exc:
            if "exhausted" not in str(exc):
                raise
            now = time.monotonic()
            if deadline is None:
                if _POOL_WAIT_SECONDS <= 0 or _on_event_loop():
                    raise
                deadline = now + _POOL_WAIT_SECONDS
            if now >= deadline:
                logger.warning(
                    f"DB pool exhausted: no connection free after {_POOL_WAIT_SECONDS:g}s "
                    f"(DB_POOL_SIZE={_POOL_SIZE})"
                )
                raise
            time.sleep(min(delay, deadline - now))
            delay = min(delay * 2, 0.2)


def get_connection():
    """
    Returns a pooled connection with a leak-guard attached: if the
    caller's code path raises before calling .close() (the ~75
    call-sites-without-try/finally audit that motivated this fix),
    the connection is still guaranteed to return to the pool exactly
    once -- either via the caller's own .close() (normal path,
    unaffected) or, failing that, automatically once Python's garbage
    collector reclaims the abandoned connection object. This is a
    BACKSTOP, not a substitute for try/finally at genuinely hot call
    sites (see the specific fixes elsewhere in this patch) -- GC-timing
    recovery is not instant, so it prevents a PERMANENT pool jam
    without guaranteeing low latency under a leak storm.
    """
    conn = _take_from_pool()
    state = {"closed": False}
    original_close = conn.close

    def _guarded_close():
        if state["closed"]:
            return
        state["closed"] = True
        try:
            _finalizer.detach()
        except Exception:
            pass
        original_close()

    conn.close = _guarded_close

    def _finalize():
        if not state["closed"]:
            state["closed"] = True
            logger.warning(
                "DB connection leak auto-recovered by leak-guard "
                "(a code path never called .close() on it) -- this "
                "prevented a permanent pool jam, but the underlying "
                "call site should still be fixed with try/finally."
            )
            try:
                original_close()
            except Exception as e:
                logger.error(f"leak-guard: failed to auto-return connection: {e}")

    _finalizer = weakref.finalize(conn, _finalize)
    return conn


@contextmanager
def get_db_cursor(dictionary: bool = False, commit: bool = True):
    """
    Preferred pattern for ALL NEW CODE: guarantees the connection and
    cursor are released even on exception, and commits/rolls back
    deterministically.

        with get_db_cursor(dictionary=True) as (conn, cursor):
            cursor.execute("SELECT ...")
            rows = cursor.fetchall()

    Set commit=False for read-only call sites if you want to avoid an
    unnecessary commit (harmless either way for pure SELECTs, but
    explicit is cheap).
    """
    conn = get_connection()
    cursor = conn.cursor(dictionary=dictionary)
    try:
        yield conn, cursor
        if commit:
            conn.commit()
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        raise
    finally:
        cursor.close()
        conn.close()
