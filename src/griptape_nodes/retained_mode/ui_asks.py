"""Questions the engine puts to the connected editors, and the answers they send back.

The engine sends an editor a question as an app event naming an `ask_id`, and the editor that owns the part of
the interface the question is about answers with `ReportUITargetAnswerRequest`. Between the two, the handler
that asked is parked here, so a request such as `ShowUITargetRequest` can return what the editor said.
"""

from __future__ import annotations

import asyncio
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import TYPE_CHECKING

from griptape_nodes.retained_mode.events.base_events import AppEvent

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from griptape_nodes.retained_mode.events.app_events import ReportUITargetAnswerRequest
    from griptape_nodes.retained_mode.events.base_events import AppPayload
    from griptape_nodes.retained_mode.managers.event_manager import EventManager

# How long a question waits for an editor. The editor says a part is missing only after it has waited for the
# part to be drawn (3 seconds) and run whatever opens it, so this has to be longer than that.
UI_ASK_TIMEOUT_S = 10.0

# How long to keep waiting for another editor once one has answered without settling the question. A second
# editor shows a part only after it has waited for it to be drawn (3 seconds), so this matches that wait.
UI_ASK_UNSETTLED_GRACE_S = 3.0


# The reply topic of the one client a question is for, such as the editor window whose chat agent made the tool
# call that asks it. None asks every editor on the session.
_asking_client_topic: ContextVar[str | None] = ContextVar("_ui_asks_asking_client_topic", default=None)


@contextmanager
def asking_for_client(topic: str | None) -> Iterator[None]:
    """Send the questions asked inside this block to the client listening on `topic` alone; None asks everyone."""
    token = _asking_client_topic.set(topic)
    try:
        yield
    finally:
        _asking_client_topic.reset(token)


@dataclass
class _Question:
    """A question being asked: the loop it waits on and the answers that have come in for it."""

    loop: asyncio.AbstractEventLoop
    answers: asyncio.Queue[ReportUITargetAnswerRequest]


class PendingUIAsks:
    """The questions put to the editors that are still waiting for an answer, by `ask_id`."""

    def __init__(self) -> None:
        self._waiting: dict[str, _Question] = {}

    async def ask(
        self,
        event_manager: EventManager,
        make_event: Callable[[str], AppPayload],
        *,
        settles: Callable[[ReportUITargetAnswerRequest], bool] | None = None,
    ) -> ReportUITargetAnswerRequest | None:
        """Send the editors `make_event(ask_id)` and return the answer that settles it, or None when none comes in time.

        By default the first answer settles the question. Pass `settles` when an answer can fall short, as when
        two editors both own an id and the one without the target answers that it did not show it. The first
        answer `settles` accepts is returned at once. One it rejects is held, and if no other editor settles the
        question within `UI_ASK_UNSETTLED_GRACE_S`, the held answer is returned.

        The question goes to the client `asking_for_client` names, or to every editor on the session.

        Runs on the engine's loop. Whether an editor is connected is not known here, so a question nobody can
        answer waits out the whole timeout.
        """
        ask_id = uuid.uuid4().hex
        loop = asyncio.get_running_loop()
        question = _Question(loop=loop, answers=asyncio.Queue())
        self._waiting[ask_id] = question
        event_manager.put_event(AppEvent(payload=make_event(ask_id), response_topic=_asking_client_topic.get()))
        try:
            return await self._settled_answer(question, settles)
        finally:
            del self._waiting[ask_id]

    def answer(self, answer: ReportUITargetAnswerRequest) -> bool:
        """Hand an editor's answer to the question waiting for it. False when nothing is waiting.

        Safe from any thread. The question may be waiting on another loop than the one the answer arrives on,
        as a request made from a script's thread does.
        """
        question = self._waiting.get(answer.ask_id)
        if question is None:
            return False
        question.loop.call_soon_threadsafe(question.answers.put_nowait, answer)
        return True

    @staticmethod
    async def _settled_answer(
        question: _Question, settles: Callable[[ReportUITargetAnswerRequest], bool] | None
    ) -> ReportUITargetAnswerRequest | None:
        """The first answer that settles the question, else the first answer, else None when the time runs out."""
        deadline = question.loop.time() + UI_ASK_TIMEOUT_S
        held: ReportUITargetAnswerRequest | None = None
        while True:
            remaining = max(deadline - question.loop.time(), 0)
            try:
                answer = await asyncio.wait_for(question.answers.get(), timeout=remaining)
            except TimeoutError:
                return held
            if settles is None or settles(answer):
                return answer
            if held is None:
                held = answer
                deadline = min(deadline, question.loop.time() + UI_ASK_UNSETTLED_GRACE_S)
