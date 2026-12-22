"""The sidebar agent's tool for asking the user to pick between options.

`pydantic-ai-harness`'s `AskUser` owns the tool, its schema, and its limits. With no
answerer, a question ends the run with ``DeferredToolRequests``, like a call waiting for
approval. The user answers by sending a message, whether they click an option or type.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from pydantic_ai_harness.ask_user import TOOL_NAME as ASK_USER_TOOL_NAME
from pydantic_ai_harness.ask_user import AskUser

if TYPE_CHECKING:
    from collections.abc import Sequence

    from pydantic_ai.messages import ToolCallPart

ASK_USER_INSTRUCTIONS = (
    "Asking the user:\n"
    f"  - Call {ASK_USER_TOOL_NAME} only when you cannot continue until the user picks between a few "
    "distinct options. The user sees the options as buttons.\n"
    "  - Ask everything else in plain text, including open-ended questions, conversational questions, "
    "and offers of further help.\n"
    "  - Ask one question at a time unless the answers depend on each other.\n"
    "  - Ask before you act: do not call other tools in the same step. The user answers in their next "
    "message, which may be one of the options or their own words.\n"
)


class SidebarAskUser(AskUser[Any]):
    """`AskUser` with guidance that keeps ordinary questions in prose."""

    def get_instructions(self) -> str:
        return ASK_USER_INSTRUCTIONS


def build_ask_user() -> SidebarAskUser:
    """The question tool, set to pause the run rather than wait inside it."""
    return SidebarAskUser(answerer=None)


def is_question(call: ToolCallPart) -> bool:
    """Whether the call asks the user a question, so a message answers it rather than an approval."""
    return call.tool_name == ASK_USER_TOOL_NAME


def calls_to_show(waiting: Sequence[ToolCallPart]) -> list[ToolCallPart]:
    """The waiting calls to put to the user.

    A question comes first: calls made beside it were written before its answer was known, so
    they are left out while one is waiting.
    """
    questions = [call for call in waiting if is_question(call)]
    return questions or list(waiting)
