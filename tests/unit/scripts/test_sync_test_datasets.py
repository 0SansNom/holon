"""`scripts/sync_test_datasets.sh` (CI's sync step) against a fake stack."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

pytestmark = [
    pytest.mark.unit,
    pytest.mark.skipif(not (shutil.which("bash") and shutil.which("curl")), reason="needs bash and curl"),
]

SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "sync_test_datasets.sh"


def _fake_stack(failures: dict[str, int]):
    calls: dict[str, int] = {}
    catalogued: list[dict] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args) -> None:
            return None

        def _send(self, status: int, body) -> None:
            data = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_POST(self) -> None:
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])) or b"{}")
            if self.path == "/token":
                self._send(200, {"access_token": "t"})
                return
            dataset = body["dataset"]
            calls[dataset] = calls.get(dataset, 0) + 1
            if calls[dataset] <= failures.get(dataset, 0):
                self._send(500, {"detail": "iceberg namespace write failed"})
                return
            urn = f"hl:acme:main:dataset:{dataset}"
            catalogued.append({"urn": urn, "snapshot_id": 7})
            self._send(200, {"dataset_urn": urn, "snapshot_id": 7})

        def do_GET(self) -> None:
            self._send(200, catalogued)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, calls


def _run(server, datasets: str, attempts: int = 3) -> subprocess.CompletedProcess:
    url = f"http://127.0.0.1:{server.server_address[1]}"
    env = {
        **os.environ,
        "IDENTITY_URL": url, "CONNECTIVITY_URL": url, "KNOWLEDGE_URL": url,
        "DATASETS": datasets, "SYNC_ATTEMPTS": str(attempts), "RETRY_SECONDS": "0", "CATALOG_WAIT_SECONDS": "2",
    }
    return subprocess.run(["bash", str(SCRIPT)], env=env, capture_output=True, text=True, timeout=60)


def test_a_failed_first_sync_is_retried_until_it_is_catalogued() -> None:
    server, calls = _fake_stack({"customers": 2})
    try:
        result = _run(server, "customers orders")
    finally:
        server.shutdown()
    assert result.returncode == 0, result.stdout + result.stderr
    assert calls == {"customers": 3, "orders": 1}
    assert result.stdout.count("catalogued") == 2


def test_a_sync_that_keeps_failing_stops_the_run() -> None:
    server, calls = _fake_stack({"customers": 10})
    try:
        result = _run(server, "customers orders", attempts=3)
    finally:
        server.shutdown()
    assert result.returncode == 1
    assert calls == {"customers": 3}
    assert "customers sync failed 3 times" in result.stdout
