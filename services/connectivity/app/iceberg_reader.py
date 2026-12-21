"""Raw zone reader — reads Apache Iceberg tables from REST catalog."""

from __future__ import annotations

import datetime
import decimal
import time
from typing import Iterator, Optional

from pyiceberg.catalog import load_catalog
from pyiceberg.exceptions import NoSuchTableError

from holon_common.iceberg_ident import (
    iceberg_read_identifiers,
    iceberg_table_identifier,
    legacy_iceberg_enabled_for,
)

_LOAD_TABLE_RETRIES = 4
_LOAD_TABLE_RETRY_DELAY_SECONDS = 1.5

def _json_safe(value):
    """Normalizes PyArrow/Iceberg values to JSON-serializable types.
    Arrow's `to_pylist()` returns `decimal.Decimal` for decimal columns
    and `datetime`/`date` objects for timestamp columns. Decimals become
    strings (a float would lose digits on amounts); dates become ISO strings.
    """
    if isinstance(value, decimal.Decimal):
        return str(value)
    if isinstance(value, (datetime.datetime, datetime.date)):
        return value.isoformat()
    return value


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


def iter_table_batches(
    table_name: str,
    *,
    tenant_id: str,
    batch_rows: int,
    catalog_uri: str,
    warehouse: str,
    s3_endpoint: str,
    access_key: str,
    secret_key: str,
    region: str,
) -> Iterator[list[dict]]:
    """Rows of an Iceberg table in the raw namespace, in batches of at most `batch_rows`."""
    table = _load_table(table_name, tenant_id, catalog_uri, warehouse, s3_endpoint, access_key, secret_key, region)
    pending: list[dict] = []
    for record_batch in table.scan().to_arrow_batch_reader():
        pending.extend({key: _json_safe(value) for key, value in row.items()} for row in record_batch.to_pylist())
        while len(pending) >= batch_rows:
            yield pending[:batch_rows]
            pending = pending[batch_rows:]
    if pending:
        yield pending


def _load_table(table_name, tenant_id, catalog_uri, warehouse, s3_endpoint, access_key, secret_key, region):
    catalog = _load_catalog(catalog_uri, warehouse, s3_endpoint, access_key, secret_key, region)
    last_missing: Optional[NoSuchTableError] = None
    table = None
    identifiers = (
        iceberg_read_identifiers(tenant_id, table_name)
        if legacy_iceberg_enabled_for(tenant_id)
        else (iceberg_table_identifier(tenant_id, table_name),)
    )
    for identifier in identifiers:
        for attempt in range(1, _LOAD_TABLE_RETRIES + 1):
            try:
                table = catalog.load_table(identifier)
                last_missing = None
                break
            except NoSuchTableError as exc:
                last_missing = exc
                break
            except Exception:
                if attempt == _LOAD_TABLE_RETRIES:
                    raise
                time.sleep(_LOAD_TABLE_RETRY_DELAY_SECONDS)
        if table is not None:
            break
    if table is None:
        raise last_missing if last_missing is not None else NoSuchTableError(table_name)
    return table
