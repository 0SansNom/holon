"""SFTP dials the vetted address but checks the host key against the configured name."""

from __future__ import annotations

import asyncio
import socket
import sys
import types
from pathlib import Path
from unittest.mock import MagicMock

import pytest

REPO = Path(__file__).resolve().parents[3]

_paramiko = types.ModuleType("paramiko")
_paramiko.RejectPolicy = object  # type: ignore[attr-defined]
_paramiko.AutoAddPolicy = object  # type: ignore[attr-defined]
_paramiko.SSHClient = MagicMock  # type: ignore[attr-defined]
_paramiko.SSHException = Exception  # type: ignore[attr-defined]
sys.modules.setdefault("paramiko", _paramiko)
sys.modules.setdefault("asyncpg", MagicMock())
for _name in ("pyarrow", "pyarrow.csv", "pyarrow.json", "pyarrow.parquet", "pyarrow.lib"):
    sys.modules.setdefault(_name, MagicMock())
sys.path.insert(0, str(REPO / "libs"))
sys.path.insert(0, str(REPO / "services" / "connectivity"))

from app import sftp_source_fetch  # noqa: E402

pytestmark = pytest.mark.unit


def _resolver(address: str):
    def getaddrinfo(host, *args, **kwargs):
        if host != "sftp.example.com":
            raise socket.gaierror("not found")
        return [(2, 1, 6, "", (address, 0))]

    return getaddrinfo


def test_connect_uses_a_socket_to_the_pinned_address(monkeypatch) -> None:
    client = MagicMock()
    dialed: list[tuple] = []
    sock = object()

    def open_socket(address, port, timeout):
        dialed.append((address, port))
        return sock

    monkeypatch.setattr(sftp_source_fetch.paramiko, "SSHClient", lambda: client)
    monkeypatch.setattr(sftp_source_fetch, "_open_pinned_socket", open_socket)
    monkeypatch.setattr(sftp_source_fetch, "iter_file_batches", lambda stream, format: iter([[{"a": 1}]]))

    batches = list(
        sftp_source_fetch._iter_sftp_batches(
            host="sftp.example.com",
            address="93.184.216.34",
            port=2222,
            username="u",
            password="p",
            remote_path="/in/data.csv",
            remote_prefix=None,
            format="csv",
            incremental=False,
            last_synced_path=None,
            holder={},
        )
    )

    assert batches == [[{"a": 1}]]
    assert dialed == [("93.184.216.34", 2222)]
    kwargs = client.connect.call_args.kwargs
    assert kwargs["hostname"] == "sftp.example.com"
    assert kwargs["port"] == 2222
    assert kwargs["sock"] is sock


class _Pool:
    async def fetchrow(self, sql: str, *args):
        if "FROM sftp_source" in sql:
            return {
                "connection_name": "drop",
                "remote_path": "/in/data.csv",
                "remote_prefix": None,
                "format": "csv",
                "incremental": False,
                "last_synced_path": None,
            }
        return {"host": "sftp.example.com", "port": 22, "username": "u", "password": None, "secret_ref": None}


def test_fetch_passes_the_name_and_the_vetted_address(monkeypatch) -> None:
    seen: list[dict] = []

    def fake_iter(**kwargs):
        seen.append(kwargs)
        return iter(())

    monkeypatch.setattr(
        "holon_common.connector_safety.socket.getaddrinfo",
        _resolver("93.184.216.34"),
    )
    monkeypatch.setattr(sftp_source_fetch, "resolve_source_secret", lambda ref, tenant_id: None)
    monkeypatch.setattr(sftp_source_fetch, "connector_secret", lambda **kwargs: "p")
    monkeypatch.setattr(sftp_source_fetch, "_iter_sftp_batches", fake_iter)

    async def run() -> None:
        batches, _commit = await sftp_source_fetch.fetch_for_dataset(_Pool(), "acme", "drop")
        async for _batch in batches:
            pass

    asyncio.run(run())

    assert seen[0]["host"] == "sftp.example.com"
    assert seen[0]["address"] == "93.184.216.34"


def _walk_batches(monkeypatch, sftp) -> list:
    import stat as stat_mod

    client = MagicMock()
    client.open_sftp.return_value = sftp
    sftp.stat.return_value = MagicMock(st_mode=stat_mod.S_IFDIR)
    monkeypatch.setattr(sftp_source_fetch.paramiko, "SSHClient", lambda: client)
    monkeypatch.setattr(sftp_source_fetch, "_open_pinned_socket", lambda *a: object())
    return list(
        sftp_source_fetch._iter_sftp_batches(
            host="sftp.example.com", address="93.184.216.34", port=22, username="u", password="p",
            remote_path=None, remote_prefix="/in", format="csv", incremental=False,
            last_synced_path=None, holder={},
        )
    )


def _entry(name: str, mode: int):
    return types.SimpleNamespace(filename=name, st_mode=mode, st_mtime=0)


def test_an_sftp_tree_deeper_than_the_limit_is_refused(monkeypatch) -> None:
    import stat as stat_mod

    monkeypatch.setenv("HOLON_SFTP_MAX_WALK_DEPTH", "2")
    sftp = MagicMock()
    sftp.listdir_attr.side_effect = lambda directory: [_entry("d", stat_mod.S_IFDIR)]
    with pytest.raises(sftp_source_fetch.SourceFetchError, match="max depth \\(2\\)"):
        _walk_batches(monkeypatch, sftp)


def test_an_sftp_listing_over_the_file_limit_is_refused(monkeypatch) -> None:
    import stat as stat_mod

    monkeypatch.setenv("HOLON_SFTP_MAX_FILES", "2")
    sftp = MagicMock()
    sftp.listdir_attr.return_value = [_entry(f"f{i}.csv", stat_mod.S_IFREG) for i in range(3)]
    with pytest.raises(sftp_source_fetch.SourceFetchError, match="maximum file limit \\(2\\)"):
        _walk_batches(monkeypatch, sftp)
