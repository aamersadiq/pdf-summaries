"""A real HTTP server on 127.0.0.1 that can answer slowly, for the call time-limit tests.

``httpx.MockTransport`` never touches a socket, so it cannot show a read that blocks or a
connection that the client closes. This server can: it answers each request in one of
three ways and records when a client hangs up before the answer is complete.

- ``"ok"``: answers at once.
- ``"trickle"``: sends the headers, then one space every ``interval`` seconds (JSON allows
  leading whitespace), then the body. No single read waits long, but the whole answer
  takes ``trickle_seconds``.
- ``"hold"``: reads the request and sends nothing for ``trickle_seconds``.

With ``tls`` (a server ``SSLContext``) it speaks HTTPS, as the Claude API does.
"""

import json
import select
import socket
import ssl
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Literal

Mode = Literal["ok", "trickle", "hold"]


class SlowServer:
    def __init__(
        self,
        body: dict[str, object],
        *,
        mode: Mode = "ok",
        trickle_seconds: float = 8.0,
        interval: float = 0.2,
        headers: dict[str, str] | None = None,
        tls: ssl.SSLContext | None = None,
    ) -> None:
        self.body = json.dumps(body).encode()
        self.mode = mode
        self.trickle_seconds = trickle_seconds
        self.interval = interval
        self.headers = headers or {}
        self.tls = tls
        self.requests = 0
        self.client_closed = threading.Event()
        """Set when a client hung up before the whole answer was sent."""
        self.answered = threading.Event()
        """Set when a whole answer was sent."""
        self._stop = threading.Event()
        self._listener = socket.create_server(("127.0.0.1", 0))
        self._listener.settimeout(0.1)
        self.port: int = self._listener.getsockname()[1]
        self._thread = threading.Thread(target=self._serve, name="slow-server", daemon=True)

    @property
    def url(self) -> str:
        return f"{'https' if self.tls else 'http'}://127.0.0.1:{self.port}"

    # -- serving --------------------------------------------------------------------

    def _serve(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self._listener.accept()
            except TimeoutError:
                continue
            except OSError:
                return
            conn.settimeout(5)
            try:
                if self.tls is not None:
                    conn = self.tls.wrap_socket(conn, server_side=True)
            except OSError:
                conn.close()
                continue
            with conn:
                self._handle(conn)

    def _handle(self, conn: socket.socket) -> None:
        try:
            self._read_request(conn)
        except OSError:
            return
        self.requests += 1
        head = [
            "HTTP/1.1 200 OK",
            "Content-Type: application/json",
            "Connection: close",
            *(f"{k}: {v}" for k, v in self.headers.items()),
        ]
        if self.mode == "ok":
            head.append(f"Content-Length: {len(self.body)}")
        head_bytes = ("\r\n".join(head) + "\r\n\r\n").encode()
        try:
            if self.mode == "hold":
                if self._wait_for_hangup(conn, self.trickle_seconds):
                    return
                conn.sendall(head_bytes + self.body)
            elif self.mode == "trickle":
                conn.sendall(head_bytes)
                ends = time.monotonic() + self.trickle_seconds
                while time.monotonic() < ends:
                    if self._wait_for_hangup(conn, self.interval):
                        return
                    conn.sendall(b" ")
                conn.sendall(self.body)
            else:
                conn.sendall(head_bytes + self.body)
        except OSError:
            self.client_closed.set()
            return
        self.answered.set()

    def _wait_for_hangup(self, conn: socket.socket, seconds: float) -> bool:
        """Wait up to ``seconds``; True (and ``client_closed`` set) if the client hung up."""
        ends = time.monotonic() + seconds
        while (left := ends - time.monotonic()) > 0 and not self._stop.is_set():
            readable, _, _ = select.select([conn], [], [], min(left, 0.05))
            if readable:
                try:
                    data = conn.recv(1)
                except OSError:
                    data = b""
                if not data:
                    self.client_closed.set()
                    return True
        return self._stop.is_set()

    @staticmethod
    def _read_request(conn: socket.socket) -> None:
        data = b""
        while b"\r\n\r\n" not in data:
            chunk = conn.recv(65536)
            if not chunk:
                raise OSError("client closed before the request ended")
            data += chunk
        head, _, rest = data.partition(b"\r\n\r\n")
        length = 0
        for line in head.split(b"\r\n")[1:]:
            name, _, value = line.partition(b":")
            if name.strip().lower() == b"content-length":
                length = int(value.strip())
        while len(rest) < length:
            chunk = conn.recv(65536)
            if not chunk:
                raise OSError("client closed before the request ended")
            rest += chunk

    # -- lifecycle ------------------------------------------------------------------

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(timeout=5)
        self._listener.close()


@contextmanager
def slow_server(body: dict[str, object], **kwargs: object) -> Iterator[SlowServer]:
    server = SlowServer(body, **kwargs)  # type: ignore[arg-type]
    server.start()
    try:
        yield server
    finally:
        server.stop()
