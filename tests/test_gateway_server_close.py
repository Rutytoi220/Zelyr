"""Regression test for _GatewayServer.server_close() when bind fails before extra_servers is set."""

from __future__ import annotations

import errno
import socket

import pytest

from zelyr.engine.gateway import create_gateway_server


def test_gateway_server_close_before_extra_servers_initialized() -> None:
    """Binding to an already-in-use port must raise OSError, not AttributeError."""
    blocker = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    blocker.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    blocker.bind(("127.0.0.1", 0))
    blocker.listen(1)
    port = blocker.getsockname()[1]
    try:
        with pytest.raises(OSError) as exc_info:
            create_gateway_server(host="127.0.0.1", port=port)
        assert exc_info.value.errno == errno.EADDRINUSE
    finally:
        blocker.close()
