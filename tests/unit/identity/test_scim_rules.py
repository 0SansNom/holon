"""SCIM booleans, userName round trip and paging."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from app import scim
from holon_common import HolonError


def _request(pool, authz=None):
    return SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(pool=pool, authz=authz)))


def _user(**overrides) -> dict:
    row = {
        "urn": "hl:acme:global:user:jdoe-corp.com",
        "external_id": None,
        "display_name": "J",
        "status": "active",
        "tenant_id": "acme",
        "type": "user",
        "scim_user_name": "jdoe@corp.com",
    }
    row.update(overrides)
    return row


def test_scim_bool_accepts_strings_and_refuses_the_rest() -> None:
    assert scim._scim_bool(False) is False
    assert scim._scim_bool("False") is False
    assert scim._scim_bool(" TRUE ") is True
    for bad in ("no", 0, None):
        with pytest.raises(HolonError) as invalid:
            scim._scim_bool(bad)
        assert invalid.value.status_code == 400


def test_patch_active_reads_string_values() -> None:
    assert scim._active_from_patch({"Operations": [{"op": "Replace", "path": "active", "value": "False"}]}) is False
    assert scim._active_from_patch({"Operations": [{"op": "Replace", "value": {"active": "False"}}]}) is False
    assert scim._active_from_patch({"Operations": [{"op": "Replace", "value": {"active": True}}]}) is True
    assert scim._active_from_patch({"Operations": [{"op": "Replace", "path": "displayName", "value": "x"}]}) is None


def test_user_resource_returns_the_username_the_idp_sent() -> None:
    assert scim._user_resource(_user())["userName"] == "jdoe@corp.com"
    assert scim._user_resource(_user(scim_user_name=None))["userName"] == "jdoe-corp.com"


def test_page_bounds() -> None:
    assert scim._page(None, None) == (0, scim.MAX_RESULTS)
    assert scim._page(0, 5000) == (0, scim.MAX_RESULTS)
    assert scim._page(11, 10) == (10, 10)
    assert scim._page(1, -3) == (0, 0)


def test_list_users_pages_in_sql(monkeypatch) -> None:
    monkeypatch.setenv("HOLON_TENANT_ID", "acme")
    pool = SimpleNamespace(fetchval=AsyncMock(return_value=250), fetch=AsyncMock(return_value=[_user()]))
    body = asyncio.run(scim.list_users(_request(pool), startIndex=201, count=100))
    assert pool.fetch.await_args.args[1:] == ("acme", 100, 200)
    assert body["totalResults"] == 250 and body["startIndex"] == 201 and body["itemsPerPage"] == 1


def test_username_filter_matches_the_stored_username_or_a_legacy_urn(monkeypatch) -> None:
    monkeypatch.setenv("HOLON_TENANT_ID", "acme")
    pool = SimpleNamespace(fetch=AsyncMock(return_value=[_user()]))
    body = asyncio.run(scim.list_users(_request(pool), filter='userName eq "JDoe@corp.com"'))
    sql, *args = pool.fetch.await_args.args
    assert "lower(scim_user_name) = lower($2)" in sql
    assert args == ["acme", "JDoe@corp.com", "hl:acme:global:user:JDoe-corp.com"]
    assert body["Resources"][0]["userName"] == "jdoe@corp.com"


def test_create_user_keeps_the_username_and_refuses_duplicates(monkeypatch) -> None:
    monkeypatch.setenv("HOLON_TENANT_ID", "acme")
    created = {"urn": "hl:acme:global:user:jdoe-corp.com"}
    monkeypatch.setattr(scim, "provision_principal", AsyncMock(return_value=created))
    pool = SimpleNamespace(
        fetchval=AsyncMock(return_value=None), execute=AsyncMock(), fetchrow=AsyncMock(return_value=_user()),
    )
    body = asyncio.run(scim.create_user(_request(pool), {"userName": "jdoe@corp.com"}))
    assert pool.execute.await_args.args[1:] == (created["urn"], "jdoe@corp.com")
    assert body["userName"] == "jdoe@corp.com"

    pool.fetchval = AsyncMock(return_value=1)
    with pytest.raises(HolonError) as conflict:
        asyncio.run(scim.create_user(_request(pool), {"userName": "JDOE@corp.com"}))
    assert conflict.value.status_code == 409


def test_list_groups_can_skip_members(monkeypatch) -> None:
    monkeypatch.setenv("HOLON_TENANT_ID", "acme")
    group = _user(urn="hl:acme:global:group:sales", type="group")
    pool = SimpleNamespace(fetchval=AsyncMock(return_value=1), fetch=AsyncMock(return_value=[group]))
    authz = MagicMock()
    authz.read_relationships = AsyncMock()
    body = asyncio.run(scim.list_groups(_request(pool, authz), excludedAttributes="members"))
    assert "members" not in body["Resources"][0]
    authz.read_relationships.assert_not_awaited()


def test_patch_group_supports_filtered_remove_and_replace_and_ignores_other_attributes(monkeypatch) -> None:
    monkeypatch.setenv("HOLON_TENANT_ID", "acme")
    group = _user(urn="hl:acme:global:group:sales", type="group")
    alice = _user(urn="hl:acme:global:user:alice")
    bob = _user(urn="hl:acme:global:user:bob")
    rows = {group["urn"]: group, alice["urn"]: alice, bob["urn"]: bob}

    async def _fetch_row(_pool, urn):
        return rows.get(urn)

    changes: list[tuple[bool, str]] = []

    async def _apply(*, granted, target, **_kw):
        changes.append((granted, target.urn))

    monkeypatch.setattr(scim, "_fetch_principal_row", _fetch_row)
    monkeypatch.setattr(scim, "_apply_access_change", _apply)
    monkeypatch.setattr(scim, "_group_members", AsyncMock(return_value=[{"value": alice["urn"]}]))

    asyncio.run(
        scim.patch_group(
            _request(MagicMock(), MagicMock()),
            group["urn"],
            {"Operations": [{"op": "remove", "path": f'members[value eq "{alice["urn"]}"]'}]},
        )
    )
    assert changes == [(False, alice["urn"])]

    changes.clear()
    asyncio.run(
        scim.patch_group(
            _request(MagicMock(), MagicMock()),
            group["urn"],
            {"Operations": [{"op": "replace", "path": "members", "value": [{"value": bob["urn"]}]}]},
        )
    )
    assert (False, alice["urn"]) in changes
    assert (True, bob["urn"]) in changes

    changes.clear()
    asyncio.run(
        scim.patch_group(
            _request(MagicMock(), MagicMock()),
            group["urn"],
            {"Operations": [{"op": "replace", "path": "displayName", "value": "x"}, {"op": "replace", "value": {"displayName": "y"}}]},
        )
    )
    assert changes == []

    with pytest.raises(HolonError) as bad:
        asyncio.run(
            scim.patch_group(
                _request(MagicMock(), MagicMock()),
                group["urn"],
                {"Operations": [{"op": "move", "path": "members", "value": [{"value": bob["urn"]}]}]},
            )
        )
    assert bad.value.status_code == 400
