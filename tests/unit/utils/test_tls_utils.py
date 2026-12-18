"""Unit tests for tls_utils module."""

from __future__ import annotations

import ssl

import pytest
import truststore

from griptape_nodes.utils.tls_utils import websocket_ssl_context


class TestWebsocketSslContext:
    @pytest.fixture(autouse=True)
    def _no_cert_overrides(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("SSL_CERT_FILE", raising=False)
        monkeypatch.delenv("SSL_CERT_DIR", raising=False)

    def test_secure_url_verifies_against_the_os_store(self) -> None:
        """A wss:// connection trusts the OS store, which on macOS is where a proxy's CA lives."""
        context = websocket_ssl_context("wss://api.nodes.griptape.ai/ws/engines/events")

        assert isinstance(context, truststore.SSLContext)
        assert context.verify_mode is ssl.CERT_REQUIRED
        assert context.check_hostname is True

    def test_scheme_is_case_insensitive(self) -> None:
        assert isinstance(websocket_ssl_context("WSS://api.nodes.griptape.ai"), truststore.SSLContext)

    def test_plain_url_gets_no_context(self) -> None:
        """A ws:// URL gets no context, since websockets refuses an ssl argument for one."""
        assert websocket_ssl_context("ws://localhost:8001/ws/engines/events") is None
