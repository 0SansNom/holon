"""Automation consumers commit their offsets and keep failed events on the DLQ."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO / "libs"))
sys.path.insert(0, str(REPO / "services" / "automation"))

from app import agent_chain_trigger, workflow  # noqa: E402


class _Consumer:
    def __init__(self, events, *, quarantine_ok: bool = True) -> None:
        self.events = events
        self.commits = 0
        self.quarantined: list = []
        self.quarantine_ok = quarantine_ok

    async def start(self) -> None:
        pass

    def __aiter__(self):
        async def _gen():
            for event in self.events:
                yield event
        return _gen()

    async def commit(self) -> None:
        self.commits += 1

    async def quarantine_envelope(self, event, exc) -> bool:
        self.quarantined.append((event, exc))
        return self.quarantine_ok


def _event(event_type: str, payload: dict, event_id: str = "e1"):
    return SimpleNamespace(event_type=event_type, payload=payload, tenant_id="acme", event_id=event_id)


def _chain(depth=0, max_depth=10, **extra):
    return _event(
        "intelligence.agent.session_completed",
        {"chain_trigger": True, "causation_depth": depth, "max_chain_depth": max_depth, **extra},
    )


def test_chain_trigger_commits_every_event_and_quarantines_failures(monkeypatch) -> None:
    spawned: list[dict] = []

    async def spawn(*_args, **kwargs):
        spawned.append(kwargs)
        if kwargs["causation_depth"] == 3:
            raise ValueError("response was not JSON")

    monkeypatch.setattr(agent_chain_trigger, "_spawn_next_session", spawn)
    monkeypatch.setattr(agent_chain_trigger, "emit_audit", lambda **_k: None)
    events = [
        _event("other.event", {}),
        _event("intelligence.agent.session_completed", {"chain_trigger": False}),
        _chain(depth=0),
        _chain(depth=2),
        _chain(depth=10, max_depth=10),
    ]
    consumer = _Consumer(events)
    asyncio.run(agent_chain_trigger.consume_events(
        consumer, intelligence_url="http://i", jwt_secret="s", retry_base_delay=0.0,
    ))
    assert consumer.commits == len(events)
    assert [k["causation_depth"] for k in spawned] == [1, 3]
    assert len(consumer.quarantined) == 1


def test_chain_trigger_refuses_malformed_or_negative_depths(monkeypatch) -> None:
    spawn = AsyncMock()
    monkeypatch.setattr(agent_chain_trigger, "_spawn_next_session", spawn)
    consumer = _Consumer([_chain(depth=-1000000), _chain(depth="1"), _chain(depth=True), _chain(max_depth=None)])
    asyncio.run(agent_chain_trigger.consume_events(consumer, intelligence_url="http://i", jwt_secret="s"))
    spawn.assert_not_awaited()
    assert consumer.commits == 4
    assert agent_chain_trigger._chain_depths({"causation_depth": 1, "max_chain_depth": 99}) == (1, 10)


def _invoked(**payload):
    base = {"action_name": "Customer.closeAccount", "approval_id": 7, "instance_urn": "hl:acme:main:object:Customer/1",
            "edits": {"a": 1}}
    return _event("knowledge.action.invoked", {**base, **payload})


def test_workflow_failure_is_recorded_and_quarantined(monkeypatch) -> None:
    pool = SimpleNamespace(execute=AsyncMock())
    monkeypatch.setattr(workflow, "_fetch_writeback_dataset", AsyncMock(side_effect=RuntimeError("bad payload")))
    consumer = _Consumer([_invoked()])
    asyncio.run(workflow.consume_events(
        pool, consumer, workspace_id="main", connectivity_url="http://c", knowledge_url="http://k", jwt_secret="s",
        retry_base_delay=0.0,
    ))
    assert consumer.commits == 1
    assert len(consumer.quarantined) == 1
    sql, *args = pool.execute.await_args.args
    assert "'failed'" in sql and args[1] == 7

    # Postgres down: the trace row is skipped, the DLQ copy is still made.
    pool.execute = AsyncMock(side_effect=RuntimeError("pool exhausted"))
    down = _Consumer([_invoked()])
    asyncio.run(workflow.consume_events(
        pool, down, workspace_id="main", connectivity_url="http://c", knowledge_url="http://k", jwt_secret="s",
        retry_base_delay=0.0,
    ))
    assert len(down.quarantined) == 1 and down.commits == 1


def test_failure_hook_needs_opt_in_and_is_off_in_production(monkeypatch) -> None:
    monkeypatch.delenv(workflow.FAILURE_HOOK_ENV, raising=False)
    monkeypatch.delenv("HOLON_ENV", raising=False)
    assert workflow.failure_hook_enabled() is False
    monkeypatch.setenv(workflow.FAILURE_HOOK_ENV, "true")
    assert workflow.failure_hook_enabled() is True
    monkeypatch.setenv("HOLON_ENV", "production")
    assert workflow.failure_hook_enabled() is False


def test_sentinel_reason_writes_back_when_hook_is_off(monkeypatch) -> None:
    monkeypatch.delenv(workflow.FAILURE_HOOK_ENV, raising=False)
    notify = AsyncMock()
    monkeypatch.setattr(workflow, "_notify_generic_write_target", notify)
    monkeypatch.setattr(workflow, "emit_audit", lambda **_k: None)
    monkeypatch.setattr(workflow.outbox, "enqueue", AsyncMock())

    class _Acquire:
        async def __aenter__(self):
            return SimpleNamespace(transaction=lambda: _Tx())

        async def __aexit__(self, *_a):
            return False

    class _Tx:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_a):
            return False

    class _Pool:
        def __init__(self):
            self.execute = AsyncMock()
            self.fetchval = AsyncMock(return_value=1)
            self.fetchrow = AsyncMock(return_value=None)

        def acquire(self):
            return _Acquire()

    pool = _Pool()
    asyncio.run(workflow._run_workflow(
        pool, None, None, None, tenant_id="acme", workspace_id="main", approval_id=7,
        action_name="Customer.closeAccount", instance_urn="hl:acme:main:object:Customer/1",
        reason=workflow.WRITEBACK_FAILURE_SENTINEL, dataset_name="customers", instance_id="1",
        connectivity_url="http://c", knowledge_url="http://k", jwt_secret="s",
    ))
    notify.assert_awaited_once()
    assert "completed" in pool.execute.await_args_list[0].args[0]
