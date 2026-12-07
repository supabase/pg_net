"""
Retries of requests whose pooled connection was closed by the server just as it was reused.

pg_net keeps connections open between requests. A server can close an idle connection at the
moment pg_net sends the next request on it. On HTTP/2, libcurl >= 8.7.0 then fails the request
with "Error in the HTTP2 framing layer" (older libcurl retried it silently). pg_net retries such
requests itself, whatever the method, like libcurl before 8.7.0 did.

These tests use a cleartext HTTP/2 server (port 8081 of the nginx test config). pg_net only gets HTTP/2 through TLS
unless it is started with PG_NET_TEST_H2C=1, which makes it use HTTP/2 over plain TCP, e.g.

    PG_NET_TEST_H2C=1 xpg test

Without it the tests are skipped.
"""

import os
import uuid
from pathlib import Path

import pytest

from common import pg_http_request
from test_http_timeout import wait_for_responses

needs_h2c = pytest.mark.skipif(
    not os.environ.get("PG_NET_TEST_H2C"),
    reason="needs Postgres started with PG_NET_TEST_H2C=1",
)

# With three sequential requests, the server answers request 1 on connection 1 and closes
# connection 1 after reading request 2. If request 2 is retried, the retry gets connection 2 and
# an answer, and the same happens again for request 3 on connection 2: 5 requests reach the
# server. Without retries, request 2 fails and request 3 gets a new connection: 3 requests.
RETRIED = 5


H2C_LOG = Path(__file__).parent.parent / "nix/nginx/logs/h2c.log"


class H2cLocation:
    """
    A location of the nginx h2c server. Every test gets its own path prefix, so it can count its
    requests in nginx's h2c access log (`connection connection_requests status uri`).
    """

    def __init__(self, location):
        self.prefix = f"/{location}/{uuid.uuid4().hex}"

    def url(self, path="/"):
        return f"http://h2c.localhost:8081{self.prefix}{path}"

    @property
    def requests(self):
        return [
            line.split()
            for line in H2C_LOG.read_text().splitlines()
            if f" {self.prefix}/" in line
        ]


@pytest.fixture
def server():
    return H2cLocation("stale")


def send_sequentially(conn, requests):
    """
    Sends the requests one at a time, waiting for each response before the next request, so
    every request after the first is sent on the connection the previous one used. Returns
    (status_code, error_msg) per request.
    """
    responses = []
    for query, params in requests:
        request_id = pg_http_request(conn, query, params)
        status_code, error_msg, _ = wait_for_responses(conn, [request_id])[
            request_id]
        responses.append((status_code, error_msg))
    return responses


def get(server, i):
    return "select net.http_get(%s)", (server.url(f"/r{i}"),)


def delete(server, i):
    return "select net.http_delete(%s)", (server.url(f"/r{i}"),)


def post(server, i):
    return (
        "select net.http_post(%s, jsonb_build_object('i', %s))",
        (server.url(f"/r{i}"), i),
    )


@needs_h2c
@pytest.mark.parametrize("method", [get, delete, post], ids=["GET", "DELETE", "POST"])
def test_request_on_closed_connection_is_retried(conn, server, method):
    """
    Every method is retried on a new connection, a POST included, like libcurl did before
    8.7.0. The server may have processed the first POST, so the receiver can see it twice.
    """
    responses = send_sequentially(conn, [method(server, i) for i in range(3)])

    assert responses == [(200, None), (200, None), (200, None)]
    assert len(server.requests) == RETRIED


@needs_h2c
def test_failure_on_a_new_connection_is_not_retried(conn):
    """
    Only failures on a reused connection are retried. If a brand-new connection is closed
    before the response, retrying wouldn't help.
    """
    server = H2cLocation("never")  # never answers
    [(status_code, error_msg)] = send_sequentially(conn, [get(server, 0)])

    assert status_code is None
    assert error_msg is not None
    assert "reused connection" not in error_msg
    assert server.requests == 1
    assert server.answered == 0


# test_load_balancer_idle_close_is_retried: one port per idle timeout, see the stream block in
# nix/nginx/conf/nginx.conf
IDLE_LB_PORTS = range(8100, 8161)
IDLE_LB_LOG = Path(__file__).parent.parent / "nix/nginx/logs/idle_lb.log"


def lost_requests(log_offset: int) -> int:
    """
    Connections, logged since log_offset, on which pg_net sent bytes that never reached the
    load balancer: requests sent just as the load balancer closed the connection.
    """
    if not IDLE_LB_LOG.exists():
        return 0
    with IDLE_LB_LOG.open() as log:
        log.seek(log_offset)
        lines = log.read().splitlines()
    lost = 0
    for line in lines:
        _port, received, sent = line.split()
        if int(received) > int(sent):
            lost += 1
    return lost


@needs_h2c
def test_load_balancer_idle_close_is_retried(conn):
    """
    Reproduces "Error in the HTTP2 framing layer" with nginx: an L4 load balancer closes a pooled
    HTTP/2 connection for being idle just as pg_net sends a request on it. libcurl >= 8.7.0
    fails such a request instead of retrying it, pg_net retries it.

    Each round sends one request to every load balancer port and waits for the responses, so the
    next round goes out after the worker's one second wait between batches. The ports close idle
    connections after 1000 to 1060 ms, so on some of them the close and the next request meet.
    Rounds continue until the race happened a few times, checked in the load balancer's log.
    """
    log_offset = IDLE_LB_LOG.stat().st_size if IDLE_LB_LOG.exists() else 0

    failures = []
    rounds = 0
    while rounds < 30 and lost_requests(log_offset) < 3:
        rounds += 1
        ids = [
            conn.execute(
                "select net.http_get(%s)", (
                    f"http://h2c.localhost:{port}/r{rounds}",)
            ).fetchone()[0]
            for port in IDLE_LB_PORTS
        ]
        conn.commit()  # one commit, one batch: every port gets its request at the same time
        responses = wait_for_responses(conn, ids)
        assert len(responses) == len(ids)
        failures += [r for r in responses.values() if r[0] != 200]

    print(
        f"\n{rounds} rounds, {lost_requests(log_offset)} requests raced with the close")
    assert failures == []
    assert lost_requests(
        log_offset) > 0, "the race never happened, nothing was tested"
