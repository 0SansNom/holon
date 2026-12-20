"""The CLI session token file is never created readable by others."""

from __future__ import annotations

import importlib.util
import json
import os
import stat
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]


def _load_cli():
    spec = importlib.util.spec_from_file_location("holon_cli_under_test", REPO / "cli" / "holon.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.skipif(os.name != "posix", reason="POSIX permissions")
def test_session_is_written_0600_from_creation(tmp_path, monkeypatch) -> None:
    cli = _load_cli()
    path = tmp_path / ".holon" / "session.json"
    monkeypatch.setattr(cli, "SESSION_PATH", path)
    modes: list[int] = []
    real_open = os.open

    def spying_open(file, flags, mode=0o777, *a, **k):
        modes.append(mode)
        return real_open(file, flags, mode, *a, **k)

    monkeypatch.setattr(cli.os, "open", spying_open)
    old_umask = os.umask(0)
    try:
        cli._save_session({"access_token": "t"})
    finally:
        os.umask(old_umask)
    assert modes == [0o600]
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert json.loads(path.read_text()) == {"access_token": "t"}


@pytest.mark.skipif(os.name != "posix", reason="POSIX permissions")
def test_existing_session_file_is_tightened(tmp_path, monkeypatch) -> None:
    cli = _load_cli()
    path = tmp_path / "session.json"
    path.write_text("{}")
    path.chmod(0o644)
    monkeypatch.setattr(cli, "SESSION_PATH", path)
    cli._save_session({"access_token": "t2"})
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
