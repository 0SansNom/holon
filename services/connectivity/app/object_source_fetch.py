"""Object-store fetch (S3 / GCS / Azure) for no-code object sources."""
from __future__ import annotations

import json
import logging
from typing import AsyncIterator, Awaitable, Callable, Iterator, Optional
from urllib.parse import urlsplit

import asyncpg
import pyarrow.csv as pacsv
import pyarrow.fs as pafs
import pyarrow.json as pajson
import pyarrow.parquet as papq
from pyarrow.lib import ArrowException

from app.file_batches import iter_file_batches, iter_in_thread
from app.file_cursor import info_mtime_ns, select_files
from app.source_registry_base import (
    SourceFetchError,
    attach_resume,
    make_column_cursor_commit,
    resolve_source_secret,
)
from holon_common.connector_safety import (
    ConnectorSafetyError,
    connector_secret,
    pin_object_endpoint,
)

logger = logging.getLogger("connectivity.object_source")

_GCS_TOKEN_URI = "https://oauth2.googleapis.com/token"


def _gcs_session():
    import requests

    session = requests.Session()
    session.trust_env = False
    session.max_redirects = 0
    original_request = session.request

    def _bounded_request(method, url, **kwargs):
        kwargs["allow_redirects"] = False
        kwargs.setdefault("timeout", 15.0)
        return original_request(method, url, **kwargs)

    session.request = _bounded_request  # type: ignore[method-assign]
    return session


def _build_gcs_filesystem(*, project_id: str, service_account_json: str, location: str) -> pafs.FileSystem:
    """Native GCS via PyArrow, authenticated with a service-account JSON key.

    Mirrors "JSON credentials" / CData AuthScheme=OAuthJWT +
    OAuthJWTCertType=GOOGLEJSON: mint an access token from the key, then
    hand it to GcsFileSystem (avoids process-global ADC / temp files).
    """
    from google.auth.transport.requests import Request
    from google.oauth2 import service_account

    try:
        info = json.loads(service_account_json)
    except ValueError as exc:
        raise ValueError(f"invalid GCS service account JSON: {exc}") from exc
    if not isinstance(info, dict) or info.get("token_uri") != _GCS_TOKEN_URI:
        raise ValueError(f"GCS service account JSON token_uri must be {_GCS_TOKEN_URI}")
    creds = service_account.Credentials.from_service_account_info(
        info,
        scopes=["https://www.googleapis.com/auth/devstorage.read_only"],
    )
    creds.refresh(Request(session=_gcs_session()))
    if not creds.token or creds.expiry is None:
        raise ValueError("failed to mint a GCS access token from the service account JSON")
    return pafs.GcsFileSystem(
        access_token=creds.token,
        credential_token_expiration=creds.expiry,
        project_id=project_id or info.get("project_id"),
        default_bucket_location=location or "US",
    )


def _build_filesystem(
    *, kind: str, endpoint: str, access_key_id: str, secret_access_key: str, region: str, path_style: bool
) -> pafs.FileSystem:
    if kind == "azure":
        # access_key_id/secret_access_key double as the storage account
        # name/key here; container addressing (container/blob) mirrors S3's
        # bucket/key, so the read/list code below is shared as-is.
        return pafs.AzureFileSystem(account_name=access_key_id, account_key=secret_access_key)
    if kind == "gcs":
        return _build_gcs_filesystem(
            project_id=access_key_id,
            service_account_json=secret_access_key,
            location=region,
        )
    parsed = urlsplit(endpoint if "://" in endpoint else f"//{endpoint}")
    scheme = (parsed.scheme or "https").lower()
    if scheme not in {"http", "https"}:
        raise ValueError(f"unsupported S3 endpoint scheme: {scheme!r}")
    if "@" in (parsed.netloc or "") or parsed.username or parsed.password:
        raise ValueError("S3 endpoint must not contain userinfo")
    if parsed.query or parsed.fragment:
        raise ValueError("S3 endpoint must not contain query or fragment")
    endpoint_override = parsed.netloc or parsed.path
    return pafs.S3FileSystem(
        access_key=access_key_id,
        secret_key=secret_access_key,
        endpoint_override=endpoint_override,
        scheme=scheme,
        region=region,
        force_virtual_addressing=not path_style,
    )


# open_input_stream() auto-detects these from the extension, so
# `landing/2024.csv.gz` is a readable csv file, not a stray sidecar.
_COMPRESSION_SUFFIXES = ("", ".gz", ".bz2", ".zst", ".lz4")


def _matches_format(path: str, format: str) -> bool:
    lower = path.lower()
    suffix = _format_suffix(format)
    return any(lower.endswith(suffix + compression) for compression in _COMPRESSION_SUFFIXES)


def _format_suffix(format: str) -> str:
    """Mirrors `sftp_source_registry._format_suffix` — kept local since the
    two registries don't share a base module."""
    if format == "ndjson":
        return ".ndjson"
    return f".{format}"


def _read_table(fs: pafs.FileSystem, path: str, format: str):
    with fs.open_input_stream(path) as stream:
        if format == "csv":
            return pacsv.read_csv(stream)
        if format == "ndjson":
            return pajson.read_json(stream)
        return papq.read_table(stream)


def _select_object_paths(
    *,
    kind: str,
    endpoint: str,
    access_key_id: str,
    secret_access_key: str,
    region: str,
    path_style: bool,
    bucket: str,
    object_key: Optional[str],
    key_prefix: Optional[str],
    format: str,
    incremental: bool,
    last_synced_key: Optional[str],
) -> tuple[pafs.FileSystem, list[str], Optional[str]]:
    fs = _build_filesystem(
        kind=kind,
        endpoint=endpoint,
        access_key_id=access_key_id,
        secret_access_key=secret_access_key,
        region=region,
        path_style=path_style,
    )

    if object_key:
        return fs, [f"{bucket}/{object_key}"], None

    selector = pafs.FileSelector(f"{bucket}/{key_prefix}", recursive=True)
    infos = fs.get_file_info(selector)
    files = [info for info in infos if info.type == pafs.FileType.File]
    matched = [info for info in files if _matches_format(info.path, format)]
    skipped = len(files) - len(matched)
    if skipped:
        # Spark `_SUCCESS` / `.crc` markers are expected; anything else here
        # is a file the user may think is being synced.
        logger.info("object prefix %s/%s: skipped %d file(s) not matching format %r", bucket, key_prefix, skipped, format)
    entries = [(info_mtime_ns(info), info.path[len(bucket) + 1:]) for info in matched]
    if incremental:
        keys, new_cursor = select_files(entries, last_synced_key)
    else:
        keys = sorted(key for _, key in entries)
        new_cursor = None

    return fs, [f"{bucket}/{key}" for key in keys], (new_cursor if incremental else None)


def _fetch_sync(
    *,
    kind: str,
    endpoint: str,
    access_key_id: str,
    secret_access_key: str,
    region: str,
    path_style: bool,
    bucket: str,
    object_key: Optional[str],
    key_prefix: Optional[str],
    format: str,
    incremental: bool,
    last_synced_key: Optional[str],
) -> tuple[list[dict], Optional[str]]:
    fs, paths, cursor = _select_object_paths(
        kind=kind,
        endpoint=endpoint,
        access_key_id=access_key_id,
        secret_access_key=secret_access_key,
        region=region,
        path_style=path_style,
        bucket=bucket,
        object_key=object_key,
        key_prefix=key_prefix,
        format=format,
        incremental=incremental,
        last_synced_key=last_synced_key,
    )
    rows: list[dict] = []
    for path in paths:
        rows.extend(_read_table(fs, path, format).to_pylist())
    return rows, cursor


def _iter_object_batches(holder: dict, **kwargs) -> Iterator[list[dict]]:
    fs, paths, cursor = _select_object_paths(**kwargs)
    holder["cursor"] = cursor
    for path in paths:
        with fs.open_input_stream(path) as stream:
            yield from iter_file_batches(stream, kwargs["format"])


async def fetch_for_dataset(
    pool: asyncpg.Pool, tenant_id: str, name: str
) -> tuple[AsyncIterator[list[dict]], Optional[Callable[[], Awaitable[None]]]]:
    row = await pool.fetchrow(
        "SELECT connection_name, bucket, object_key, key_prefix, format, incremental, last_synced_key "
        "FROM object_source WHERE tenant_id = $1 AND name = $2 AND status = 'active'",
        tenant_id, name,
    )
    if row is None:
        raise SourceFetchError(f"no active object source registered as {name!r}")

    connection = await pool.fetchrow(
        "SELECT kind, endpoint, region, access_key_id, secret_access_key, secret_ref, path_style "
        "FROM object_connection WHERE tenant_id = $1 AND name = $2",
        tenant_id, row["connection_name"],
    )
    if connection is None:
        raise SourceFetchError(f"source {name!r} references connection {row['connection_name']!r}, which no longer exists")

    try:
        endpoint = pin_object_endpoint(connection["endpoint"], kind=connection["kind"])
        if connection["kind"] == "s3" and not connection["path_style"]:
            from holon_common.connector_safety import pin_connector_host

            parsed_ep = urlsplit(connection["endpoint"] if "://" in connection["endpoint"] else f"//{connection['endpoint']}")
            if parsed_ep.hostname:
                pin_connector_host(f"{row['bucket']}.{parsed_ep.hostname}")
    except ConnectorSafetyError as exc:
        raise SourceFetchError(str(exc)) from exc
    secret_access_key = connector_secret(
        secret_ref=connection["secret_ref"],
        plaintext=connection["secret_access_key"],
        resolved=resolve_source_secret(connection["secret_ref"], tenant_id=tenant_id),
    )

    kwargs = dict(
        kind=connection["kind"],
        endpoint=endpoint,
        access_key_id=connection["access_key_id"],
        secret_access_key=secret_access_key,
        region=connection["region"],
        path_style=connection["path_style"],
        bucket=row["bucket"],
        object_key=row["object_key"],
        key_prefix=row["key_prefix"],
        format=row["format"],
        incremental=row["incremental"],
        last_synced_key=row["last_synced_key"],
    )
    holder: dict = {"cursor": None}

    def factory() -> Iterator[list[dict]]:
        try:
            yield from _iter_object_batches(holder, **kwargs)
        except (OSError, ValueError, ArrowException) as exc:
            raise SourceFetchError(f"could not read source {name!r}: {exc}") from exc

    async def batches() -> AsyncIterator[list[dict]]:
        async for batch in iter_in_thread(factory):
            yield batch

    async def commit() -> None:
        new_cursor = holder["cursor"]
        if new_cursor is None or new_cursor == row["last_synced_key"]:
            return
        await make_column_cursor_commit(
            pool,
            table="object_source",
            tenant_id=tenant_id,
            name=name,
            column="last_synced_key",
            value=new_cursor,
        )()

    def resume() -> Optional[tuple[str, str]]:
        new_cursor = holder["cursor"]
        if new_cursor is None or new_cursor == row["last_synced_key"]:
            return None
        return new_cursor, ""

    return batches(), attach_resume(commit, resume)
