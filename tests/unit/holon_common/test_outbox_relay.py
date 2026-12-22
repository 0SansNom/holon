"""Outbox relay purges published rows past the retention."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager

import pytest

from holon_common import outbox


class _Conn:
    def __init__(self, rows: list[dict]) -> None:
        self.rows = rows
        self.queries: list[str] = []
        self.published: list[int] = []
        self.delete_results: list[int] = []

    @asynccontextmanager
    async def _tx(self):
        yield

    def transaction(self):
        return self._tx()

    async def fetch(self, query: str, *args):
        self.queries.append(query)
        return self.rows[: args[0]]

    async def execute(self, query: str, *args):
        self.queries.append(query)
        if query.startswith("UPDATE"):
            self.published.append(args[0])
            return "UPDATE 1"
        return f"DELETE {self.delete_results.pop(0)}"


class _Producer:
    def __init__(self, fail_on: set[str] | None = None) -> None:
        self.sent: list[str] = []
        self.fail_on = fail_on or set()

    async def publish(self, envelope) -> None:
        if envelope.event_id in self.fail_on:
            raise ConnectionError("broker down")
        self.sent.append(envelope.event_id)


def test_purge_deletes_in_batches_until_short() -> None:
    conn = _Conn([])
    conn.delete_results = [2, 1]
    assert asyncio.run(outbox.purge_published(conn, retention_hours=1, batch=2)) == 3
    assert all("published_at <" in q for q in conn.queries)


def test_relay_forever_purges_after_draining(monkeypatch) -> None:
    purged: list[float] = []

    async def fake_purge(conn, *, retention_hours):
        purged.append(retention_hours)
        return 0

    class _Stop(Exception):
        pass

    async def fake_sleep(seconds):
        raise _Stop

    class _Tx:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            return False

    class _Empty:
        def transaction(self):
            return _Tx()

        async def fetchrow(self, sql):
            return None

    class _Pool:
        @asynccontextmanager
        async def _acquire(self):
            yield _Empty()

        def acquire(self):
            return self._acquire()

    monkeypatch.setenv("HOLON_OUTBOX_RETENTION_HOURS", "24")
    monkeypatch.setattr(outbox, "purge_published", fake_purge)
    monkeypatch.setattr(outbox.asyncio, "sleep", fake_sleep)
    with pytest.raises(_Stop):
        asyncio.run(outbox.relay_forever(_Pool(), _Producer()))
    assert purged == [24.0]
