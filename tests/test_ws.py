"""Tests for the WebSocket transport (PrinterWS) without real sockets"""
import json
import re
import socket
from base64 import b64encode
from hashlib import sha1
from threading import Thread
from typing import Any, ClassVar, List
from unittest.mock import Mock

import pytest

from prusa.connect.printer import ws as ws_module
from prusa.connect.printer.ws import PrinterWS

URL = "ws://connect.example/p/ws"


class FakeApp:
    """Replacement of websocket.WebSocketApp"""
    instances: ClassVar[List[Any]] = []
    opens = True  # the handshake succeeds
    reached = False  # the server was reached, the handshake does not end
    error = None  # handshake error reported instead of opening

    def __init__(self, url, **callbacks):
        self.url = url
        self.callbacks = callbacks
        self.sock = None
        self.sent = []
        self.closed = False
        self.run_kwargs = None
        FakeApp.instances.append(self)

    def run_forever(self, **kwargs):
        """Pretend to be the connection thread"""
        self.run_kwargs = kwargs
        if FakeApp.error is not None:
            self.callbacks["on_error"](self, FakeApp.error)
        elif FakeApp.opens:
            self.sock = Mock(connected=True)
            self.callbacks["on_open"](self)
        elif FakeApp.reached:
            self.sock = Mock(connected=False, sock=Mock())

    def send(self, data):
        """Remember what was sent"""
        self.sent.append(data)

    def close(self):
        """Remember the close"""
        self.closed = True


@pytest.fixture(name="app_cls")
def fixture_app_cls(monkeypatch):
    """Patch WebSocketApp, the connection opens as soon as it runs"""
    FakeApp.instances = []
    FakeApp.opens = True
    FakeApp.reached = False
    FakeApp.error = None
    monkeypatch.setattr(ws_module.websocket, "WebSocketApp", FakeApp)
    return FakeApp


def test_not_connected():
    """Nothing is sent without a connection"""
    sock = PrinterWS(Mock())
    assert not sock.connected
    assert not sock.send({"a": 1})
    sock.disconnect()  # harmless


def test_connect_and_send(app_cls):
    """Headers are passed to the handshake and payload is sent as JSON"""
    sock = PrinterWS(Mock())
    sock.connect(URL, {"Token": "t", "Skipped": None, "Fingerprint": "f"})
    app = app_cls.instances[0]
    assert app.url == URL
    assert app.callbacks["header"] == ["Token: t", "Fingerprint: f"]
    assert app.callbacks["subprotocols"] == ["prusa-connect"]
    assert app.run_kwargs == {"ping_interval": 30, "ping_timeout": 10}
    assert sock.connected
    assert sock.send({"a": 1})
    assert [json.loads(i) for i in app.sent] == [{"a": 1}]

    app.sock.connected = False
    assert not sock.connected
    assert not sock.send({"a": 2})
    assert len(app.sent) == 1


def test_connected_without_socket(app_cls):
    """The app without the socket (not opened yet) is not connected"""
    sock = PrinterWS(Mock())
    sock.connect(URL, {})
    app_cls.instances[0].sock = None
    assert not sock.connected


def test_reconnect_closes_previous(app_cls):
    """Connecting again closes the old connection first"""
    sock = PrinterWS(Mock())
    sock.connect(URL, {})
    sock.connect(URL, {})
    first, second = app_cls.instances
    assert first.closed
    assert not second.closed
    sock.disconnect()
    assert second.closed
    assert not sock.connected


def test_send_failure(app_cls):
    """An exception while sending is reported as failure"""
    sock = PrinterWS(Mock())
    sock.connect(URL, {})
    app_cls.instances[0].send = Mock(side_effect=OSError("broken"))
    assert not sock.send({"a": 1})


@pytest.mark.parametrize("reached", [False, True])
def test_connect_timeout(app_cls, monkeypatch, reached):
    """connect() does not block forever when the handshake never ends

    It is a timeout of the server only when the server was reached,
    a lookup or a connection that hangs is not.
    """
    monkeypatch.setattr(ws_module.const, "CONNECTION_TIMEOUT", 0.01)
    app_cls.opens = False
    app_cls.reached = reached
    sock = PrinterWS(Mock())
    sock.connect(URL, {})
    assert not sock.connected
    assert sock.timed_out is reached
    assert sock.status_code is None

    app_cls.opens = True
    sock.connect(URL, {})
    assert sock.connected
    assert not sock.timed_out


def test_callbacks(app_cls):
    """Incoming messages are forwarded, errors unblock connect()"""
    on_message = Mock()
    sock = PrinterWS(on_message)
    sock.connect(URL, {})
    callbacks = app_cls.instances[0].callbacks
    callbacks["on_message"](None, "Jmsg")
    on_message.assert_called_once_with("Jmsg")
    callbacks["on_close"](None, 1000, "bye")

    sock._open_event.clear()  # pylint: disable=protected-access
    callbacks["on_error"](None, OSError("x"))
    assert sock._open_event.is_set()  # pylint: disable=protected-access


def test_refused_status(app_cls):
    """The status of a refused handshake is kept until the next connect"""
    app_cls.error = ws_module.websocket.WebSocketBadStatusException("no", 403)
    sock = PrinterWS(Mock())
    sock.connect(URL, {})
    assert not sock.connected
    assert sock.status_code == 403

    app_cls.error = OSError("unreachable")
    sock.connect(URL, {})
    assert sock.status_code is None
    assert not sock.timed_out
    app_cls.error = None
    sock.connect(URL, {})
    assert sock.connected
    assert sock.status_code is None


def test_late_error_ignored(app_cls):
    """An error of a previous connection doesn't change the status"""
    sock = PrinterWS(Mock())
    sock.connect(URL, {})
    old = app_cls.instances[0]
    sock.connect(URL, {})
    error = ws_module.websocket.WebSocketBadStatusException("no", 401)
    old.callbacks["on_error"](old, error)
    assert sock.status_code is None
    assert sock.connected


ACCEPT_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


class HandshakeServer:
    """A local server answering one WebSocket handshake as told"""

    def __init__(self, answer):
        self.answer = answer  # "ok", "no_protocol" or an HTTP status
        self.request = ""
        self.server = socket.create_server(("127.0.0.1", 0))
        self.url = f"ws://127.0.0.1:{self.server.getsockname()[1]}/p/ws"
        self.thread = Thread(target=self.serve, daemon=True)
        self.thread.start()

    def serve(self):
        """Read the handshake request and answer it"""
        conn, _ = self.server.accept()
        with conn:
            while "\r\n\r\n" not in self.request:
                self.request += conn.recv(1024).decode()
            if isinstance(self.answer, int):
                conn.sendall(f"HTTP/1.1 {self.answer} Refused\r\n"
                             "Content-Length: 0\r\n\r\n".encode())
                return
            key = re.search(r"Sec-WebSocket-Key: (\S+)", self.request)[1]
            # SHA-1 is what RFC 6455 prescribes for the accept key
            digest = sha1((key + ACCEPT_GUID).encode())  # noqa: S324
            accept = b64encode(digest.digest())
            lines = [
                "HTTP/1.1 101 Switching Protocols",
                "Upgrade: websocket",
                "Connection: Upgrade",
                f"Sec-WebSocket-Accept: {accept.decode()}",
            ]
            if self.answer == "ok":
                lines.append("Sec-WebSocket-Protocol: prusa-connect")
            conn.sendall(("\r\n".join(lines) + "\r\n\r\n").encode())
            conn.recv(1024)  # until the client closes

    def close(self):
        """Stop the server"""
        self.server.close()
        self.thread.join(timeout=5)


@pytest.mark.parametrize(("answer", "connected", "status"), [
    ("ok", True, None),
    ("no_protocol", False, None),
    (403, False, 403),
])
def test_real_handshake(monkeypatch, answer, connected, status):
    """The subprotocol is asked for and a refusal keeps its status"""
    monkeypatch.setattr(ws_module.const, "CONNECTION_TIMEOUT", 5)
    server = HandshakeServer(answer)
    sock = PrinterWS(Mock())
    try:
        sock.connect(server.url, {"Token": "t"})
        assert sock.connected is connected
        assert sock.status_code == status
        assert "Sec-WebSocket-Protocol: prusa-connect\r\n" in server.request
        assert "Token: t\r\n" in server.request
    finally:
        sock.disconnect()
        server.close()
