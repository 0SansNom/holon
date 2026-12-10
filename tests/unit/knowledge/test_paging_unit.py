"""Unit tests for Holon keyset paging (no live stack)."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

LIBS = Path(__file__).resolve().parents[3] / "libs"
KNOWLEDGE_DIR = Path(__file__).resolve().parents[3] / "services" / "knowledge"
sys.path.insert(0, str(LIBS))
sys.path.insert(0, str(KNOWLEDGE_DIR))

from app import paging  # noqa: E402


def _rows(*ids):
    return [{"__primaryKey": i, "name": f"n{i}"} for i in ids]


def test_paginate_first_page_and_cursor_chain():
    rows = _rows(1, 2, 3, 4, 5)
    page1 = paging.paginate_rows(rows, page_size=2)
    assert [r["__primaryKey"] for r in page1["data"]] == [1, 2]
    assert page1["pageSize"] == 2
    assert page1["nextPageToken"]

    page2 = paging.paginate_rows(rows, page_size=2, cursor=page1["nextPageToken"])
    assert [r["__primaryKey"] for r in page2["data"]] == [3, 4]
    assert page2["nextPageToken"]

    page3 = paging.paginate_rows(rows, page_size=2, cursor=page2["nextPageToken"])
    assert [r["__primaryKey"] for r in page3["data"]] == [5]
    assert page3["nextPageToken"] is None


def test_page_size_never_exceeded():
    rows = _rows(*range(1, 20))
    page = paging.paginate_rows(rows, page_size=3)
    assert len(page["data"]) <= 3


def test_numeric_ids_sort_numerically():
    rows = _rows(10, 2, 1)
    page = paging.paginate_rows(rows, page_size=10)
    assert [r["__primaryKey"] for r in page["data"]] == [1, 2, 10]


def test_invalid_cursor_raises():
    with pytest.raises(paging.PagingError):
        paging.paginate_rows(_rows(1), page_size=1, cursor="not-a-cursor")


def test_interface_key_avoids_id_collisions():
    rows = [
        {"__primaryKey": 1, "_objectType": "Order", "name": "o"},
        {"__primaryKey": 1, "_objectType": "Customer", "name": "c"},
        {"__primaryKey": 2, "_objectType": "Customer", "name": "c2"},
    ]
    page1 = paging.paginate_rows(rows, page_size=2, key_of=paging.interface_instance_key)
    assert len(page1["data"]) == 2
    assert page1["nextPageToken"]
    page2 = paging.paginate_rows(
        rows, page_size=2, cursor=page1["nextPageToken"], key_of=paging.interface_instance_key
    )
    assert len(page2["data"]) == 1
    assert page2["nextPageToken"] is None


def _store(rows_by_type: dict[str, list[int]]):
    calls: list[tuple] = []

    async def fetch(object_type, after_id, limit):
        calls.append((object_type, after_id, limit))
        ids = [i for i in rows_by_type[object_type] if after_id is None or i > int(after_id)]
        return [{"__primaryKey": i} for i in ids[:limit]]

    return fetch, calls


def _walk(fetch, types, page_size, cursor=None):
    import asyncio

    return asyncio.run(paging.page_across_types(types, fetch, page_size=page_size, cursor=cursor))


def test_interface_pages_read_only_what_the_page_needs():
    fetch, calls = _store({"Customer": [1, 2, 3], "Account": [7, 8], "Vendor": [4]})
    seen = []
    cursor = None
    while True:
        page = _walk(fetch, ["Vendor", "Customer", "Account"], 2, cursor)
        seen += [(row["_objectType"], row["__primaryKey"]) for row in page["data"]]
        cursor = page["nextPageToken"]
        if cursor is None:
            break
    assert seen == [("Account", 7), ("Account", 8), ("Customer", 1), ("Customer", 2), ("Customer", 3), ("Vendor", 4)]
    assert calls[0] == ("Account", None, 3)
    assert ("Customer", "2", 3) in calls
    assert max(limit for _, _, limit in calls) == 3


def test_interface_page_reads_the_earlier_cursor_format():
    fetch, calls = _store({"Customer": [1, 2, 3]})
    legacy = paging.encode_cursor(after_id="Customer:1")
    page = _walk(fetch, ["Customer"], 10, legacy)
    assert [row["__primaryKey"] for row in page["data"]] == [2, 3]
    assert page["nextPageToken"] is None
    with pytest.raises(paging.PagingError):
        _walk(fetch, ["Customer"], 10, paging.encode_cursor(after_id=5))
