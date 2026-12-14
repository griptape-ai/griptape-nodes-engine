from __future__ import annotations

import logging
from http import HTTPStatus
from typing import TYPE_CHECKING

import pytest
from starlette.testclient import TestClient

from griptape_nodes.servers.mcp import build_mcp_server_app

if TYPE_CHECKING:
    from collections.abc import Iterator

    import httpx2

_PORT = 8125
_TOKEN = "test-token"  # noqa: S105
_INITIALIZE = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "test", "version": "0"}},
}
_MCP_HEADERS = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}


@pytest.fixture
def loopback_client() -> Iterator[TestClient]:
    """A client for a server bound to loopback that requires the token."""
    app = build_mcp_server_app("127.0.0.1", _PORT, token=lambda: _TOKEN, require_token=True)
    with TestClient(app, base_url=f"http://localhost:{_PORT}") as client:
        yield client


def _initialize(client: TestClient, headers: dict[str, str]) -> httpx2.Response:
    return client.post("/mcp/", json=_INITIALIZE, headers={**_MCP_HEADERS, **headers})


class TestToken:
    def test_a_request_with_the_token_is_served(self, loopback_client: TestClient) -> None:
        response = _initialize(loopback_client, {"Authorization": f"Bearer {_TOKEN}"})
        assert response.status_code == HTTPStatus.OK

    def test_a_request_without_a_token_is_refused(self, loopback_client: TestClient) -> None:
        response = _initialize(loopback_client, {})
        assert response.status_code == HTTPStatus.UNAUTHORIZED
        assert response.headers["WWW-Authenticate"] == "Bearer"

    def test_a_request_with_the_wrong_token_is_refused(self, loopback_client: TestClient) -> None:
        response = _initialize(loopback_client, {"Authorization": "Bearer not-the-token"})
        assert response.status_code == HTTPStatus.UNAUTHORIZED

    def test_the_refusal_says_how_to_connect(self, loopback_client: TestClient) -> None:
        response = _initialize(loopback_client, {})
        assert "Settings > MCP Servers > Connect Other Apps" in response.text

    def test_only_the_first_refusal_is_logged(
        self, loopback_client: TestClient, caplog: pytest.LogCaptureFixture
    ) -> None:
        with caplog.at_level(logging.WARNING, logger="griptape_nodes"):
            _initialize(loopback_client, {})
            _initialize(loopback_client, {})
        refusals = [record for record in caplog.records if "Refused a connection" in record.getMessage()]
        assert len(refusals) == 1

    def test_the_scheme_is_case_insensitive(self, loopback_client: TestClient) -> None:
        response = _initialize(loopback_client, {"Authorization": f"bearer {_TOKEN}"})
        assert response.status_code == HTTPStatus.OK

    def test_another_scheme_is_refused(self, loopback_client: TestClient) -> None:
        response = _initialize(loopback_client, {"Authorization": f"Basic {_TOKEN}"})
        assert response.status_code == HTTPStatus.UNAUTHORIZED

    def test_library_endpoints_require_the_token_too(self, loopback_client: TestClient) -> None:
        response = loopback_client.post("/mcp/libraries/acme/", json=_INITIALIZE, headers=_MCP_HEADERS)
        assert response.status_code == HTTPStatus.UNAUTHORIZED

    def test_opting_out_serves_requests_without_a_token(self) -> None:
        app = build_mcp_server_app("127.0.0.1", _PORT, token=lambda: _TOKEN, require_token=False)
        with TestClient(app, base_url=f"http://localhost:{_PORT}") as client:
            assert _initialize(client, {}).status_code == HTTPStatus.OK


class TestDnsRebinding:
    """A loopback server refuses requests addressed to any other name, even with the token."""

    @pytest.mark.parametrize("host", [f"localhost:{_PORT}", f"127.0.0.1:{_PORT}"])
    def test_loopback_names_are_served(self, loopback_client: TestClient, host: str) -> None:
        response = _initialize(loopback_client, {"Authorization": f"Bearer {_TOKEN}", "Host": host})
        assert response.status_code == HTTPStatus.OK

    def test_a_client_behind_a_port_forward_is_served(self, loopback_client: TestClient) -> None:
        response = _initialize(loopback_client, {"Authorization": f"Bearer {_TOKEN}", "Host": "localhost:9000"})
        assert response.status_code == HTTPStatus.OK

    def test_a_foreign_host_is_refused(self, loopback_client: TestClient) -> None:
        response = _initialize(
            loopback_client, {"Authorization": f"Bearer {_TOKEN}", "Host": f"attacker.example:{_PORT}"}
        )
        assert response.status_code == HTTPStatus.MISDIRECTED_REQUEST

    def test_a_foreign_origin_is_refused(self, loopback_client: TestClient) -> None:
        response = _initialize(
            loopback_client, {"Authorization": f"Bearer {_TOKEN}", "Origin": "http://attacker.example"}
        )
        assert response.status_code == HTTPStatus.FORBIDDEN

    def test_a_loopback_origin_is_served(self, loopback_client: TestClient) -> None:
        response = _initialize(
            loopback_client, {"Authorization": f"Bearer {_TOKEN}", "Origin": f"http://localhost:{_PORT}"}
        )
        assert response.status_code == HTTPStatus.OK

    def test_a_server_bound_to_all_interfaces_accepts_lan_names(self) -> None:
        app = build_mcp_server_app("0.0.0.0", _PORT, token=lambda: _TOKEN, require_token=True)  # noqa: S104
        with TestClient(app, base_url=f"http://render-01:{_PORT}") as client:
            assert _initialize(client, {"Authorization": f"Bearer {_TOKEN}"}).status_code == HTTPStatus.OK
