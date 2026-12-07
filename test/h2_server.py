"""
A minimal HTTP/2 server which reproduces the following race condition:

1. pg_net sends a request which establishes a new connection.
2. After some time an L4 load balancer notices the idle connection
   and tries to close it by sending a FIN message.
3. In parallel with #2, pg_net tries to send another request by reusing
   the connection established in #1 because we have connection pooling
   enabled.
4. libcurl notices the closed connection and depending on which libcurl
   version is used the behaviour differs. In 8.6.0 or older, libcurl
   opens a new connection and retries the request. In 8.7.0 or newer it
   does not retry it at all.

This change in retry behaviour across versions is what causes customers
to intermittently see the error "Error in the HTTP2 framing layer" in
net._http_response error_msg field on newer libcurl versions.

We use this custom server implementation and not nginx to make this race
deterministic in our test setup. This server responds to `answers_per_connection`
correctly before closing the connection on the next request. An L4 load balancer 
or proxy does this when it drops an idle connection, but that is hard
to rely on in a test.
"""

import socket
import threading
from typing import Final

# The connection preface
PREFACE: Final = b"PRI * HTTP/2.0\r\n\r\nSM\r\n\r\n"

# Frame types
DATA: Final = 0x0
HEADERS: Final = 0x1
SETTINGS: Final = 0x4
PING: Final = 0x6
GOAWAY: Final = 0x7

# Flag bits
END_STREAM: Final = 0x1
ACK: Final = 0x1
END_HEADERS: Final = 0x4

# 200 Status code
STATUS_200: Final = b"\x88"


def frame(frame_type: int, flags: int, stream_id: int, payload: bytes = b"") -> bytes:
    """
    Build a frame to send to the client
    """
    return (
        len(payload).to_bytes(3, "big")
        + bytes([frame_type, flags])
        + stream_id.to_bytes(4, "big")
        + payload
    )


class StaleConnectionServer:
    def __init__(self, answers_per_connection: int = 1) -> None:
        """
        Initialize with `answers_per_connection`. First `answers_per_connection`
        requests will get a 200 response and the next request after that will
        be closed without an answer to mimic the idle connection close.
        """
        self.answers_per_connection = answers_per_connection
        self.connections = 0  # client connections accepted
        self.requests = 0  # complete requests received, answered or not
        self.answered = 0  # requests answered with 200
        self._lock = threading.Lock()

        self._listener: socket.socket = socket.create_server(("127.0.0.1", 0))
        self.port: int = self._listener.getsockname()[1]
        threading.Thread(target=self._accept, daemon=True).start()

    def url(self, path: str = "/") -> str:
        """
        Return the h2c url to which the client sends its requests
        """
        return f"http://h2c.localhost:{self.port}{path}"

    def close(self) -> None:
        """
        Close the listener so that no new connections will
        be accepted by the server.
        """
        self._listener.close()

    def _accept(self) -> None:
        """
        Accept client connections and start a new thread to serve accepted
        connections.
        """
        while True:
            try:
                client, _ = self._listener.accept()
            except OSError:
                return  # listener closed
            threading.Thread(target=self._serve, args=(
                client,), daemon=True).start()

    def _serve(self, client: socket.socket) -> None:
        """
        Serve a connected client
        """
        with self._lock:
            self.connections += 1

        answered_here = 0
        try:
            # If the client did not send a conection preface we terminate
            # the connection because it's a protocol error.
            if _recv_exact(client, len(PREFACE)) != PREFACE:
                return

            # Otherwise we send an empty settings frame.
            client.sendall(frame(SETTINGS, 0, 0))

            # Now we start to read frames and respond
            while True:
                # The first nine octets are the frame header
                header = _recv_exact(client, 9)
                # The first three octets of the header are length in big-endian format
                length = int.from_bytes(header[:3], "big")
                # Next two octets: frame type and flags
                frame_type, flags = header[3], header[4]
                # Next four octets is stream id in big-endian format
                # Only 31 bits are used hence the & with 0x7FFFFFFF
                stream_id = int.from_bytes(header[5:9], "big") & 0x7FFFFFFF
                # The frame's payload
                payload = _recv_exact(client, length)

                # Acknowledge the settings frame
                if frame_type == SETTINGS and not flags & ACK:
                    client.sendall(frame(SETTINGS, ACK, 0))
                # Reply to the ping frame
                elif frame_type == PING and not flags & ACK:
                    client.sendall(frame(PING, ACK, 0, payload))
                # On GOAWAY we close the connection
                elif frame_type == GOAWAY:
                    return
                # Handle headers and data frames
                elif frame_type in (HEADERS, DATA) and flags & END_STREAM:
                    with self._lock:
                        self.requests += 1
                    if answered_here >= self.answers_per_connection:
                        _close_without_answering(client)
                        return
                    answered_here += 1
                    with self._lock:
                        self.answered += 1
                    client.sendall(
                        frame(HEADERS, END_HEADERS |
                              END_STREAM, stream_id, STATUS_200)
                    )
        except (OSError, EOFError):
            pass
        finally:
            client.close()


def _close_without_answering(client: socket.socket) -> None:
    """
    Mimic a load balancer closing an idle connection. Send a FIN after reading the request
    and then drain the socket until the client closes. This exact sequence is important
    to hit the libcurl's code which handle connection close during the race condition. A
    TCP RST would make libcurl retry the request, hence we avoid that.
    """
    try:
        client.settimeout(2)
        client.shutdown(socket.SHUT_WR)
        while client.recv(65536):
            pass
    except OSError:
        pass


def _recv_exact(client: socket.socket, n: int) -> bytes:
    """
    Reads n bytes from the client socket into a buffer and returns it
    """
    buf = b""
    while len(buf) < n:
        chunk = client.recv(n - len(buf))
        if not chunk:
            raise EOFError
        buf += chunk
    return buf
