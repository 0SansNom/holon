"""An Action's writeback_dataset is checked against Connectivity at registration."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import httpx
import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO_ROOT / "services" / "knowledge"))

from app import writeback_targets  # noqa: E402

pytestmark = pytest.mark.unit

_EDITS = [
    {"property": "processingStatus", "source": "literal", "value": "done"},
    {"property": "address.city", "source": "literal", "value": "Paris"},
    {"kind": "add_link"},
]


def _check(monkeypatch, response, *, dataset="target", edits=_EDITS, token="t"):
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["auth"] = request.headers.get("Authorization")
        if isinstance(response, Exception):
            raise response
        return response

    real = httpx.AsyncClient
    monkeypatch.setattr(
        writeback_targets.httpx, "AsyncClient",
        lambda **kwargs: real(transport=httpx.MockTransport(handler), **kwargs),
    )
    asyncio.run(writeback_targets.check_writeback_target(dataset, edits, token, base_url="http://connectivity"))
    return seen


def test_a_registered_target_that_allows_an_edit_passes(monkeypatch) -> None:
    seen = _check(monkeypatch, httpx.Response(200, json={"allowed_properties": {"processingStatus": "status"}}))
    assert seen == {"url": "http://connectivity/write-targets/target", "auth": "Bearer t"}


def test_no_writeback_dataset_needs_no_call(monkeypatch) -> None:
    assert _check(monkeypatch, httpx.Response(500), dataset=None) == {}


@pytest.mark.parametrize(
    ("response", "error", "message"),
    [
        (httpx.Response(404), ValueError, "not a registered Connectivity write target"),
        (httpx.Response(403), ValueError, "not readable by the caller"),
        (httpx.Response(200, json={"allowed_properties": {"notes": "notes"}}), ValueError, "would be written back"),
        (httpx.Response(502), ConnectionError, "answered 502"),
        (httpx.ConnectError("down"), ConnectionError, "unreachable"),
    ],
)
def test_refusals(monkeypatch, response, error, message) -> None:
    with pytest.raises(error, match=message):
        _check(monkeypatch, response)


def test_a_writeback_needs_the_callers_token(monkeypatch) -> None:
    with pytest.raises(ValueError, match="bearer token"):
        _check(monkeypatch, httpx.Response(200), token=None)


def test_bearer_token_parsing() -> None:
    assert writeback_targets.bearer_token("Bearer abc") == "abc"
    assert writeback_targets.bearer_token("bearer  ") is None
    assert writeback_targets.bearer_token("Basic abc") is None
    assert writeback_targets.bearer_token(None) is None


def test_function_backed_actions_with_no_static_edits_are_not_refused(monkeypatch) -> None:
    _check(monkeypatch, httpx.Response(200, json={"allowed_properties": {}}), edits=[])


@pytest.mark.parametrize("name", [None, "", "orders", "sales.orders_v2"])
def test_valid_writeback_dataset_names_pass(name) -> None:
    assert writeback_targets.validate_writeback_dataset(name) == name


@pytest.mark.parametrize("name", ["1orders", "a/b", "a..b", "x" * 129])
def test_invalid_writeback_dataset_names_are_refused(name) -> None:
    with pytest.raises(ValueError, match="invalid writeback_dataset"):
        writeback_targets.validate_writeback_dataset(name)
