"""Shared in-memory query boundary for verified Arrow tables, independent of providers."""

from __future__ import annotations

import duckdb


def open_restricted_connection() -> duckdb.DuckDBPyConnection:
    connection = duckdb.connect(
        database=":memory:",
        config={
            "allow_community_extensions": False,
            "allow_unsigned_extensions": False,
            "autoinstall_known_extensions": False,
        },
    )
    try:
        # ICU may be needed to establish a deterministic timezone, so external
        # access/autoload are disabled after this trusted fixed SET and before
        # any verified Arrow registration or generated query is evaluated.
        connection.execute("SET TimeZone='UTC'")
        connection.execute("SET temp_directory=''")
        connection.execute("SET max_temp_directory_size='0B'")
        connection.execute("SET memory_limit='512MB'")
        connection.execute("SET threads=1")
        connection.execute("SET enable_logging=false")
        connection.execute("SET enable_http_logging=false")
        connection.execute("SET enable_profiling='no_output'")
        connection.execute("SET profiling_output=''")
        connection.execute("SET enable_external_access=false")
        connection.execute("SET autoload_known_extensions=false")
        connection.execute("SET lock_configuration=true")
    except BaseException:
        connection.close()
        raise
    return connection
