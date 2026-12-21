"""Raw zone writer — Apache Iceberg via REST catalog.

Supports table overwrite (full refresh) and append (incremental batch) write modes.
"""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass
from typing import Literal, Optional

import pyarrow as pa
from pyiceberg.catalog import load_catalog
from pyiceberg.exceptions import CommitFailedException, NamespaceAlreadyExistsError, NoSuchTableError

from holon_common.iceberg_ident import (
    NAMESPACE,
    iceberg_legacy_identifier,
    iceberg_table_identifier,
    legacy_iceberg_enabled_for,
)

_OVERWRITE_RETRIES = 4
_OVERWRITE_RETRY_DELAY_SECONDS = 1.5
_SYNC_ID_PROPERTY = "holon.sync-id"
_CURSOR_PROPERTY = "holon.cursor"
_CURSOR_BOUNDARY_PROPERTY = "holon.cursor-boundary"
_CURSOR_GENERATION_PROPERTY = "holon.cursor-generation"


@dataclass
class IcebergWriteResult:
    namespace: str
    table: str
    snapshot_id: int
    row_count: int
    location: str


def _load_catalog(catalog_uri: str, warehouse: str, s3_endpoint: str, access_key: str, secret_key: str, region: str):
    return load_catalog(
        "holon",
        **{
            "type": "rest",
            "uri": catalog_uri,
            "warehouse": warehouse,
            "s3.endpoint": s3_endpoint,
            "s3.access-key-id": access_key,
            "s3.secret-access-key": secret_key,
            "s3.region": region,
            "s3.path-style-access": "true",
        },
    )


def _table_from_rows(rows: list[dict]) -> pa.Table:
    """Arrow table Iceberg can store.

    A column that is null on every row is typed as null, which Iceberg
    rejects. Keep it as an optional string until a real value shows up.
    """
    table = pa.Table.from_pylist(rows)
    arrays = []
    fields = []
    for column, field in zip(table.columns, table.schema):
        if pa.types.is_null(field.type):
            arrays.append(pa.nulls(len(table), type=pa.string()))
            fields.append(pa.field(field.name, pa.string(), nullable=True))
        else:
            arrays.append(column)
            fields.append(field)
    if not fields:
        raise ValueError("snapshot has no columns")
    return pa.Table.from_arrays(arrays, schema=pa.schema(fields))


def _result(table_name: str, table, snapshot, *, row_count: int) -> IcebergWriteResult:
    snapshot_id = snapshot.snapshot_id if snapshot is not None else 0
    location = table.location() if table is not None else ""
    return IcebergWriteResult(
        namespace=NAMESPACE,
        table=table_name,
        snapshot_id=snapshot_id,
        row_count=row_count,
        location=location,
    )


def write_snapshot(
    rows: list[dict],
    table_name: str,
    *,
    tenant_id: str,
    catalog_uri: str,
    warehouse: str,
    s3_endpoint: str,
    access_key: str,
    secret_key: str,
    region: str,
    mode: Literal["overwrite", "append"] = "overwrite",
) -> IcebergWriteResult:
    catalog = _load_catalog(catalog_uri, warehouse, s3_endpoint, access_key, secret_key, region)

    try:
        catalog.create_namespace(NAMESPACE)
    except NamespaceAlreadyExistsError:
        pass

    identifier = _ensure_prefixed_identifier(catalog, tenant_id, table_name)

    if not rows:
        try:
            table = catalog.load_table(identifier)
        except NoSuchTableError:
            if mode == "append":
                raise ValueError(
                    f"table {table_name!r} doesn't exist yet and this incremental batch is empty — "
                    "nothing to create it from"
                ) from None
            # Nothing was ever written. Record a successful empty sync.
            return _result(table_name, None, None, row_count=0)
        if mode == "append":
            snapshot = table.current_snapshot()
            return _result(
                table_name, table, snapshot, row_count=_total_records(snapshot, fallback=0) if snapshot is not None else 0
            )
        empty = pa.Table.from_pylist([], schema=table.schema().as_arrow())
        table.overwrite(empty)
        table.refresh()
        return _result(table_name, table, table.current_snapshot(), row_count=0)

    arrow_table = _table_from_rows(rows)
    table = catalog.create_table_if_not_exists(identifier, schema=arrow_table.schema)
    commit = table.overwrite if mode == "overwrite" else table.append

    for attempt in range(1, _OVERWRITE_RETRIES + 1):
        try:
            commit(arrow_table)
            break
        except Exception:
            # An append that timed out may already have landed. Retrying it writes the rows twice.
            if mode == "append" or attempt == _OVERWRITE_RETRIES:
                raise
            time.sleep(_OVERWRITE_RETRY_DELAY_SECONDS)
    table.refresh()

    snapshot = table.current_snapshot()
    return IcebergWriteResult(
        namespace=NAMESPACE,
        table=table_name,
        snapshot_id=snapshot.snapshot_id,
        # Total row count of current snapshot
        row_count=_total_records(snapshot, fallback=len(rows)),
        location=table.location(),
    )


class SnapshotWriter:
    """Writes one sync as a stream of row batches, made visible by a single commit.

    Every batch becomes data files inside one Iceberg transaction, so memory is bounded
    by the batch and readers never see a partial sync. Columns that are null throughout
    a batch are left out until a batch carries a value for them (Iceberg v2 has no null
    type). Each snapshot carries the sync's id, which tells an ambiguous failed commit
    apart from one that actually landed.
    """

    def __init__(
        self,
        table_name: str,
        *,
        tenant_id: str,
        catalog_uri: str,
        warehouse: str,
        s3_endpoint: str,
        access_key: str,
        secret_key: str,
        region: str,
        mode: Literal["overwrite", "append"] = "overwrite",
    ) -> None:
        self._table_name = table_name
        self._tenant_id = tenant_id
        self._catalog_config = {
            "catalog_uri": catalog_uri,
            "warehouse": warehouse,
            "s3_endpoint": s3_endpoint,
            "access_key": access_key,
            "secret_key": secret_key,
            "region": region,
        }
        self._mode = mode
        self._sync_id = uuid.uuid4().hex
        self._catalog = None
        self._identifier: Optional[tuple[str, str]] = None
        self._txn = None
        self._wrote_first = False
        self.rows_written = 0

    def note_resume(self, cursor: str, boundary: str = "", generation: Optional[str] = None) -> None:
        """Record the cursor on the snapshot that this commit will publish.

        The database copy is written after the commit. If that write is lost,
        the next sync reads the cursor back from here instead of appending the
        same rows again.
        """
        if self._txn is None or not cursor:
            return
        for update in reversed(getattr(self._txn, "_updates", ())):
            snapshot = getattr(update, "snapshot", None)
            summary = getattr(snapshot, "summary", None)
            if summary is None or not hasattr(summary, "__setitem__"):
                continue
            summary[_CURSOR_PROPERTY] = cursor
            if boundary:
                summary[_CURSOR_BOUNDARY_PROPERTY] = boundary
            if generation:
                summary[_CURSOR_GENERATION_PROPERTY] = generation
            return

    def add(self, rows: list[dict]) -> None:
        if not rows:
            return
        inferred = _without_null_fields(pa.Table.from_pylist(rows).schema)
        if self._txn is None:
            self._open(inferred)
        self._add_new_fields(inferred)
        batch = pa.Table.from_pylist(rows, schema=self._txn.table_metadata.schema().as_arrow())
        properties = {_SYNC_ID_PROPERTY: self._sync_id}
        if self._mode == "overwrite" and not self._wrote_first:
            self._txn.overwrite(batch, snapshot_properties=properties)
        else:
            self._txn.append(batch, snapshot_properties=properties)
        self._wrote_first = True
        self.rows_written += len(rows)

    def commit(self) -> IcebergWriteResult:
        if self._txn is None:
            return write_snapshot(
                [], self._table_name, tenant_id=self._tenant_id, mode=self._mode, **self._catalog_config
            )
        for attempt in range(1, _OVERWRITE_RETRIES + 1):
            try:
                self._txn.commit_transaction()
                break
            except Exception as exc:
                if self._landed():
                    break
                if isinstance(exc, CommitFailedException) or attempt == _OVERWRITE_RETRIES:
                    raise
                time.sleep(_OVERWRITE_RETRY_DELAY_SECONDS)
        table = self._catalog.load_table(self._identifier)
        snapshot = table.current_snapshot()
        return IcebergWriteResult(
            namespace=NAMESPACE,
            table=self._table_name,
            snapshot_id=snapshot.snapshot_id,
            row_count=_total_records(snapshot, fallback=self.rows_written),
            location=table.location(),
        )

    def _open(self, schema: pa.Schema) -> None:
        config = self._catalog_config
        self._catalog = _load_catalog(
            config["catalog_uri"], config["warehouse"], config["s3_endpoint"],
            config["access_key"], config["secret_key"], config["region"],
        )
        try:
            self._catalog.create_namespace(NAMESPACE)
        except NamespaceAlreadyExistsError:
            pass
        self._identifier = _ensure_prefixed_identifier(self._catalog, self._tenant_id, self._table_name)
        table = self._catalog.create_table_if_not_exists(self._identifier, schema=schema)
        self._txn = table.transaction()

    def _add_new_fields(self, schema: pa.Schema) -> None:
        known = set(self._txn.table_metadata.schema().as_arrow().names)
        new_fields = [field for field in schema if field.name not in known]
        if new_fields:
            with self._txn.update_schema() as update:
                update.union_by_name(pa.schema(new_fields))

    def _landed(self) -> bool:
        try:
            table = self._catalog.load_table(self._identifier)
        except Exception:
            return False
        return any(
            snapshot.summary is not None and snapshot.summary.get(_SYNC_ID_PROPERTY) == self._sync_id
            for snapshot in table.snapshots()
        )


def read_snapshot_resume(
    table_name: str,
    *,
    tenant_id: str,
    catalog_uri: str,
    warehouse: str,
    s3_endpoint: str,
    access_key: str,
    secret_key: str,
    region: str,
    generation: Optional[str] = None,
) -> tuple[Optional[str], Optional[str]]:
    """Cursor stamped on the current snapshot, if the table exists and the stamp is of `generation`."""
    catalog = _load_catalog(catalog_uri, warehouse, s3_endpoint, access_key, secret_key, region)
    try:
        table = catalog.load_table(iceberg_table_identifier(tenant_id, table_name))
    except NoSuchTableError:
        return None, None
    snapshot = table.current_snapshot()
    if snapshot is None or snapshot.summary is None:
        return None, None
    summary = snapshot.summary
    if summary.get(_CURSOR_GENERATION_PROPERTY) != generation:
        return None, None
    return summary.get(_CURSOR_PROPERTY), summary.get(_CURSOR_BOUNDARY_PROPERTY)


def _without_null_fields(schema: pa.Schema) -> pa.Schema:
    return pa.schema([field for field in schema if not pa.types.is_null(field.type)])


def _ensure_prefixed_identifier(catalog, tenant_id: str, table_name: str) -> tuple[str, str]:
    """Return `raw.<tenant>__<table>`, only renaming a legacy unprefixed
    `raw.<table>` when `tenant_id` matches the explicitly configured
    `HOLON_ICEBERG_LEGACY_TENANT` owner.
    """
    new_id = iceberg_table_identifier(tenant_id, table_name)
    if not legacy_iceberg_enabled_for(tenant_id):
        return new_id
    try:
        catalog.load_table(new_id)
        return new_id
    except NoSuchTableError:
        pass
    legacy_id = iceberg_legacy_identifier(table_name)
    try:
        catalog.rename_table(legacy_id, new_id)
    except NoSuchTableError:
        pass
    except AttributeError:
        pass
    return new_id


def _total_records(snapshot, *, fallback: int) -> int:
    if snapshot is None or snapshot.summary is None:
        return fallback
    total = snapshot.summary.get("total-records")
    return int(total) if total is not None else fallback
