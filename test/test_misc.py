import pytest
import psycopg


def get_pg_version(conn) -> int:
    (pg_version,) = conn.execute(
        """
        select current_setting('server_version_num');
    """
    ).fetchone()
    return int(pg_version)


@pytest.mark.parametrize(
    "guc_name, value_to_set",
    [
        ("curl_version_hex", "'0x000000'"),
        ("curl_version", "'libcurl/8.16.0 GnuTLS/3.8.1'"),
    ],
)
def test_curl_version_readonly(guc_name, value_to_set, conn):
    sql = f"set pg_net.{guc_name} to {value_to_set}"
    with pytest.raises(psycopg.errors.CantChangeRuntimeParam):
        conn.execute(sql)
    conn.rollback()


def test_curl_version(conn):
    sql = "show pg_net.curl_version"

    # curl version number like:
    # libcurl/8.16.0 GnuTLS/3.8.10 ...
    # here we extract just the 8.16.0
    curl_version = conn.execute(sql).fetchall()[0][0].split(" ")[0].split("/")[1]

    sql = "show pg_net.curl_version_hex"
    curl_version_hex = conn.execute(sql).fetchall()[0][0]

    # can be coerced to integer
    int(curl_version_hex, 0)

    # begins with 0x
    assert curl_version_hex[0:2] == "0x"
    curl_hex_major = int(curl_version_hex[2:4], 16)
    curl_hex_minor = int(curl_version_hex[4:6], 16)
    curl_hex_patch = int(curl_version_hex[6:8], 16)

    # Compare coerced hex version number with curl version number
    assert curl_version == f"{curl_hex_major}.{curl_hex_minor}.{curl_hex_patch}"


def test_plpgsql_check(conn):
    """
    Test check all plpgsql functions (functions or trigger functions with defined
    triggers) via plpgsql_check. Query sourced from below URL.

    https://github.com/okbob/plpgsql_check/blob/0ac96adc13b34d071c4be8ba0ec4f73e6e7520f5/README.md?plain=1#L310
    """
    sql = "create extension plpgsql_check;"
    conn.execute(sql)

    sql = """
    SELECT
        (pcf).functionid::regprocedure, (pcf).lineno, (pcf).statement,
        (pcf).sqlstate, (pcf).message, (pcf).detail, (pcf).hint, (pcf).level,
        (pcf)."position", (pcf).query, (pcf).context
    FROM
    (
        SELECT
            plpgsql_check_function_tb(pg_proc.oid, COALESCE(pg_trigger.tgrelid, 0),
                                      oldtable=>pg_trigger.tgoldtable,
                                      newtable=>pg_trigger.tgnewtable,
                                      security_warnings=>TRUE) AS pcf
        FROM pg_proc
        LEFT JOIN pg_trigger
            ON (pg_trigger.tgfoid = pg_proc.oid)
        WHERE
            prolang = (SELECT lang.oid FROM pg_language lang WHERE lang.lanname = 'plpgsql') AND
            pronamespace <> (SELECT nsp.oid FROM pg_namespace nsp WHERE nsp.nspname = 'pg_catalog') AND
            -- ignore unused triggers
            (pg_proc.prorettype <> (SELECT typ.oid FROM pg_type typ WHERE typ.typname = 'trigger') OR
             pg_trigger.tgfoid IS NOT NULL)
        OFFSET 0
    ) ss
    ORDER BY (pcf).functionid::regprocedure::text, (pcf).lineno;
    """

    # The function random_delay_ms that defined in test/utils/loadtest.sql makes use of
    # the postgres function random_normal which only exists in pg16 and beyond. This
    # conditional assignment fixes issues resulting from that.
    expected_warnings = 1 if get_pg_version(conn) < 160000 else 0

    assert len(conn.execute(sql).fetchall()) == expected_warnings
