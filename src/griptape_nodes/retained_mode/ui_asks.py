"""Questions the engine puts to the connected editors, and the answers they send back.

The engine sends an editor a question as an app event naming an `ask_id`, and the editor that owns the part of
the interface the question is about answers with `ReportUITargetAnswerRequest`. Between the two, the handler
that asked is parked here, so a request such as `ShowUITargetRequest` can return what the editor said.
"""

from __future__ import annotations

import asyncio
import uuid
from typing import TYPE_CHECKING

from griptape_nodes.retained_mode.events.base_events import AppEvent

if TYPE_CHECKING:
    from collections.abc import Callable

    from griptape_nodes.retained_mode.events.app_events import ReportUITargetAnswerRequest
    from griptape_nodes.retained_mode.events.base_events import AppPayload
    from griptape_nodes.retained_mode.managers.event_manager import EventManager

# How long a question waits for an editor. The editor says a part is missing only after it has waited for the
# part to be drawn (3 seconds) and run whatever opens it, so this has to be longer than that.
UI_ASK_TIMEOUT_S = 10.0


class PendingUIAsks:
    """The questions put to the editors that none has answered yet, by `ask_id`."""

    def __init__(self) -> None:
        self._waiting: dict[str, asyncio.Future[ReportUITargetAnswerRequest]] = {}

    async def ask(
        self, event_manager: EventManager, make_event: Callable[[str], AppPayload]
    ) -> ReportUITargetAnswerRequest | None:
        """Send the editors `make_event(ask_id)` and return the first answer, or None when none comes in time.

        Runs on the engine's loop. Whether an editor is connected is not known here, so a question nobody can
        answer waits out the whole timeout.
        """
        ask_id = uuid.uuid4().hex
        future: asyncio.Future[ReportUITargetAnswerRequest] = asyncio.get_running_loop().create_future()
        self._waiting[ask_id] = future
        event_manager.put_event(AppEvent(payload=make_event(ask_id)))
        try:
            return await asyncio.wait_for(future, timeout=UI_ASK_TIMEOUT_S)
        except TimeoutError:
            return None
        finally:
            del self._waiting[ask_id]

    def answer(self, answer: ReportUITargetAnswerRequest) -> bool:
        """Hand an editor's answer to the question waiting for it. False when nothing is waiting.

        Safe from any thread. The question may be waiting on another loop than the one the answer arrives on,
        as a request made from a script's thread does.
        """
        future = self._waiting.get(answer.ask_id)
        if future is None or future.done():
            return False
        future.get_loop().call_soon_threadsafe(_settle, future, answer)
        return True


def _settle(future: asyncio.Future[ReportUITargetAnswerRequest], answer: ReportUITargetAnswerRequest) -> None:
    # A second editor can answer between the check in `answer` and this running. The first one stands.
    if not future.done():
        future.set_result(answer)
