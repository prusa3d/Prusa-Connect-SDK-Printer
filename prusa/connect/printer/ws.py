"""WebSocket transport for Connect SDK — telemetry and events."""
import json
import random
from logging import getLogger
from math import inf
from threading import Event, Lock, Thread
from time import monotonic
from typing import Callable, Optional, Tuple

import websocket  # type: ignore

from . import const

log = getLogger("connect-printer")


class PrinterWS:
    """Persistent WebSocket connection to Connect.

    Runs WebSocketApp.run_forever() in a background daemon thread so that
    Printer.loop (synchronous/threaded) can call send() without blocking.
    Incoming frames are forwarded to the on_message callback supplied at
    construction (Printer.handle_ws_message).
    """

    def __init__(self, on_message: Callable[[str], None]):
        self._on_message = on_message
        self._ws: Optional[websocket.WebSocketApp] = None
        self._thread: Optional[Thread] = None
        self._open_event = Event()
        self._send_lock = Lock()
        # HTTP status of the refused handshake of the last connect()
        self.status_code: Optional[int] = None
        # the last connect() reached the server, which did not answer
        # the handshake in time
        self.timed_out = False
        # (url, token) of the last connection attempt
        self._target: Optional[Tuple[str, str]] = None
        # Reconnect backoff: seconds of the last wait and when to try next
        self._backoff = 0.0
        self._retry_at = 0.0

    @property
    def connected(self) -> bool:
        """True when the WebSocket handshake completed and socket is open."""
        return (self._ws is not None and self._ws.sock is not None
                and self._ws.sock.connected)

    def ensure_connected(self, url: str, token: str,
                         make_headers: Callable[[], dict]) -> bool:
        """Connect when not connected or when url or token change.

        Failed attempts in a row back off 1, 2, 4 ... WS_MAX_BACKOFF
        seconds with jitter, a successful one starts over. A new url
        or token is tried right away. A refused token (401, 403) is not
        tried again until retry_now() or a new token.

        make_headers is called only when connecting.
        Returns True when a connection attempt was made.
        """
        target = (url, token)
        if target != self._target:
            self._target = target
            self._backoff = 0.0
            self._retry_at = 0.0
        elif self.connected or monotonic() < self._retry_at:
            return False

        self.connect(url, make_headers())
        if self.connected:
            self._backoff = 0.0
        elif self.status_code in (401, 403):
            self._retry_at = inf
            log.warning("WS token refused (%d), waiting for a new one",
                        self.status_code)
        else:
            self._backoff = min(max(self._backoff * 2, 1.0),
                                const.WS_MAX_BACKOFF)
            wait = random.uniform(self._backoff / 2, self._backoff)
            self._retry_at = monotonic() + wait
            log.warning("WS connection failed, next attempt in %.1f s", wait)
        return True

    def retry_now(self) -> None:
        """Let the next ensure_connected() try without waiting."""
        self._retry_at = 0.0

    def connect(self, url: str, headers: dict) -> None:
        """(Re)connect to *url* using *headers* for the WS handshake.

        Blocks until on_open fires or CONNECTION_TIMEOUT elapses.
        Safe to call when already connected — disconnects first.
        When the server refuses the handshake, status_code holds
        its HTTP status. When the server was reached (TCP and TLS),
        but did not answer the handshake in time, timed_out is True.
        A lookup or a connection that hangs is not a timeout of the server.
        """
        self.disconnect()
        self._open_event.clear()
        self.status_code = None
        self.timed_out = False

        header_list = [
            f"{key}: {value}" for key, value in headers.items()
            if value is not None
        ]

        self._ws = websocket.WebSocketApp(
            url,
            header=header_list,
            subprotocols=[const.WS_SUBPROTOCOL],
            on_open=self._handle_open,
            on_message=self._handle_message,
            on_error=self._handle_error,
            on_close=self._handle_close,
        )

        self._thread = Thread(
            target=self._ws.run_forever,
            kwargs={
                "ping_interval": 30,
                "ping_timeout": 10,
            },
            daemon=True,
        )
        self._thread.start()

        if not self._open_event.wait(timeout=const.CONNECTION_TIMEOUT):
            self.timed_out = self._socket_open()
            log.warning("WS connect timed out: %s", url)

    def _socket_open(self) -> bool:
        """True when the TCP (and TLS) connection to the server is open.

        websocket-client sets the socket only after it connected.
        """
        app_sock = self._ws.sock if self._ws is not None else None
        return getattr(app_sock, "sock", None) is not None

    def disconnect(self) -> None:
        """Close the WebSocket and wait for the background thread to stop."""
        if self._ws is not None:
            self._ws.close()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=const.CONNECTION_TIMEOUT)
        self._ws = None
        self._thread = None

    def send(self, payload: dict) -> bool:
        """Serialize *payload* to JSON and send as a text frame.

        Returns True on success, False when not connected or on any error.
        Thread-safe (one send at a time via lock).
        """
        if not self.connected:
            log.warning("WS not connected, dropping: %s", payload)
            return False
        try:
            with self._send_lock:
                self._ws.send(json.dumps(payload))  # type: ignore[union-attr]
            return True
        except Exception:  # pylint: disable=broad-except
            log.exception("WS send failed")
            return False

    # --- internal WebSocketApp callbacks ---

    def _handle_open(self, _ws) -> None:
        log.debug("WS connection opened")
        self._open_event.set()

    def _handle_message(self, _ws, message: str) -> None:
        self._on_message(message)

    def _handle_error(self, app, error) -> None:
        log.error("WS error: %s", error)
        # a late error of a previous connection must not be taken
        if (app is self._ws
                and isinstance(error, websocket.WebSocketBadStatusException)):
            self.status_code = error.status_code
        self._open_event.set()  # unblock connect() if still waiting

    def _handle_close(self, _ws, close_code, close_msg) -> None:
        log.debug("WS closed: %s %s", close_code, close_msg)
