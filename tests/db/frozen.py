"""A TCP proxy in front of a database that can stop passing anything on.

The connection stays open and the kernel goes on confirming what arrives, as with a database
whose process is frozen: no TCP limit notices that.
"""

import socket
import threading
from collections.abc import Iterator
from contextlib import contextmanager

from sqlalchemy import make_url


class FreezableProxy:
    def __init__(self, url: str) -> None:
        self._target = make_url(url)
        self.frozen = threading.Event()
        self._closing = threading.Event()
        self._listener = socket.create_server(("127.0.0.1", 0))
        self._listener.settimeout(0.1)
        self._sockets: list[socket.socket] = [self._listener]
        self._threads = [threading.Thread(target=self._accept, daemon=True)]
        self._threads[0].start()

    @property
    def url(self) -> str:
        port = self._listener.getsockname()[1]
        return self._target.set(host="127.0.0.1", port=port).render_as_string(hide_password=False)

    def _accept(self) -> None:
        while not self._closing.is_set():
            try:
                client, _ = self._listener.accept()
            except TimeoutError:
                continue
            except OSError:
                return
            server = socket.create_connection(
                (self._target.host or "localhost", self._target.port or 5432)
            )
            self._sockets += [client, server]
            for source, sink in ((client, server), (server, client)):
                thread = threading.Thread(target=self._pass_on, args=(source, sink), daemon=True)
                self._threads.append(thread)
                thread.start()

    def _pass_on(self, source: socket.socket, sink: socket.socket) -> None:
        try:
            while data := source.recv(65536):
                while self.frozen.is_set() and not self._closing.is_set():
                    self._closing.wait(0.02)
                sink.sendall(data)
            sink.shutdown(socket.SHUT_WR)
        except OSError:
            pass

    def close(self) -> None:
        self._closing.set()
        for sock in self._sockets:
            sock.close()
        for thread in self._threads:
            thread.join(2)


@contextmanager
def freezable(url: str) -> Iterator[FreezableProxy]:
    proxy = FreezableProxy(url)
    try:
        yield proxy
    finally:
        proxy.close()
