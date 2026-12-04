"""
A minimal HTTP/2 server (h2 over TLS) for tests, using only the standard library.

It reproduces a server closing a pooled connection just as the client reuses it: the first
`answers_per_connection` requests on each connection get a `200`, and on the next request the
server reads the whole request and then closes the connection without answering. A real server
does this when its idle keep-alive timeout fires while a request is in flight.

Doing it this way makes the race deterministic: the client reuses the connection because it is
still open, and the close always happens after the request has been sent.

It only implements what libcurl needs for simple requests: the connection preface, SETTINGS and
PING acknowledgements, and a `:status: 200` response with no body. It does not decode request
headers, so it counts requests instead of recording their paths.
"""

import os
import socket
import ssl
import threading

PREFACE = b"PRI * HTTP/2.0\r\n\r\nSM\r\n\r\n"

DATA = 0x0
HEADERS = 0x1
SETTINGS = 0x4
PING = 0x6
GOAWAY = 0x7

END_STREAM = 0x1
ACK = 0x1
END_HEADERS = 0x4

# ":status: 200" is entry 8 of the HPACK static table, so the whole header block is one byte.
STATUS_200 = b"\x88"

CERTS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "certs")
CA_FILE = os.path.join(CERTS, "ca.pem")


def frame(frame_type, flags, stream_id, payload=b""):
    return (
        len(payload).to_bytes(3, "big")
        + bytes([frame_type, flags])
        + stream_id.to_bytes(4, "big")
        + payload
    )


class StaleConnectionServer:
    def __init__(self, answers_per_connection=1):
        self.answers_per_connection = answers_per_connection
        self.connections = 0  # TLS connections accepted
        self.requests = 0  # complete requests received, answered or not
        self.answered = 0  # requests answered with 200
        self._lock = threading.Lock()

        self._ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self._ctx.load_cert_chain(
            os.path.join(CERTS, "localhost.pem"),
            os.path.join(CERTS, "localhost-key.pem"),
        )
        self._ctx.set_alpn_protocols(["h2"])

        self._listener = socket.create_server(("127.0.0.1", 0))
        self.port = self._listener.getsockname()[1]
        threading.Thread(target=self._accept, daemon=True).start()

    def url(self, path="/"):
        return f"https://localhost:{self.port}{path}"

    def close(self):
        self._listener.close()

    def _accept(self):
        while True:
            try:
                raw, _ = self._listener.accept()
            except OSError:
                return  # listener closed
            threading.Thread(target=self._serve, args=(raw,), daemon=True).start()

    def _serve(self, raw):
        try:
            conn = self._ctx.wrap_socket(raw, server_side=True)
        except OSError:  # includes ssl.SSLError
            raw.close()
            return

        with self._lock:
            self.connections += 1

        answered_here = 0
        try:
            if _recv_exact(conn, len(PREFACE)) != PREFACE:
                return
            conn.sendall(frame(SETTINGS, 0, 0))

            while True:
                header = _recv_exact(conn, 9)
                length = int.from_bytes(header[:3], "big")
                frame_type, flags = header[3], header[4]
                stream_id = int.from_bytes(header[5:9], "big") & 0x7FFFFFFF
                payload = _recv_exact(conn, length)

                if frame_type == SETTINGS and not flags & ACK:
                    conn.sendall(frame(SETTINGS, ACK, 0))
                elif frame_type == PING and not flags & ACK:
                    conn.sendall(frame(PING, ACK, 0, payload))
                elif frame_type == GOAWAY:
                    return
                elif frame_type in (HEADERS, DATA) and flags & END_STREAM:
                    # the request is complete
                    with self._lock:
                        self.requests += 1
                    if answered_here >= self.answers_per_connection:
                        _close_without_answering(conn)
                        return
                    answered_here += 1
                    with self._lock:
                        self.answered += 1
                    conn.sendall(
                        frame(HEADERS, END_HEADERS | END_STREAM, stream_id, STATUS_200)
                    )
        except (OSError, EOFError):
            pass
        finally:
            conn.close()


def _close_without_answering(conn):
    """
    Closes the connection the way a well-behaved server's idle timeout does: a TLS close_notify,
    then a FIN. libcurl then sees an orderly end of stream with the request unanswered, which is
    the case that fails with "Error in the HTTP2 framing layer".

    Other ways of closing don't reproduce the bug, because libcurl retries them by itself: a FIN
    without close_notify is a TLS error, and closing a socket that still has unread data (e.g. a
    WINDOW_UPDATE frame) makes the kernel send a reset.
    """
    try:
        conn.settimeout(2)
        raw = (
            conn.unwrap()
        )  # sends close_notify and waits for the client's (or its close)
    except (OSError, ValueError):
        return
    try:
        raw.shutdown(socket.SHUT_WR)
        while raw.recv(
            65536
        ):  # drain until the client closes, so the close isn't a reset
            pass
    except OSError:
        pass
    finally:
        raw.close()


def _recv_exact(conn, n):
    buf = b""
    while len(buf) < n:
        chunk = conn.recv(n - len(buf))
        if not chunk:
            raise EOFError
        buf += chunk
    return buf
