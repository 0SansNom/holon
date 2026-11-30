"""SpiceDB object-id encoding (no network deps).

SpiceDB object IDs disallow ':' and '.'. Encoding is injective: '_' →
'__', '.' → '_d', ':' → '_c', so 'jane.doe' and 'jane_doe' never share
a userset.
"""

from __future__ import annotations


def spicedb_object_id(urn: str) -> str:
    return urn.replace("_", "__").replace(".", "_d").replace(":", "_c")


def urn_from_spicedb_object_id(object_id: str) -> str:
    """Inverse of ``spicedb_object_id``. ``__``, ``_d`` and ``_c`` are one token each."""
    out: list[str] = []
    index = 0
    while index < len(object_id):
        if object_id.startswith("__", index):
            out.append("_")
            index += 2
        elif object_id.startswith("_d", index):
            out.append(".")
            index += 2
        elif object_id.startswith("_c", index):
            out.append(":")
            index += 2
        else:
            out.append(object_id[index])
            index += 1
    return "".join(out)


def index_by_spicedb_object_id(rows, *, urn_key: str = "urn") -> dict:
    """Map each row's spicedb_object_id(urn) to the row."""
    return {spicedb_object_id(row[urn_key]): row for row in rows}
