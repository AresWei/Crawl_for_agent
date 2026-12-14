"""Keep the actual test listener bound on a browser-compatible loopback port."""

from contextlib import contextmanager
import errno
from http.server import ThreadingHTTPServer
from random import SystemRandom
from threading import Thread


class _LoopbackServer(ThreadingHTTPServer):
    # HTTPServer permits address reuse by default, even on Windows.
    allow_reuse_address = False
    allow_reuse_port = False


def _bind(handler):
    # An OS-assigned port (:0) can be browser-restricted (e.g. 2049, 5061).
    # Bind directly, never probe then reopen. TCPServer closes failed binds.
    ports = SystemRandom().sample(range(49152, 65536), 32)
    for attempt, port in enumerate(ports, 1):
        try:
            return _LoopbackServer(("127.0.0.1", port), handler)
        except OSError as exc:
            # Windows may reserve individual ports or ranges (WSAEACCES).
            retry = (exc.errno in (errno.EADDRINUSE, errno.EACCES)
                     or getattr(exc, "winerror", None) in (10048, 10013))
            if not retry or attempt == len(ports):
                raise


@contextmanager
def loopback_server(handler):
    with _bind(handler) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield server
        finally:
            server.shutdown()
            thread.join(timeout=2)
            if thread.is_alive():
                raise RuntimeError("Loopback fixture did not shut down")
