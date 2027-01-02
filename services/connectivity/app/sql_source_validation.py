"""SQL source query validation (SELECT-only gate)."""
from __future__ import annotations

import re

from app import sql_drivers
from app.source_registry_base import SourceConfigError

_FORBIDDEN_STMT = re.compile(
    r"\b(insert|update|delete|truncate|alter|drop|create|grant|revoke|call|execute|exec|merge)\b",
    re.IGNORECASE,
)
_COPY_STMT = re.compile(r"(^\s*copy\b|\bcopy\s+\S+\s+(from|to)\b)", re.IGNORECASE)
_FORBIDDEN_FUNCS = re.compile(
    r"\b(pg_read_\w+|pg_ls_\w+|pg_file_\w+|pg_write_\w+|pg_stat_file|pg_ls_dir|"
    r"pg_terminate_backend|pg_cancel_backend|query_to_xml|set_config|"
    r"lo_import|lo_export|lo_get|lo_put|lo_from_bytea|lo_create|lo_unlink|"
    r"dblink\w*|pg_sleep|crdb_internal\.\w+)\s*\(",
    re.IGNORECASE,
)
_SELECT_INTO = re.compile(
    r"\binto\s+(temp(orary)?\s+|unlogged\s+)?(table\s+)?[\[\"'`]?[A-Za-z_]",
    re.IGNORECASE,
)
_FOR_LOCK = re.compile(r"\bfor\s+(update|share|no\s+key\s+update|key\s+share)\b", re.IGNORECASE)
# MySQL / MariaDB exfiltration and side-effect helpers.
_MYSQL_FORBIDDEN = re.compile(
    r"(/\*!|\b(load_file\s*\(|into\s+outfile\b|into\s+dumpfile\b|benchmark\s*\(|sleep\s*\())",
    re.IGNORECASE,
)
# SQL Server linked-server / extended-proc helpers. OPENROWSET is separate:
# dedicated pools forbid it; serverless SQL pools use it to read storage files.
_MSSQL_FORBIDDEN = re.compile(
    r"\b(opendatasource\s*\(|openquery\s*\(|xp_\w+|sp_oacreate\b|sp_executesql\b|waitfor\b|declare\b|set\b)",
    re.IGNORECASE,
)
_MSSQL_OPENROWSET = re.compile(r"\bopenrowset\s*\(", re.IGNORECASE)
# Snowflake stage / system helpers with side effects or file access.
# Role grants remain the real control plane; this mirrors MySQL/MSSQL denylists.
_SNOWFLAKE_FORBIDDEN = re.compile(
    r"("
    r"\bfrom\s+@"  # SELECT … FROM @stage[/path]
    r"|directory\s*\(\s*@"  # DIRECTORY(@stage) / TABLE(DIRECTORY(@stage))
    r"|\bsystem\$\w+"  # SYSTEM$CANCEL_ALL_QUERIES, etc.
    r"|\bget_presigned_url\s*\("
    r"|\bbuild_scoped_file_url\s*\("
    r")",
    re.IGNORECASE,
)

_DOLLAR_TAG_RE = re.compile(r"\$([A-Za-z_][A-Za-z0-9_]*)?\$")


def _lex_sql(sql: str, *, dialect: str = "postgres") -> str:
    """Dialect-aware lexer stripping strings/comments and unquoting identifiers.

    Rejects unclosed string literals, dollar-quoted strings, block comments,
    and quoted identifiers so regex-evasion tricks fail closed.
    """
    out: list[str] = []
    i = 0
    n = len(sql)
    is_mysql = dialect == "mysql"
    is_mssql = dialect == "mssql"
    is_snowflake = dialect == "snowflake"
    is_postgres = dialect in {"postgres", "redshift"}
    backslash_strings = is_mysql or is_snowflake

    while i < n:
        ch = sql[i]
        nxt = sql[i + 1] if i + 1 < n else ""

        # Single-line -- comment
        if ch == "-" and nxt == "-":
            end = sql.find("\n", i + 2)
            out.append(" ")
            i = n if end == -1 else end + 1
            continue

        # MySQL # line comment
        if is_mysql and ch == "#":
            end = sql.find("\n", i + 1)
            out.append(" ")
            i = n if end == -1 else end + 1
            continue

        # Block /* ... */ comment (preserve MySQL executable /*! marker; track nesting in Postgres)
        if ch == "/" and nxt == "*":
            if is_mysql and i + 2 < n and sql[i + 2] == "!":
                out.append(" /*! ")
                i += 3
                continue
            if is_postgres:
                depth = 1
                i += 2
                while i < n and depth > 0:
                    if sql[i] == "/" and i + 1 < n and sql[i + 1] == "*":
                        depth += 1
                        i += 2
                        continue
                    if sql[i] == "*" and i + 1 < n and sql[i + 1] == "/":
                        depth -= 1
                        i += 2
                        continue
                    i += 1
                if depth != 0:
                    raise SourceConfigError("query contains an unclosed block comment")
                out.append(" ")
                continue
            end = sql.find("*/", i + 2)
            if end == -1:
                raise SourceConfigError("query contains an unclosed block comment")
            out.append(" ")
            i = end + 2
            continue

        # Postgres E'...' / e'...' escape string literal
        if is_postgres and ch in ("E", "e") and nxt == "'" and (i == 0 or not (sql[i - 1].isalnum() or sql[i - 1] == "_")):
            i += 2
            closed = False
            while i < n:
                c = sql[i]
                if c == "\\":
                    i += 2
                    continue
                if c == "'":
                    if i + 1 < n and sql[i + 1] == "'":
                        i += 2
                        continue
                    closed = True
                    i += 1
                    break
                i += 1
            if not closed:
                raise SourceConfigError("query contains an unclosed string literal")
            out.append(" ")
            continue

        # Standard single-quoted string literal
        if ch == "'":
            i += 1
            closed = False
            while i < n:
                c = sql[i]
                if backslash_strings and c == "\\":
                    i += 2
                    continue
                if c == "'":
                    if i + 1 < n and sql[i + 1] == "'":
                        i += 2
                        continue
                    closed = True
                    i += 1
                    break
                i += 1
            if not closed:
                raise SourceConfigError("query contains an unclosed string literal")
            out.append(" ")
            continue

        # Postgres $tag$...$tag$ dollar-quoted string
        if is_postgres and ch == "$":
            match = _DOLLAR_TAG_RE.match(sql, i)
            if match:
                tag = match.group(0)
                end = sql.find(tag, match.end())
                if end == -1:
                    raise SourceConfigError("query contains an unclosed dollar-quoted string")
                out.append(" ")
                i = end + len(tag)
                continue

        # Double-quoted: string literal in MySQL, identifier elsewhere
        if ch == '"':
            if is_mysql:
                i += 1
                closed = False
                while i < n:
                    c = sql[i]
                    if c == "\\":
                        i += 2
                        continue
                    if c == '"':
                        if i + 1 < n and sql[i + 1] == '"':
                            i += 2
                            continue
                        closed = True
                        i += 1
                        break
                    i += 1
                if not closed:
                    raise SourceConfigError("query contains an unclosed string literal")
                out.append(" ")
                continue
            i += 1
            ident: list[str] = []
            closed = False
            while i < n:
                c = sql[i]
                if c == '"':
                    if i + 1 < n and sql[i + 1] == '"':
                        ident.append('"')
                        i += 2
                        continue
                    closed = True
                    i += 1
                    break
                ident.append(c)
                i += 1
            if not closed:
                raise SourceConfigError("query contains an unclosed quoted identifier")
            out.append("".join(ident).replace(";", "_"))
            continue

        # SQL Server [bracketed] identifier
        if is_mssql and ch == "[":
            i += 1
            ident = []
            closed = False
            while i < n:
                c = sql[i]
                if c == "]":
                    if i + 1 < n and sql[i + 1] == "]":
                        ident.append("]")
                        i += 2
                        continue
                    closed = True
                    i += 1
                    break
                ident.append(c)
                i += 1
            if not closed:
                raise SourceConfigError("query contains an unclosed bracketed identifier")
            out.append("".join(ident).replace(";", "_"))
            continue

        # MySQL `backticked` identifier
        if is_mysql and ch == "`":
            i += 1
            ident = []
            closed = False
            while i < n:
                c = sql[i]
                if c == "`":
                    if i + 1 < n and sql[i + 1] == "`":
                        ident.append("`")
                        i += 2
                        continue
                    closed = True
                    i += 1
                    break
                ident.append(c)
                i += 1
            if not closed:
                raise SourceConfigError("query contains an unclosed backticked identifier")
            out.append("".join(ident).replace(";", "_"))
            continue

        out.append(ch)
        i += 1

    return "".join(out)


def _strip_comments_and_strings(sql: str, *, mysql: bool = False) -> str:
    return _lex_sql(sql, dialect="mysql" if mysql else "postgres")


def _require_select_only(query: str, dialect: str = "postgres") -> None:
    stripped = query.strip().rstrip(";").strip()
    try:
        stored = sql_drivers.normalize_dialect(dialect)
    except ValueError as exc:
        raise SourceConfigError(str(exc)) from exc
    d = sql_drivers.wire_dialect(stored)
    cleaned = _lex_sql(stripped, dialect=d).strip()
    if ";" in cleaned:
        raise SourceConfigError("query must be a single SELECT statement — no semicolons")
    head = cleaned.split(None, 1)[0].upper() if cleaned else ""
    if head not in {"SELECT", "WITH"}:
        raise SourceConfigError("query must start with SELECT or WITH — this connector is read-only")
    if (
        _FORBIDDEN_STMT.search(cleaned)
        or _COPY_STMT.search(cleaned)
        or _FORBIDDEN_FUNCS.search(cleaned)
        or _FOR_LOCK.search(cleaned)
        or _SELECT_INTO.search(cleaned)
    ):
        raise SourceConfigError("query must be a read-only SELECT — writes, locks, and file helpers are not allowed")
    if d == "mysql" and _MYSQL_FORBIDDEN.search(cleaned):
        raise SourceConfigError("query must be a read-only SELECT — MySQL file helpers are not allowed")
    if d == "mssql" and (
        _MSSQL_FORBIDDEN.search(cleaned)
        or (stored != "azure_synapse_serverless" and _MSSQL_OPENROWSET.search(cleaned))
    ):
        raise SourceConfigError("query must be a read-only SELECT — SQL Server file helpers are not allowed")
    if d == "snowflake" and _SNOWFLAKE_FORBIDDEN.search(cleaned):
        raise SourceConfigError(
            "query must be a read-only SELECT — Snowflake stage and SYSTEM$ helpers are not allowed"
        )
