"""Audit 01-F: WebSocket delivery and close codes."""
import asyncio

from tests.conftest import load_module


class _Ws:
    def __init__(self, hang=False):
        self.hang, self.sent, self.closed = hang, [], None

    async def accept(self):
        pass

    async def send_text(self, message):
        if self.hang:
            await asyncio.sleep(60)
        self.sent.append(message)

    async def close(self, code=1000):
        self.closed = code


def test_a_hung_client_is_dropped_and_does_not_delay_the_others():
    mod = load_module("app/ws/manager.py")
    mod.SEND_TIMEOUT_SECONDS = 0.05
    manager = mod.ConnectionManager()
    slow, fast = _Ws(hang=True), _Ws()

    async def run():
        await manager.connect(slow, "alerts")
        await manager.connect(fast, "alerts")
        await asyncio.wait_for(manager.broadcast("alerts", {"type": "alerts_changed"}), 2)

    asyncio.run(run())
    assert len(fast.sent) == 1 and slow.closed == 1013
    assert manager.connection_count()["alerts"] == 1


def test_account_scope_still_applies():
    manager = load_module("app/ws/manager.py").ConnectionManager()
    mine, other = _Ws(), _Ws()

    async def run():
        await manager.connect(mine, "alerts", {1})
        await manager.connect(other, "alerts", {2})
        await manager.broadcast("alerts", {"account_id": 1})

    asyncio.run(run())
    assert len(mine.sent) == 1 and other.sent == []
