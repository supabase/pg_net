import subprocess

import psycopg
from sqlalchemy import text

from common import (
    collect_response_sync,
    http_request,
    pg_collect_response,
    pg_http_request,
    restart_worker,
    wait_until,
)

OLD_VERSION = "0.21.0"


def privileges_of(conn, role):
    """What the role can do in net, through its own grants plus PUBLIC"""
    return conn.execute(
        """
        select
            has_schema_privilege(%(role)s, 'net', 'usage'),
            has_table_privilege(%(role)s, 'net.http_request_queue', 'select'),
            has_sequence_privilege(%(role)s, 'net.http_request_queue_id_seq', 'usage'),
            has_function_privilege(%(role)s, 'net.worker_restart()', 'execute');
        """,
        {"role": role},
    ).fetchone()


def test_upgrade_revokes_public(conn):
    """Upgrading from the last PUBLIC version takes everything away from roles that only had PUBLIC"""

    conn.execute("drop extension pg_net cascade;")
    conn.execute(f"create extension pg_net version '{OLD_VERSION}';")
    conn.commit()
    assert privileges_of(conn, "pre_existing") == (True, True, True, True)

    conn.execute("alter extension pg_net update;")
    conn.commit()
    (version,) = conn.execute(
        "select extversion from pg_extension where extname = 'pg_net';"
    ).fetchone()
    assert version != OLD_VERSION
    assert privileges_of(conn, "pre_existing") == (False, False, False, False)


def test_upgrade_grants_the_worker_role(autocommit_sess):
    """A worker role that is not a superuser keeps working through the upgrade"""

    def worker_role_setting():
        # pg_net.username is read when a connection starts
        with psycopg.connect("dbname=postgres") as probe:
            return probe.execute("show pg_net.username;").fetchone()[0]

    try:
        autocommit_sess.execute(text("alter system set pg_net.username to 'pre_existing'"))
        autocommit_sess.execute(text("select pg_reload_conf()"))
        wait_until(
            worker_role_setting,
            lambda role: role == "pre_existing",
            description="new connections to see pg_net.username",
        )

        with psycopg.connect("dbname=postgres", autocommit=True) as conn:
            conn.execute("drop extension if exists pg_net cascade;")
            conn.execute(f"create extension pg_net version '{OLD_VERSION}';")
            conn.execute("alter extension pg_net update;")
            assert conn.execute(
                """
                select
                    has_schema_privilege('pre_existing', 'net', 'usage'),
                    has_table_privilege('pre_existing', 'net.http_request_queue', 'select, delete'),
                    has_table_privilege('pre_existing', 'net._http_response', 'select, insert, delete');
                """
            ).fetchone() == (True, True, True)

            restart_worker(autocommit_sess)
            assert conn.execute(
                "select usename from pg_stat_activity where backend_type ilike '%pg_net%';"
            ).fetchone() == ("pre_existing",)

            request_id = pg_http_request(conn, "select net.http_get('http://localhost:8080/anything');")
            assert pg_collect_response(conn, request_id)["status"] == "SUCCESS"
    finally:
        autocommit_sess.execute(text("alter system reset pg_net.username"))
        autocommit_sess.execute(text("select pg_reload_conf()"))
        restart_worker(autocommit_sess)
        autocommit_sess.execute(text("drop extension if exists pg_net cascade"))


def test_old_dump_restores_with_new_grants():
    """A dump taken on the last PUBLIC version restores on the new version, keeps the explicit grants and loses the PUBLIC ones"""

    admin = psycopg.connect("dbname=postgres", autocommit=True)
    admin.execute("drop database if exists dump_src;")
    admin.execute("drop database if exists dump_dst;")
    admin.execute("create database dump_src;")
    admin.execute("create database dump_dst;")
    try:
        with psycopg.connect("dbname=dump_src", autocommit=True) as src:
            src.execute(f"create extension pg_net version '{OLD_VERSION}';")
            src.execute("grant usage on schema net to pre_existing;")
            src.execute("grant select on net._http_response to pre_existing;")

        dump = subprocess.run(
            ["pg_dump", "--dbname=dump_src"], capture_output=True, check=True, text=True
        ).stdout
        subprocess.run(
            ["psql", "--dbname=dump_dst", "--set=ON_ERROR_STOP=1", "--quiet"],
            input=dump,
            capture_output=True,
            check=True,
            text=True,
        )

        with psycopg.connect("dbname=dump_dst") as dst:
            (version,) = dst.execute(
                "select extversion from pg_extension where extname = 'pg_net';"
            ).fetchone()
            assert version != OLD_VERSION
            assert privileges_of(dst, "pre_existing") == (True, False, False, False)
            assert dst.execute(
                "select has_table_privilege('pre_existing', 'net._http_response', 'select');"
            ).fetchone() == (True,)
    finally:
        admin.execute("drop database if exists dump_src;")
        admin.execute("drop database if exists dump_dst;")
        admin.close()


def test_upgrade_0_20_4_to_0_21_0(conn) -> None:
    sql = "DROP EXTENSION pg_net;"
    conn.execute(sql)
    sql = "CREATE EXTENSION pg_net WITH VERSION '0.20.4';"
    conn.execute(sql)

    sql = """
    insert into net.http_request_queue(method, url, headers, body, timeout_milliseconds)
    values (
        'DELETE'::pg_catalog.text,
        '',
        '{}'::pg_catalog.jsonb,
        '',
        0
    );
    """
    conn.execute(sql)

    sql = """
    insert into net._http_response(id)
    values (
        1
    );
    """
    conn.execute(sql)

    sql = "ALTER EXTENSION pg_net UPDATE;"
    conn.execute(sql)
    
    sql = "SELECT DISTINCT rolename FROM net._http_response;"
    results = conn.execute(sql).fetchall()
    assert len(results) == 1
    assert results[0][0] == 'public'

    sql = "SELECT DISTINCT rolename FROM net.http_request_queue;"
    conn.execute(sql)
    results = conn.execute(sql).fetchall()
    assert len(results) == 1
    assert results[0][0] == 'public'


def test_worker_serves_schema_without_rolename(sess) -> None:
    """The new library must work against a database still on the previous schema"""
    sess.execute(text("drop extension pg_net;"))
    sess.execute(text("create extension pg_net with version '0.20.4';"))
    sess.commit()

    request_id = http_request(sess, text("select net.http_get('http://localhost:8080/anything');"))
    response = collect_response_sync(sess, request_id)
    assert response["status"] == "SUCCESS"

    sess.execute(text("alter extension pg_net update;"))
    sess.commit()

    request_id = http_request(sess, text("select net.http_get('http://localhost:8080/anything');"))
    response = collect_response_sync(sess, request_id)
    assert response["status"] == "SUCCESS"
    (rolename,) = sess.execute(
        text("select rolename from net._http_response where id = :id"), {"id": request_id}
    ).fetchone()
    assert rolename == "public"
