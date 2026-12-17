from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

import pytest

from griptape_nodes.retained_mode.events.app_events import (
    ShowUITargetEvent,
    ShowUITargetRequest,
    ShowUITargetResultFailure,
    ShowUITargetResultSuccess,
)
from griptape_nodes.retained_mode.events.base_events import AppEvent
from griptape_nodes.retained_mode.request_handlers import RequestScope
from griptape_nodes.servers.mcp import ENGINE_TOOLS

if TYPE_CHECKING:
    from griptape_nodes.retained_mode.engine import Engine


@pytest.fixture
def queue(engine: Engine) -> asyncio.Queue:
    """The engine's outgoing events, so a test can read what it sent to the editors."""
    queue: asyncio.Queue = asyncio.Queue()
    engine.event_manager.initialize_queue(queue)
    return queue


def _shown(queue: asyncio.Queue) -> list[ShowUITargetEvent]:
    events: list[Any] = []
    while not queue.empty():
        events.append(queue.get_nowait())
    return [e.payload for e in events if isinstance(e, AppEvent) and isinstance(e.payload, ShowUITargetEvent)]


class TestShowUITarget:
    def test_the_editors_are_sent_the_target_and_args(self, engine: Engine, queue: asyncio.Queue) -> None:
        result = engine.handle_request(
            ShowUITargetRequest(target="editor.parameter", args={"node": "Text One", "parameter": "text"})
        )

        assert isinstance(result, ShowUITargetResultSuccess)
        assert [(e.target, e.args) for e in _shown(queue)] == [
            ("editor.parameter", {"node": "Text One", "parameter": "text"})
        ]

    def test_it_needs_no_workflow(self, engine: Engine) -> None:
        scope = engine.event_manager.get_scope_for_request_type(ShowUITargetRequest)

        assert scope is RequestScope.HOST

    def test_an_id_nobody_knows_still_succeeds(self, engine: Engine, queue: asyncio.Queue) -> None:
        result = engine.handle_request(ShowUITargetRequest(target="somewhere.not.real"))

        assert isinstance(result, ShowUITargetResultSuccess)
        assert [e.target for e in _shown(queue)] == ["somewhere.not.real"]

    def test_the_target_is_trimmed(self, engine: Engine, queue: asyncio.Queue) -> None:
        engine.handle_request(ShowUITargetRequest(target="  editor.panel.chat\n"))

        assert [e.target for e in _shown(queue)] == ["editor.panel.chat"]

    @pytest.mark.parametrize("target", ["", "   "])
    def test_a_blank_target_fails_without_an_event(self, engine: Engine, queue: asyncio.Queue, target: str) -> None:
        result = engine.handle_request(ShowUITargetRequest(target=target))

        assert isinstance(result, ShowUITargetResultFailure)
        assert "no target" in str(result.result_details)
        assert _shown(queue) == []

    def test_the_mcp_server_offers_it(self) -> None:
        assert ENGINE_TOOLS["ShowUITargetRequest"].request_type is ShowUITargetRequest
