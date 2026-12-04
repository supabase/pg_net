"""
Tests for the race condition when the server closes an idle connection
from the pool just as a new request is send by pg_net. Read the docstring
in h2_server.py to read the exact steps when the race condition occurs.

Tests in this file only run when PG_NET_TEST_H2C=1 is set, otherwise they
are skipped.
"""

import os

import pytest

from common import pg_http_request
from h2_server import StaleConnectionServer
from test_http_timeout import wait_for_responses

needs_h2c = pytest.mark.skipif(
    not os.environ.get("PG_NET_TEST_H2C"),
    reason="needs Postgres started with PG_NET_TEST_H2C=1",
)


@pytest.fixture
def server():
    server = StaleConnectionServer()
    yield server
    server.close()


def send_sequentially(conn, requests):
    """
    Sends the requests sequentially, waiting for previous response before sending the next.
    Returns a list of (status_code, error_msg) tuples corresponding to the requests.
    """
    responses = []
    for query, params in requests:
        request_id = pg_http_request(conn, query, params)
        status_code, error_msg, _ = wait_for_responses(conn, [request_id])[
            request_id]
        responses.append((status_code, error_msg))
    return responses


def get(server, i):
    """
    Send a get request to the stale connection server
    """
    return "select net.http_get(%s)", (server.url(f"/r{i}"),)


def delete(server, i):
    """
    Send a delete request to the stale connection server
    """
    return "select net.http_delete(%s)", (server.url(f"/r{i}"),)


def post(server, i):
    """
    Send a post request to the stale connection server
    """
    return (
        "select net.http_post(%s, jsonb_build_object('i', %s))",
        (server.url(f"/r{i}"), i),
    )


@needs_h2c
@pytest.mark.parametrize("method", [get, delete, post], ids=["GET", "DELETE", "POST"])
def test_request_on_closed_connection_is_retried(conn, server, method):
    """
    We send three requests to the stale connection server with answers_per_connection
    set to a default value of 1. Which means the following:

    * The first request gets a 200 on the first connection.
    * The second request gets a connection close, which is
      then retried on a new connection.
    * Same for the third request.

    This makes a total of 3 connections and 5 requests including those
    that were retried.
    """

    responses = send_sequentially(conn, [method(server, i) for i in range(3)])

    assert responses == [(200, None), (200, None), (200, None)]
    assert server.requests == 5
    assert server.answered == 3


@needs_h2c
def test_failure_on_a_new_connection_is_not_retried(conn):
    """
    Send a request to a server which closes the connection immediately
    and confirm that this request is not retried. Retrying is not helpful
    in this case because a fresh connection was just created, which is not
    the race condition we are trying to fix.
    """
    server = StaleConnectionServer(answers_per_connection=0)  # never answers
    try:
        [(status_code, error_msg)] = send_sequentially(conn, [get(server, 0)])
    finally:
        server.close()

    assert status_code is None
    assert error_msg is not None
    assert "reused connection" not in error_msg
    assert server.requests == 1
    assert server.answered == 0
