from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO / "libs"))
sys.path.insert(0, str(REPO / "services" / "automation"))

from app import agent_chain_trigger, workflow  # noqa: E402


class _FakeConsumer:
    def __init__(self, events_list):
        self._events = events_list
        self.commit = AsyncMock()
        self.quarantine_envelope = AsyncMock(return_value=True)

    async def start(self):
        pass

    def __aiter__(self):
        return self._gen()

    async def _gen(self):
        for ev in self._events:
            yield ev


@pytest.mark.unit
def test_agent_chain_trigger_retries_then_quarantines_without_skipping_offsets() -> None:
    ev_other = SimpleNamespace(event_id="e1", event_type="other", tenant_id="acme", payload={})
    ev_retry_ok = SimpleNamespace(
        event_id="e2",
        event_type="intelligence.agent.session_completed",
        tenant_id="acme",
        payload={"chain_trigger": True, "causation_depth": 0, "max_chain_depth": 3},
    )
    ev_fail = SimpleNamespace(
        event_id="e3",
        event_type="intelligence.agent.session_completed",
        tenant_id="acme",
        payload={"chain_trigger": True, "causation_depth": 0, "max_chain_depth": 3},
    )
    consumer = _FakeConsumer([ev_other, ev_retry_ok, ev_fail])
    attempts: dict[str, int] = {}

    async def fake_spawn(*args, **kwargs):
        cid = kwargs["causation_id"]
        attempts[cid] = attempts.get(cid, 0) + 1
        if cid == "e2" and attempts[cid] == 1:
            raise httpx.ConnectError("transient")
        if cid == "e3":
            raise httpx.ConnectError("down")

    with patch.object(agent_chain_trigger, "_spawn_next_session", side_effect=fake_spawn):
        asyncio.run(
            agent_chain_trigger.consume_events(
                consumer,
                intelligence_url="http://intel",
                jwt_secret="secret" * 8,
                max_transient_retries=2,
                retry_base_delay=0.0,
            )
        )

    assert attempts == {"e2": 2, "e3": 3}
    assert consumer.commit.await_count == 3
    consumer.quarantine_envelope.assert_awaited_once()
    assert consumer.quarantine_envelope.await_args.args[0] is ev_fail


@pytest.mark.unit
def test_workflow_sentinel_disabled_in_production(monkeypatch) -> None:
    monkeypatch.setenv("HOLON_ENV", "production")
    pool = MagicMock()
    pool.fetchrow = AsyncMock(return_value=None)
    pool.fetchval = AsyncMock(return_value=1)
    pool.execute = AsyncMock()
    acq = MagicMock()
    acq.__aenter__ = AsyncMock(return_value=MagicMock())
    acq.__aexit__ = AsyncMock(return_value=False)
    tx = MagicMock()
    tx.__aenter__ = AsyncMock(return_value=None)
    tx.__aexit__ = AsyncMock(return_value=False)
    acq.__aenter__.return_value.transaction.return_value = tx
    pool.acquire.return_value = acq

    client = MagicMock()
    breaker = MagicMock()

    with (
        patch.object(workflow, "_notify_generic_write_target", new_callable=AsyncMock) as notify,
        patch.object(workflow, "outbox") as mock_outbox,
    ):
        mock_outbox.enqueue = AsyncMock()
        asyncio.run(
            workflow._run_workflow(
                pool,
                client,
                breaker,
                breaker,
                tenant_id="acme",
                workspace_id="main",
                approval_id=42,
                action_name="Customer.close",
                instance_urn="hl:acme:main:Customer:1",
                reason=workflow.WRITEBACK_FAILURE_SENTINEL,
                dataset_name="customers",
                instance_id="1",
                edits={"status": "closed"},
                connectivity_url="http://conn",
                knowledge_url="http://know",
                jwt_secret="s" * 32,
            )
        )
        notify.assert_awaited_once()


@pytest.mark.unit
def test_workflow_consume_retries_then_quarantines_before_advancing() -> None:
    ev = SimpleNamespace(
        event_id="ev1",
        event_type="knowledge.action.invoked",
        tenant_id="acme",
        payload={
            "action_name": "Customer.edit",
            "approval_id": 99,
            "instance_urn": "hl:acme:main:object:Customer/1",
            "edits": {"a": 1},
        },
    )
    consumer = _FakeConsumer([ev])
    pool = MagicMock()

    with patch.object(
        workflow, "_fetch_writeback_dataset", new_callable=AsyncMock, side_effect=httpx.ReadTimeout("timeout")
    ) as fetch:
        asyncio.run(
            workflow.consume_events(
                pool,
                consumer,
                workspace_id="main",
                connectivity_url="http://conn",
                knowledge_url="http://know",
                jwt_secret="s" * 32,
                max_transient_retries=2,
                retry_base_delay=0.0,
            )
        )

    assert fetch.await_count == 3
    consumer.quarantine_envelope.assert_awaited_once()
    consumer.commit.assert_awaited_once()


@pytest.mark.unit
def test_workflow_write_target_url_quotes_path_segments() -> None:
    client = MagicMock()
    resp = MagicMock()
    resp.raise_for_status = MagicMock()
    client.post = AsyncMock(return_value=resp)

    class _PassBreaker:
        async def call(self, fn):
            return await fn()

    asyncio.run(
        workflow._notify_generic_write_target(
            client,
            _PassBreaker(),
            tenant_id="acme",
            dataset_name="../admin/quiesce?x=1",
            instance_id="a/b",
            edits={},
            connectivity_url="http://conn",
            jwt_secret="s" * 32,
        )
    )
    called_url = client.post.call_args.args[0]
    assert called_url == "http://conn/source/..%2Fadmin%2Fquiesce%3Fx%3D1/a%2Fb/write"
