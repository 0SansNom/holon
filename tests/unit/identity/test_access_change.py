"""Shared workspace/project grant tail, and workspace listing fallback."""

from __future__ import annotations

import asyncio
import importlib
import os
import sys
import types
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

# Identity Pydantic models use PEP 604 unions (`str | None`); CI runs 3.11+.
if sys.version_info < (3, 10):
    pytest.skip("identity deps models need Python 3.10+", allow_module_level=True)

os.environ.setdefault("HOLON_TENANT_ID", "acme")
os.environ.setdefault("HOLON_WORKSPACE_ID", "main")
os.environ.setdefault("HOLON_JWT_SECRET", "unit-test-jwt-secret-must-be-long")
os.environ.setdefault("HOLON_DB_URL", "postgresql://localhost/identity")
os.environ.setdefault("HOLON_SPICEDB_URL", "http://localhost:8443")
os.environ.setdefault("HOLON_SPICEDB_PRESHARED_KEY", "test")
os.environ.setdefault("HOLON_SPICEDB_SCHEMA_PATH", "schema.zed")
os.environ.setdefault("HOLON_OPA_URL", "http://localhost:8181")
os.environ.setdefault("HOLON_KAFKA_BOOTSTRAP", "localhost:9092")

REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO / "libs"))
sys.path.insert(0, str(REPO / "services" / "identity"))

from holon_common import HolonError, Principal  # noqa: E402
from app import access_ops, deps  # noqa: E402

# Load directory without `routers/__init__.py` (that pulls auth Form routes and
# needs python-multipart, which unit CI may not have installed yet).
_routers = types.ModuleType("app.routers")
_routers.__path__ = [str(REPO / "services" / "identity" / "app" / "routers")]
sys.modules.setdefault("app.routers", _routers)
directory = importlib.import_module("app.routers.directory")


def _principal(urn: str, type_: str = "user") -> Principal:
    return Principal(urn=urn, type=type_, tenant_id="acme", display_name=urn.rsplit(":", 1)[-1])


def _install_runtime() -> MagicMock:
    conn = MagicMock()
    tx = AsyncMock()
    tx.__aenter__.return_value = None
    tx.__aexit__.return_value = False
    conn.transaction = MagicMock(return_value=tx)
    acquire = AsyncMock()
    acquire.__aenter__.return_value = conn
    acquire.__aexit__.return_value = False
    pool = MagicMock()
    pool.acquire = MagicMock(return_value=acquire)
    pool.fetch = AsyncMock(return_value=[])
    authz = MagicMock()
    authz.write_relationship = AsyncMock()
    authz.delete_relationship = AsyncMock()
    authz.read_relationships = AsyncMock(return_value=[])
    deps.pool = pool
    deps.authz = authz
    return authz


def test_project_grant_writes_relationship_event_and_audit(monkeypatch) -> None:
    authz = _install_runtime()
    audits: list[dict] = []
    enqueued: list = []

    monkeypatch.setattr(access_ops, "emit_audit", lambda **kwargs: audits.append(kwargs))

    async def capture_enqueue(_conn, event) -> None:
        enqueued.append(event)

    monkeypatch.setattr(access_ops.outbox, "enqueue", capture_enqueue)
    actor = _principal("hl:acme:global:user:admin")
    target = _principal("hl:acme:global:user:alice")

    asyncio.run(
        access_ops._apply_access_change(
            granted=True,
            target=target,
            resource_type="project",
            resource_urn="hl:acme:main:project:billing",
            relation="viewer",
            actor=actor,
            tenant_id="acme",
        )
    )

    authz.write_relationship.assert_awaited_once()
    authz.delete_relationship.assert_not_awaited()
    authz.read_relationships.assert_awaited()
    assert enqueued[0].event_type == "identity.permission.granted"
    assert enqueued[0].workspace_id == "main"
    assert enqueued[0].payload["resource_type"] == "project"
    assert audits[0]["action"] == "identity.permission.granted"
    assert audits[0]["resource_type"] == "project"
    assert audits[0]["permission"] == "viewer"
    assert audits[0]["reason"] == "granted viewer to hl:acme:global:user:alice"


def test_group_revoke_fans_out_members(monkeypatch) -> None:
    authz = _install_runtime()
    monkeypatch.setattr(access_ops, "emit_audit", lambda **kwargs: None)
    monkeypatch.setattr(access_ops.outbox, "enqueue", AsyncMock())
    actor = _principal("hl:acme:global:user:admin")
    group = _principal("hl:acme:global:group:finance", type_="group")
    from holon_common.spicedb_id import spicedb_object_id

    authz.read_relationships = AsyncMock(return_value=[{
        "relation": "editor",
        "subject": {
            "optionalRelation": "member",
            "object": {"objectType": "principal", "objectId": spicedb_object_id(group.urn)},
        },
    }])

    asyncio.run(
        access_ops._apply_access_change(
            granted=False,
            target=group,
            resource_type="workspace",
            resource_urn="hl:acme:global:workspace:ops",
            relation="editor",
            actor=actor,
            tenant_id="acme",
            workspace_id="ops",
        )
    )

    authz.delete_relationship.assert_awaited_once()
    authz.write_relationship.assert_not_awaited()
    assert authz.read_relationships.await_count >= 1


def test_grant_is_removed_when_the_event_cannot_be_stored(monkeypatch) -> None:
    authz = _install_runtime()
    monkeypatch.setattr(access_ops, "emit_audit", lambda **kwargs: None)

    async def fail(_conn, _event) -> None:
        raise RuntimeError("outbox down")

    monkeypatch.setattr(access_ops.outbox, "enqueue", fail)
    actor = _principal("hl:acme:global:user:admin")
    target = _principal("hl:acme:global:user:alice")

    with pytest.raises(RuntimeError, match="outbox down"):
        asyncio.run(
            access_ops._apply_access_change(
                granted=True,
                target=target,
                resource_type="workspace",
                resource_urn="hl:acme:global:workspace:ops",
                relation="viewer",
                actor=actor,
                tenant_id="acme",
                workspace_id="ops",
            )
        )

    authz.write_relationship.assert_awaited_once()
    authz.delete_relationship.assert_awaited_once()


def test_failed_repeat_grant_keeps_existing_access(monkeypatch) -> None:
    authz = _install_runtime()
    monkeypatch.setattr(access_ops, "emit_audit", lambda **kwargs: None)
    from holon_common.spicedb_id import spicedb_object_id

    target = _principal("hl:acme:global:user:alice")
    authz.read_relationships = AsyncMock(return_value=[
        {"subject": {"object": {"objectType": "user", "objectId": "nope"}}},
        {"subject": {"object": {"objectType": "principal", "objectId": spicedb_object_id(target.urn)}}},
    ])

    async def fail(_conn, _event) -> None:
        raise RuntimeError("outbox down")

    monkeypatch.setattr(access_ops.outbox, "enqueue", fail)

    with pytest.raises(RuntimeError, match="outbox down"):
        asyncio.run(
            access_ops._apply_access_change(
                granted=True,
                target=target,
                resource_type="workspace",
                resource_urn="hl:acme:global:workspace:ops",
                relation="viewer",
                actor=_principal("hl:acme:global:user:admin"),
                tenant_id="acme",
                workspace_id="ops",
            )
        )

    authz.write_relationship.assert_awaited_once()
    authz.delete_relationship.assert_not_awaited()


def test_revoke_of_a_missing_relation_emits_nothing(monkeypatch) -> None:
    authz = _install_runtime()
    enqueued = AsyncMock()
    monkeypatch.setattr(access_ops, "_enqueue_permission_event", enqueued)
    monkeypatch.setattr(access_ops, "emit_audit", lambda **kwargs: (_ for _ in ()).throw(AssertionError("audit")))

    asyncio.run(
        access_ops._apply_access_change(
            granted=False,
            target=_principal("hl:acme:global:user:alice"),
            resource_type="workspace",
            resource_urn="hl:acme:global:workspace:ops",
            relation="viewer",
            actor=_principal("hl:acme:global:user:admin"),
            tenant_id="acme",
            workspace_id="ops",
        )
    )

    authz.delete_relationship.assert_not_awaited()
    enqueued.assert_not_awaited()


def test_provisioned_group_is_a_direct_tenant_member(monkeypatch) -> None:
    authz = _install_runtime()
    monkeypatch.setattr(access_ops, "emit_audit", lambda **kwargs: None)
    monkeypatch.setattr(access_ops.outbox, "enqueue", AsyncMock())

    async def insert(_pool, **_kwargs):
        return {
            "urn": "hl:acme:global:group:finance",
            "type": "group",
            "tenant_id": "acme",
            "display_name": "Finance",
            "on_behalf_of": None,
            "country": None,
            "client_secret": "secret",
        }

    monkeypatch.setattr("app.directory.insert_principal", insert)
    asyncio.run(access_ops.provision_principal(
        tenant_id="acme", type="group", local_name="finance", display_name="Finance",
    ))
    written = authz.write_relationship.await_args.kwargs
    assert written["relation"] == "member"
    assert written["resource_type"] == "tenant"
    assert written["optional_subject_relation"] is None


def test_partial_tenant_grant_records_the_admin_rollback(monkeypatch) -> None:
    from holon_common.spicedb_id import spicedb_object_id

    authz = _install_runtime()
    enqueued: list = []
    audits: list[dict] = []
    founder = _principal("hl:acme:global:user:ada")

    monkeypatch.setattr(access_ops, "emit_audit", lambda **kwargs: audits.append(kwargs))

    async def capture_enqueue(_conn, event) -> None:
        enqueued.append(event)

    monkeypatch.setattr(access_ops.outbox, "enqueue", capture_enqueue)

    async def write(**kwargs):
        if kwargs["relation"] == "member":
            raise RuntimeError("spice")

    async def read(**kwargs):
        if kwargs["relation"] != "admin":
            return []
        return [{
            "subject": {"object": {"objectType": "principal", "objectId": spicedb_object_id(founder.urn)}},
        }]

    authz.write_relationship = AsyncMock(side_effect=write)
    authz.read_relationships = read

    with pytest.raises(RuntimeError, match="spice"):
        asyncio.run(directory._grant_new_tenant("acme", "hl:acme:global:tenant:acme", founder))

    authz.delete_relationship.assert_awaited()
    assert [event.event_type for event in enqueued] == [
        "identity.permission.granted",
        "identity.permission.revoked",
    ]
    assert [item["action"] for item in audits] == [
        "identity.permission.granted",
        "identity.permission.revoked",
    ]


def test_provision_deletes_the_row_when_the_grant_fails(monkeypatch) -> None:
    authz = _install_runtime()
    deps.pool.execute = AsyncMock()

    async def insert(_pool, **_kwargs):
        return {
            "urn": "hl:acme:global:user:ada",
            "type": "user",
            "tenant_id": "acme",
            "display_name": "Ada",
            "on_behalf_of": None,
            "country": None,
        }

    monkeypatch.setattr("app.directory.insert_principal", insert)
    authz.write_relationship = AsyncMock(side_effect=RuntimeError("spice"))

    with pytest.raises(RuntimeError, match="spice"):
        asyncio.run(access_ops.provision_principal(
            tenant_id="acme", type="user", local_name="ada", display_name="Ada",
        ))

    sql = deps.pool.execute.await_args.args[0]
    assert "DELETE FROM principal" in sql


def test_workspaces_list_falls_back_to_caller_tenant_on_403(monkeypatch) -> None:
    principal = _principal("hl:acme:global:user:alice")
    seen: list = []

    async def deny(_principal) -> None:
        raise HolonError.forbidden("PermissionDenied", "no")

    async def listing(_pool, tenant_id):
        seen.append(tenant_id)
        return [{"workspace_id": "main"}]

    monkeypatch.setattr(directory, "_authorize_bootstrap_governance", deny)
    monkeypatch.setattr(directory, "list_workspaces", listing)

    rows = asyncio.run(directory.workspaces_list(tenant_id="other", principal=principal))

    assert rows == [{"workspace_id": "main"}]
    assert seen == ["acme"]


def test_workspaces_list_propagates_authz_outage(monkeypatch) -> None:
    principal = _principal("hl:acme:global:user:alice")

    async def down(_principal) -> None:
        raise HolonError.unavailable("SpiceDbUnavailable", "down")

    monkeypatch.setattr(directory, "_authorize_bootstrap_governance", down)

    with pytest.raises(HolonError) as exc:
        asyncio.run(directory.workspaces_list(principal=principal))
    assert exc.value.status_code == 503
