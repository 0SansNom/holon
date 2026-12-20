"""Raw zone reader — reads Apache Iceberg tables from REST catalog."""

from __future__ import annotations

import datetime
import decimal
import os
import time
from typing import Optional

from pyiceberg.catalog import load_catalog
from pyiceberg.exceptions import NoSuchTableError

from holon_common.iceberg_ident import iceberg_read_identifiers, iceberg_table_identifier

_LOAD_TABLE_RETRIES = 4
_LOAD_TABLE_RETRY_DELAY_SECONDS = 1.5

def _json_safe(value):
    """Normalizes PyArrow/Iceberg values to JSON-serializable types.
    Arrow's `to_pylist()` returns `decimal.Decimal` for decimal columns
    and `datetime`/`date` objects for timestamp columns. When rows are
    transmitted via standard JSON serializers (e.g. `httpx` or `json.dumps`
    in pipeline steps), these types require explicit conversion to `float`
    or ISO strings.
    """
    if isinstance(value, decimal.Decimal):
        return float(value)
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


def read_table(
    table_name: str,
    *,
    tenant_id: str,
    catalog_uri: str,
    warehouse: str,
    s3_endpoint: str,
    access_key: str,
    secret_key: str,
    region: str,
) -> list[dict]:
    """Read all rows from an Iceberg table in the raw namespace."""
    catalog = _load_catalog(catalog_uri, warehouse, s3_endpoint, access_key, secret_key, region)
    last_missing: Optional[NoSuchTableError] = None
    table = None
    legacy_owner = os.environ.get("HOLON_ICEBERG_LEGACY_TENANT", "").strip()
    identifiers = (
        iceberg_read_identifiers(tenant_id, table_name)
        if legacy_owner and tenant_id == legacy_owner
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
    rows = table.scan().to_arrow().to_pylist()
    return [{key: _json_safe(value) for key, value in row.items()} for row in rows]
