"""Real-time WebSocket push client for Shad (my.shad.ir)."""

from __future__ import annotations

import json
import threading
from typing import Any, Callable

from websockets.exceptions import WebSocketException
from websockets.sync.client import connect

from . import crypto, i18n

SOCKET_PING_DELAY = 30.0
SOCKET_RETRY_DELAY = 5.0


class ShadSocketClient:
    """Background WebSocket listener for Shad real-time chat & message pushes."""

    def __init__(
        self,
        auth_provider: Callable[[], str | None],
        urls_provider: Callable[[], list[str]],
        on_push: Callable[[dict[str, Any]], None],
        on_status: Callable[[bool, str], None],
    ) -> None:
        self._auth_provider = auth_provider
        self._urls_provider = urls_provider
        self._on_push = on_push
        self._on_status = on_status
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._url_idx = 0

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._run_loop,
            name="shad-ws",
            daemon=True,
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()

    def _next_url(self) -> str:
        urls = self._urls_provider()
        if not urls:
            return "wss://shsocket1.iranlms.ir:80"
        url = urls[self._url_idx % len(urls)]
        self._url_idx = (self._url_idx + 1) % len(urls)
        return url

    def _run_loop(self) -> None:
        while not self._stop_event.is_set():
            auth = self._auth_provider()
            if not auth:
                self._on_status(False, i18n.tr("ws_unauthenticated"))
                self._stop_event.wait(2.0)
                continue

            url = self._next_url()
            self._on_status(False, i18n.tr("ws_connecting"))
            try:
                with connect(
                    url,
                    open_timeout=10,
                    close_timeout=5,
                    additional_headers={
                        "Origin": "https://my.shad.ir",
                        "User-Agent": (
                            "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                            "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
                        ),
                    },
                ) as ws:
                    handshake = {
                        "api_version": "5",
                        "auth": auth,
                        "data": "",
                        "method": "handShake",
                    }
                    ws.send(json.dumps(handshake))
                    self._on_status(True, i18n.tr("ws_connected"))

                    elapsed_since_ping = 0.0
                    while not self._stop_event.is_set():
                        try:
                            raw_msg = ws.recv(timeout=1.0)
                            elapsed_since_ping = 0.0
                            self._handle_frame(raw_msg, auth)
                        except TimeoutError:
                            elapsed_since_ping += 1.0
                            if elapsed_since_ping >= SOCKET_PING_DELAY:
                                ws.send("{}")
                                elapsed_since_ping = 0.0
            except (OSError, WebSocketException, ValueError) as exc:
                self._on_status(False, i18n.tr("ws_disconnected", detail=type(exc).__name__))
            except Exception as exc:
                self._on_status(False, i18n.tr("ws_error", detail=exc))

            if not self._stop_event.is_set():
                self._stop_event.wait(SOCKET_RETRY_DELAY)

        self._on_status(False, i18n.tr("ws_stopped"))

    def _handle_frame(self, raw_msg: str | bytes, auth: str) -> None:
        if isinstance(raw_msg, bytes):
            raw_msg = raw_msg.decode("utf-8", errors="replace")
        if not raw_msg or raw_msg == "{}":
            return
        try:
            frame = json.loads(raw_msg)
        except ValueError:
            return
        if not isinstance(frame, dict):
            return

        if frame.get("type") == "messenger" and frame.get("data_enc"):
            try:
                decrypted = crypto.decrypt_aes_cbc(frame["data_enc"], auth)
                payload = json.loads(decrypted)
            except Exception:
                return
            if isinstance(payload, dict):
                self._on_push(payload)
