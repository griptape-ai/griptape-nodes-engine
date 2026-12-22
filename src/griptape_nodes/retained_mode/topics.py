"""Pub/sub topic names that engines, apps and clients share. Callers supply every id.

| Topic | Carries |
|---|---|
| `request` | requests addressed to no engine in particular |
| `sessions/<id>/request` | requests to the engine that holds the session |
| `sessions/<id>/response` | app events, execution events, and results that name no reply topic |
| `sessions/<id>/clients/<id>/response` | the results of one client's own requests |
| `clients/<id>/response` | the same, for a client that knows no session, such as a `RequestClient` given none |
| `sessions/<id>/workers/<id>/request` | requests to one worker engine of the session |
| `sessions/<id>/workers/<id>/response` | that worker's results |
| `engines/<id>/request` | requests addressed to one engine |
| `engines/<id>/response` | replies to one engine's requests, or the session topic's traffic with no session |
"""

from __future__ import annotations

# Topic the MCP server and other API clients send requests on, addressed to no engine in particular.
REQUEST_TOPIC = "request"


def session_request_topic(session_id: str) -> str:
    """Topic the session owner (orchestrator) receives requests on."""
    return f"sessions/{session_id}/request"


def session_response_topic(session_id: str) -> str:
    """Topic everyone on the session hears: app events, execution events, and results that name no reply topic."""
    return f"sessions/{session_id}/response"


def client_response_topic(session_id: str | None, client_id: str) -> str:
    """Topic one client takes the results of its own requests on: under its session, or alone with None."""
    if session_id:
        return f"sessions/{session_id}/clients/{client_id}/response"
    return f"clients/{client_id}/response"


def is_client_response_topic(topic: str, session_id: str) -> bool:
    """Whether `topic` is the `client_response_topic` of some client of the session `session_id`."""
    prefix = f"sessions/{session_id}/clients/"
    suffix = "/response"
    if not topic.startswith(prefix) or not topic.endswith(suffix):
        return False
    client_id = topic[len(prefix) : -len(suffix)]
    return bool(client_id) and "/" not in client_id


def engine_request_topic(engine_id: str) -> str:
    """Topic one engine receives directly-addressed requests on."""
    return f"engines/{engine_id}/request"


def engine_response_topic(engine_id: str) -> str:
    """Topic one engine's results are addressed to."""
    return f"engines/{engine_id}/response"


def engine_id_of_response_topic(topic: str) -> str | None:
    """The engine an `engine_response_topic` names, or None for any other topic."""
    prefix, _, rest = topic.partition("/")
    engine_id, _, suffix = rest.partition("/")
    if prefix == "engines" and suffix == "response" and engine_id:
        return engine_id
    return None


def default_response_topic(engine_id: str | None, session_id: str | None) -> str:
    """Topic everyone on the session hears, or with no session, the engine's response topic."""
    if session_id:
        return session_response_topic(session_id)
    if engine_id:
        return engine_response_topic(engine_id)
    return "response"
