from __future__ import annotations

import ast
import asyncio
import json
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from holon_common import auth, connector_safety, events, outbox, pinned_http

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "libs"))

from holon_osdk.emit_python import emit_python  # noqa: E402
from holon_osdk.emit_typescript import emit_typescript  # noqa: E402
from holon_osdk.schema import (  # noqa: E402
    ActionTypeSchema,
    InterfaceTypeSchema,
    ObjectTypeSchema,
    OntologySchema,
    PropertyType,
    SharedPropertyType,
    ValueType,
)


@pytest.mark.unit
def test_rs256_verify_keys_are_cached(monkeypatch) -> None:
    auth.clear_jwt_verify_keys_cache()
    monkeypatch.setenv("HOLON_JWT_ALG", "RS256")
    monkeypatch.setenv("HOLON_JWT_PUBLIC_KEYS", "vault:secret/jwt#keys")
    calls = 0

    def fake_get_secret(ref: str) -> str:
        nonlocal calls
        calls += 1
        return json.dumps({"k1": "-----BEGIN PUBLIC KEY-----\nABC\n-----END PUBLIC KEY-----"})

    with patch("holon_common.secrets.get_secret", side_effect=fake_get_secret):
        first = auth.load_jwt_verify_keys()
        second = auth.load_jwt_verify_keys()
    assert first == second
    assert calls == 1
    auth.clear_jwt_verify_keys_cache()


@pytest.mark.unit
def test_event_consumer_quarantines_invalid_utf8_and_json() -> None:
    class _Msg:
        def __init__(self, value: bytes) -> None:
            self.value = value

    class _FakeConsumer:
        def __init__(self, msgs):
            self._msgs = msgs

        def __aiter__(self):
            return self._gen()

        async def _gen(self):
            for m in self._msgs:
                yield m

        async def commit(self):
            pass

    dlq = MagicMock()
    dlq.publish = AsyncMock()
    consumer = events.EventConsumer("localhost:9092", ["t"], "g", dlq_producer=dlq)
    consumer._consumer = _FakeConsumer([_Msg(b"\xff\xfe"), _Msg(b"{bad json")])
    consumer.commit = AsyncMock()

    async def _run():
        got = [e async for e in consumer]
        return got

    got = asyncio.run(_run())
    assert got == []
    assert dlq.publish.await_count == 2
    assert consumer.commit.await_count == 2


@pytest.mark.unit
def test_outbox_uses_skip_locked_and_quarantines_invalid_envelope() -> None:
    executed: list[tuple[str, tuple]] = []
    queries: list[str] = []

    class _Tx:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            return False

    class _Conn:
        def __init__(self):
            self.fetched = False

        def transaction(self):
            return _Tx()

        async def fetchrow(self, sql: str):
            queries.append(sql)
            if not self.fetched:
                self.fetched = True
                return {"id": 7, "envelope": json.dumps({"event_type": "bad", "tenant_id": "t1"})}
            return None

        async def execute(self, sql: str, *args):
            executed.append((sql, args))

    class _Acquire:
        def __init__(self, conn):
            self._conn = conn

        async def __aenter__(self):
            return self._conn

        async def __aexit__(self, *_):
            return False

    conn = _Conn()
    pool = MagicMock()
    pool.acquire.return_value = _Acquire(conn)
    producer = MagicMock()
    producer.publish = AsyncMock()
    dlq = MagicMock()
    dlq.publish = AsyncMock()

    async def _run():
        task = asyncio.create_task(outbox.relay_forever(pool, producer, poll_interval=0.05, dlq_producer=dlq))
        await asyncio.sleep(0.08)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(_run())
    assert any("LIMIT 1 FOR UPDATE SKIP LOCKED" in q for q in queries)
    dlq.publish.assert_awaited_once()
    assert any("UPDATE event_outbox SET published_at = now()" in sql and args == (7,) for sql, args in executed)
    producer.publish.assert_not_awaited()


@pytest.mark.unit
def test_load_jwt_secrets_handles_json_secret_ref_with_escaped_newlines(monkeypatch) -> None:
    monkeypatch.setenv("HOLON_JWT_ALG", "RS256")
    monkeypatch.setenv("HOLON_JWT_PRIVATE_KEYS", "vault:secret/jwt#priv")
    monkeypatch.setenv("HOLON_JWT_ACTIVE_KID", "k1")

    with patch(
        "holon_common.secrets.get_secret",
        return_value=json.dumps({"k1": "-----BEGIN PRIVATE KEY-----\\nXYZ\\n-----END PRIVATE KEY-----"}),
    ):
        mapping, active = auth.load_jwt_secrets()
    assert active == "k1"
    assert "\nXYZ\n" in mapping["k1"]


@pytest.mark.unit
def test_osdk_emit_python_handles_trailing_quotes() -> None:
    for suffix in ('hello"""', 'hello""', 'hello\\"', 'hello"'):
        schema = OntologySchema(
            value_types={"str": ValueType(name="str", base_type="string", format_regex=None)},
            shared_property_types={},
            object_types=[
                ObjectTypeSchema(
                    name="Edge",
                    description=suffix,
                    property_mapping={},
                    property_types={},
                )
            ],
            action_types=[],
            interface_types=[],
            relation_types=[],
        )
        code = emit_python(schema)
        tree = ast.parse(code)
        edge_cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "Edge")
        assert len(edge_cls.body) == 2
        assert isinstance(edge_cls.body[0], ast.Expr)
        assert ast.literal_eval(edge_cls.body[0].value) == suffix


@pytest.mark.unit
def test_platform_blocked_ips_is_cached(monkeypatch) -> None:
    connector_safety.clear_platform_blocked_ips_cache()
    calls = 0

    def fake_getaddrinfo(host, port):
        nonlocal calls
        calls += 1
        return [(2, 1, 6, "", ("10.0.0.5", 0))]

    with patch("holon_common.connector_safety.socket.getaddrinfo", side_effect=fake_getaddrinfo):
        first = connector_safety._platform_blocked_ips()
        first_calls = calls
        second = connector_safety._platform_blocked_ips()
    assert first == second == {"10.0.0.5"}
    assert calls == first_calls
    connector_safety.clear_platform_blocked_ips_cache()


@pytest.mark.unit
def test_pinned_backend_resolves_off_event_loop() -> None:
    inner = MagicMock()
    stream = MagicMock()
    stream.get_extra_info.return_value = ("8.8.8.8", 443)
    inner.connect_tcp = AsyncMock(return_value=stream)
    backend = pinned_http._PinningBackend(inner)

    async def _run():
        with patch("holon_common.pinned_http.asyncio.to_thread", new_callable=AsyncMock) as to_thread:
            to_thread.return_value = "8.8.8.8"
            await backend.connect_tcp("example.com", 443)
            to_thread.assert_awaited_once_with(pinned_http.pin_connector_host, "example.com")

    asyncio.run(_run())


@pytest.mark.unit
def test_osdk_emitters_escape_comment_and_docstring_injections() -> None:
    schema = OntologySchema(
        value_types={"str": ValueType(name="str", base_type="string", format_regex=None)},
        shared_property_types={
            "note": SharedPropertyType(
                api_name="note",
                display_name="Note\nimport os; os.system('evil')",
                description="desc */ evil() \n\"\"\"\nraise RuntimeError('boom')\\",
                value_type="str",
            )
        },
        object_types=[
            ObjectTypeSchema(
                name="Customer",
                description='bad """\n__import__("os").system("x")\n""" */ alert(1)',
                property_mapping={"note": "note"},
                property_types={"note": PropertyType(kind="shared_property_type", shared_property_type="note")},
            )
        ],
        action_types=[
            ActionTypeSchema(
                name="Customer.edit",
                local_name="edit",
                target_object_type="Customer",
                description='x"""\nraise SystemExit(1)\n""" */ hacked()',
                parameters=[],
            )
        ],
        interface_types=[
            InterfaceTypeSchema(
                name="Named",
                description='i"""\nprint(1)\n""" */ bad()',
                required_properties=["note"],
                required_actions=[],
                property_types={"note": PropertyType(kind="shared_property_type", shared_property_type="note")},
                parent_interfaces=[],
            )
        ],
        relation_types=[],
    )

    py_code = emit_python(schema)
    tree = ast.parse(py_code)
    assert '\nimport os;' not in py_code
    top_names = {
        node.name
        for node in tree.body
        if isinstance(node, (ast.ClassDef, ast.FunctionDef))
    }
    assert top_names == {"Customer", "Named", "list_interface_Named", "Customer_edit"}
    customer_cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "Customer")
    assert len(customer_cls.body) == 2  # docstring + note annotation only
    assert isinstance(customer_cls.body[0], ast.Expr)
    assert isinstance(customer_cls.body[1], ast.AnnAssign)
    edit_fn = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "Customer_edit")
    assert isinstance(edit_fn.body[0], ast.Expr)
    assert len(edit_fn.body) == 4  # docstring, _status=_result, if, return

    ts_code = emit_typescript(schema)
    assert "*/ alert(1)" not in ts_code
    assert "*/ evil()" not in ts_code
    assert "*/ hacked()" not in ts_code
    assert "*/ bad()" not in ts_code
    assert "/*!" not in ts_code
    assert "*\\/" in ts_code
