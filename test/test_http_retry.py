"""
Retries of requests whose pooled connection was closed by the server just as it was reused.

pg_net keeps connections open between requests. A server can close an idle connection at the
moment pg_net sends the next request on it. On HTTP/2, libcurl >= 8.7.0 then fails the request
with "Error in the HTTP2 framing layer" (older libcurl retried it silently). pg_net retries such
requests itself, according to pg_net.retry_policy and pg_net.max_retries.

These tests use an HTTP/2 server (h2_server.py), which needs TLS, so pg_net has to trust
test/certs/ca.pem. Start Postgres with PG_NET_TEST_CAINFO pointing at that file, e.g.

    PG_NET_TEST_CAINFO=$PWD/test/certs/ca.pem xpg test

Without it the tests are skipped.
"""

import os

import psycopg
import pytest

from common import pg_http_request, wait_until
from h2_server import StaleConnectionServer
from test_http_timeout import wait_for_responses

needs_test_ca = pytest.mark.skipif(
    not os.environ.get("PG_NET_TEST_CAINFO"),
    reason="needs Postgres started with PG_NET_TEST_CAINFO=<repo>/test/certs/ca.pem",
)

FRAMING_ERROR = "Error in the HTTP2 framing layer"

# With three sequential requests, the server answers request 1 on connection 1 and closes
# connection 1 after reading request 2. If request 2 is retried, the retry gets connection 2 and
# an answer, and the same happens again for request 3 on connection 2: 5 requests reach the
# server. Without retries, request 2 fails and request 3 gets a new connection: 3 requests.
RETRIED = 5
NOT_RETRIED = 3


@pytest.fixture
def server():
    server = StaleConnectionServer()
    yield server
    server.close()


def restart_worker(ac_conn):
    """
    Restarts the worker (net.worker_restart() also reloads the config) and waits until the new
    worker runs. Compares pids, see common.restart_worker for why.
    """

    def worker_pid():
        return ac_conn.execute(
            "select pid from pg_stat_activity where backend_type ilike '%pg_net%'"
        ).fetchone()

    old_pid = worker_pid()
    ac_conn.execute("select net.worker_restart()")
    wait_until(
        worker_pid,
        lambda pid: pid is not None and pid != old_pid,
        description="background worker to restart with a new pid",
    )
    ac_conn.execute("select net.wait_until_running()")


@pytest.fixture
def retry_settings(conn):
    """
    Returns a function that sets pg_net.retry_policy and/or pg_net.max_retries (None leaves a
    setting at its default) and restarts the worker, so it applies them and starts with no
    pooled connections. Whatever was set is reset after the test.
    """
    changed = []

    with psycopg.connect("dbname=postgres", autocommit=True) as ac_conn:

        def apply(policy=None, max_retries=None):
            for name, value in (
                ("pg_net.retry_policy", policy),
                ("pg_net.max_retries", max_retries),
            ):
                if value is not None:
                    ac_conn.execute(f"alter system set {name} to '{value}'")
                    changed.append(name)
            restart_worker(ac_conn)

        yield apply

        if changed:
            for name in changed:
                ac_conn.execute(f"alter system reset {name}")
            restart_worker(ac_conn)


def send_sequentially(conn, requests):
    """
    Sends the requests one at a time, waiting for each response before the next request, so
    every request after the first is sent on the connection the previous one used. Returns
    (status_code, error_msg) per request.
    """
    responses = []
    for query, params in requests:
        request_id = pg_http_request(conn, query, params)
        status_code, error_msg, _ = wait_for_responses(conn, [request_id])[request_id]
        responses.append((status_code, error_msg))
    return responses


def get(server, i):
    return "select net.http_get(%s)", (server.url(f"/r{i}"),)


def delete(server, i):
    return "select net.http_delete(%s)", (server.url(f"/r{i}"),)


def post(server, i, headers=None):
    if headers is None:
        return (
            "select net.http_post(%s, jsonb_build_object('i', %s))",
            (server.url(f"/r{i}"), i),
        )
    return (
        "select net.http_post(%s, jsonb_build_object('i', %s), headers := %s::jsonb)",
        (server.url(f"/r{i}"), i, headers),
    )


def status_codes(responses):
    return [status_code for status_code, _ in responses]


@needs_test_ca
@pytest.mark.parametrize("method", [get, delete], ids=["GET", "DELETE"])
def test_idempotent_request_on_closed_connection_is_retried(
    conn, retry_settings, server, method
):
    """The default policy retries GET and DELETE on a new connection."""
    retry_settings()

    responses = send_sequentially(conn, [method(server, i) for i in range(3)])

    assert responses == [(200, None), (200, None), (200, None)]
    assert server.requests == RETRIED


@needs_test_ca
def test_post_without_idempotency_key_is_not_retried(conn, retry_settings, server):
    """
    The default policy doesn't retry a POST without an Idempotency-Key header: the server may
    have processed it, so sending it again could duplicate it. The error says why it wasn't
    retried.
    """
    retry_settings()

    responses = send_sequentially(conn, [post(server, i) for i in range(3)])

    assert status_codes(responses) == [200, None, 200]
    error_msg = responses[1][1]
    assert error_msg == (
        f"{FRAMING_ERROR} (the server closed a reused connection before responding; not "
        "retried: a POST without an Idempotency-Key header may have been processed "
        "already, and pg_net.retry_policy is idempotent)"
    )
    assert server.requests == NOT_RETRIED  # nothing was sent twice


@needs_test_ca
@pytest.mark.parametrize("header_name", ["Idempotency-Key", "idempotency-key"])
def test_post_with_idempotency_key_is_retried(
    conn, retry_settings, server, header_name
):
    """
    A POST with an Idempotency-Key header (any case) is safe to send again, the receiver can
    detect the duplicate.
    """
    retry_settings()

    responses = send_sequentially(
        conn,
        [post(server, i, headers=f'{{"{header_name}": "key-{i}"}}') for i in range(3)],
    )

    assert status_codes(responses) == [200, 200, 200]
    assert server.requests == RETRIED


@needs_test_ca
def test_retry_policy_always_retries_post(conn, retry_settings, server):
    retry_settings(policy="always")

    responses = send_sequentially(conn, [post(server, i) for i in range(3)])

    assert status_codes(responses) == [200, 200, 200]
    assert server.requests == RETRIED


@needs_test_ca
def test_retry_policy_off_keeps_the_failure(conn, retry_settings, server):
    """With retries off, a GET fails the way it does without this feature."""
    retry_settings(policy="off")

    responses = send_sequentially(conn, [get(server, i) for i in range(3)])

    assert status_codes(responses) == [200, None, 200]
    assert responses[1][1] == (
        f"{FRAMING_ERROR} (the server closed a reused connection before responding; not "
        "retried: pg_net.retry_policy is off)"
    )
    assert server.requests == NOT_RETRIED


@needs_test_ca
def test_max_retries_zero_disables_retries(conn, retry_settings, server):
    retry_settings(max_retries=0)

    responses = send_sequentially(conn, [get(server, i) for i in range(3)])

    assert status_codes(responses) == [200, None, 200]
    assert responses[1][1].endswith("not retried: pg_net.max_retries is 0)")
    assert server.requests == NOT_RETRIED


@needs_test_ca
def test_failure_on_a_new_connection_is_not_retried(conn, retry_settings):
    """
    Only failures on a reused connection are retried. If a brand-new connection is closed
    before the response, retrying wouldn't help.
    """
    retry_settings()
    server = StaleConnectionServer(answers_per_connection=0)  # never answers
    try:
        [(status_code, error_msg)] = send_sequentially(conn, [get(server, 0)])
    finally:
        server.close()

    assert status_code is None
    assert error_msg is not None
    assert "reused connection" not in error_msg
    assert server.requests == 1


def test_retry_settings_defaults_and_validation():
    with psycopg.connect("dbname=postgres", autocommit=True) as ac_conn:
        assert ac_conn.execute("show pg_net.retry_policy").fetchone() == ("idempotent",)
        assert ac_conn.execute("show pg_net.max_retries").fetchone() == ("1",)

        with pytest.raises(psycopg.errors.InvalidParameterValue):
            ac_conn.execute("alter system set pg_net.retry_policy to 'sometimes'")
        with pytest.raises(psycopg.errors.InvalidParameterValue):
            ac_conn.execute("alter system set pg_net.max_retries to -1")
