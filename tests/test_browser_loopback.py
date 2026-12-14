"""Fixture contracts only: no browser policies or machine settings are changed."""

import errno
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler

import pytest

from helpers import loopback


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(204)
        self.end_headers()

    def log_message(self, *args):
        pass


def test_two_live_listeners_are_distinct_and_closed_on_exception():
    with pytest.raises(RuntimeError, match="injected fixture failure"):
        with loopback.loopback_server(_Handler) as a, loopback.loopback_server(_Handler) as b:
            assert a.server_port != b.server_port
            for server in (a, b):
                host, port = server.socket.getsockname()
                assert host == "127.0.0.1" and 49152 <= port <= 65535
                conn = HTTPConnection(host, port, timeout=3)
                try:
                    conn.request("GET", "/")
                    with conn.getresponse() as response:
                        assert response.status == 204
                finally:
                    conn.close()
            raise RuntimeError("injected fixture failure")
    assert a.fileno() == b.fileno() == -1


@pytest.mark.parametrize("terminal,attempts", [(errno.EBADF, 3), (errno.EADDRINUSE, 32)])
def test_bind_retries_conflicts_only_and_stops(monkeypatch, terminal, attempts):
    tried = []

    def reject(address, handler):
        tried.append(address)
        code = {1: errno.EADDRINUSE, 2: errno.EACCES}.get(len(tried), terminal)
        raise OSError(code, "injected bind error")

    monkeypatch.setattr(loopback, "_LoopbackServer", reject)
    with pytest.raises(OSError) as error:
        with loopback.loopback_server(_Handler):
            pytest.fail("bind failure must not start a listener")
    assert error.value.errno == terminal
    assert len(tried) == len(set(tried)) == attempts
    assert all(host == "127.0.0.1" and 49152 <= port <= 65535 for host, port in tried)
