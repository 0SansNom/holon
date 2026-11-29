"""Whole-ontology versions: every governed change is a numbered snapshot."""

from __future__ import annotations

import uuid

from conftest import _request, ontology_url


def _versions(token: str) -> list[dict]:
    status, versions = _request("GET", ontology_url("/versions"), token=token)
    assert status == 200, versions
    return versions


def _set_display_name(token: str, value: str) -> None:
    status, body = _request(
        "PUT", ontology_url("/linkTypes/SupportTicket.customer"), token=token,
        body={"source_display_name": value},
    )
    assert status == 200, body


def test_a_change_records_one_version_with_its_diff(jdoe_token: str, msmith_token: str) -> None:
    before = _versions(jdoe_token)
    assert before, "a baseline is recorded at startup"
    status, base = _request("GET", ontology_url(f"/versions/{before[0]['version']}"), token=jdoe_token)
    assert status == 200, base
    original = base["snapshot"]["relation_types"]["SupportTicket.customer"]["source_display_name"]
    label = f"Ticket {uuid.uuid4().hex[:6]}"

    _set_display_name(msmith_token, label)
    _set_display_name(msmith_token, label)  # no-op: same content, no new version

    after = _versions(jdoe_token)
    assert after[0]["version"] == before[0]["version"] + 1, after[:2]
    assert after[0]["changes"] == {
        "relation_types": {"added": [], "removed": [], "changed": {"SupportTicket.customer": ["source_display_name"]}},
    }

    new = after[0]["version"]
    status, snapshot = _request("GET", ontology_url(f"/versions/{new}"), token=jdoe_token)
    assert status == 200, snapshot
    assert snapshot["snapshot"]["relation_types"]["SupportTicket.customer"]["source_display_name"] == label
    assert "Customer" in snapshot["snapshot"]["object_types"]

    _set_display_name(msmith_token, original)
    status, diff = _request("GET", ontology_url(f"/versions/{before[0]['version']}/diff/{new + 1}"), token=jdoe_token)
    assert status == 200, diff
    assert "SupportTicket.customer" not in diff["changes"].get("relation_types", {}).get("changed", {}), diff


def test_unknown_version_is_404(jdoe_token: str) -> None:
    status, body = _request("GET", ontology_url("/versions/999999"), token=jdoe_token)
    assert status == 404, body
    status, body = _request("GET", ontology_url("/versions/1/diff/999999"), token=jdoe_token)
    assert status == 404, body


# --- storage, author, restore, concurrency (real Postgres) ---

import asyncio  # noqa: E402
import os  # noqa: E402
import threading  # noqa: E402

import asyncpg  # noqa: E402

from conftest import TENANT_ID  # noqa: E402

KNOWLEDGE_DB_URL = (
    f"postgresql://holon:{os.environ.get('POSTGRES_PASSWORD', 'holon12345')}@localhost:5432/holon_knowledge"
)


def _sql(query: str, *args):
    async def _run():
        conn = await asyncpg.connect(KNOWLEDGE_DB_URL)
        try:
            return await conn.fetchval(query, *args)
        finally:
            await conn.close()

    return asyncio.run(_run())


def _latest(token: str) -> dict:
    return _versions(token)[0]


def test_unchanged_definitions_are_stored_once_and_the_author_is_recorded(msmith_token: str) -> None:
    before = _sql("SELECT COUNT(*) FROM ontology_definition WHERE tenant_id = $1", TENANT_ID)
    _set_display_name(msmith_token, f"Ticket {uuid.uuid4().hex[:6]}")
    after = _sql("SELECT COUNT(*) FROM ontology_definition WHERE tenant_id = $1", TENANT_ID)
    assert after == before + 1
    assert _latest(msmith_token)["actor_urn"] == f"hl:{TENANT_ID}:global:user:msmith"


def test_diff_shows_before_and_after_values(msmith_token: str) -> None:
    first = f"Ticket {uuid.uuid4().hex[:6]}"
    second = f"Ticket {uuid.uuid4().hex[:6]}"
    _set_display_name(msmith_token, first)
    v1 = _latest(msmith_token)["version"]
    _set_display_name(msmith_token, second)
    status, diff = _request("GET", ontology_url(f"/versions/{v1}/diff/{v1 + 1}"), token=msmith_token)
    assert status == 200, diff
    assert diff["changes"]["relation_types"]["changed"]["SupportTicket.customer"] == {
        "source_display_name": {"before": first, "after": second},
    }


def test_restore_brings_back_a_version_and_records_where_it_came_from(msmith_token: str) -> None:
    original = f"Ticket {uuid.uuid4().hex[:6]}"
    _set_display_name(msmith_token, original)
    target = _latest(msmith_token)["version"]
    _set_display_name(msmith_token, f"Ticket {uuid.uuid4().hex[:6]}")

    status, plan = _request("GET", ontology_url(f"/versions/{target}/restore-plan"), token=msmith_token)
    assert status == 200, plan
    assert plan["blockers"] == [] and "relation_types" in plan["changes"], plan

    status, result = _request("POST", ontology_url(f"/versions/{target}/restore"), token=msmith_token)
    assert status == 200, result
    status, relation = _request("GET", ontology_url("/linkTypes/SupportTicket.customer"), token=msmith_token)
    assert relation["source_display_name"] == original, relation
    latest = _latest(msmith_token)
    assert latest["restored_from"] == target, latest


def test_editor_cannot_restore(jdoe_token: str) -> None:
    status, body = _request("POST", ontology_url("/versions/1/restore"), token=jdoe_token)
    assert status == 403, body


def test_restore_is_refused_when_it_would_orphan_user_written_links(msmith_token: str) -> None:
    before = _latest(msmith_token)["version"]
    name = f"SupportTicket.watcher{uuid.uuid4().hex[:6]}"
    status, created = _request(
        "POST", ontology_url("/linkTypes"), token=msmith_token,
        body={
            "name": name, "source_object_type": "SupportTicket", "target_object_type": "Customer",
            "source_property": "customerId", "target_property": f"watched{uuid.uuid4().hex[:6]}",
            "cardinality": "many_to_one",
        },
    )
    assert status in (200, 201), created
    _sql(
        "INSERT INTO relation_link_overlay (tenant_id, relation_urn, source_id, target_id, op, set_by_urn) "
        "VALUES ($1, $2, '1', '1', 'add', 'test') RETURNING 1",
        TENANT_ID, created["urn"],
    )
    status, plan = _request("GET", ontology_url(f"/versions/{before}/restore-plan"), token=msmith_token)
    assert status == 200, plan
    assert any(name in b for b in plan["blockers"]), plan
    status, body = _request("POST", ontology_url(f"/versions/{before}/restore"), token=msmith_token)
    assert status == 409, body

    _sql("DELETE FROM relation_link_overlay WHERE relation_urn = $1 RETURNING 1", created["urn"])
    status, body = _request("POST", ontology_url(f"/versions/{before}/restore"), token=msmith_token)
    assert status == 200, body
    status, _ = _request("GET", ontology_url(f"/linkTypes/{name}"), token=msmith_token)
    assert status == 404


def test_concurrent_writes_each_get_their_own_version(msmith_token: str) -> None:
    start = _latest(msmith_token)["version"]
    labels = [f"Concurrent {i} {uuid.uuid4().hex[:4]}" for i in range(5)]
    statuses: list[int] = []

    def _write(label: str) -> None:
        status, _ = _request(
            "PUT", ontology_url("/linkTypes/SupportTicket.customer"), token=msmith_token,
            body={"source_display_name": label},
        )
        statuses.append(status)

    threads = [threading.Thread(target=_write, args=(label,)) for label in labels]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert statuses == [200] * 5, statuses

    recorded = [v for v in _versions(msmith_token) if v["version"] > start]
    assert sorted(v["version"] for v in recorded) == list(range(start + 1, start + 6)), recorded
    status, relation = _request("GET", ontology_url("/linkTypes/SupportTicket.customer"), token=msmith_token)
    status, latest = _request("GET", ontology_url(f"/versions/{start + 5}"), token=msmith_token)
    snapshot_label = latest["snapshot"]["relation_types"]["SupportTicket.customer"]["source_display_name"]
    assert relation["source_display_name"] == snapshot_label
