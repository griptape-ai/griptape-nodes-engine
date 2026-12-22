"""Per-run approval state for chat-agent tool calls that spend credits or run work.

A gated call ends the run with Pydantic AI's ``DeferredToolRequests`` instead of
executing, and the caller resumes the thread later with ``DeferredToolResults``.

Which calls are gated is decided per toolset (see ``mcp_servers`` and
``image_tools``), but every gate reads the same :class:`ToolApprovalDeps` off
``ctx.deps``. The state has to arrive per run: the engine's MCP toolset is baked
into a cached agent and user MCP toolsets are cached across runs, so anything
captured at construction would go stale the moment the user grants or clears a
permission.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from pydantic_ai.messages import ModelRequest, ModelResponse, RetryPromptPart, ToolReturnPart
from pydantic_ai.tools import DeferredToolResults, ToolDenied

from griptape_nodes.agents.pydantic_ai.ask_user import is_question

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence
    from collections.abc import Set as AbstractSet

    from pydantic_ai.messages import ModelMessage, ModelRequestPart, ToolCallPart


TOOL_DENIED_BY_USER_MESSAGE = (
    "The user declined to run this. Do not retry it or work around it with a different tool. "
    "Answer in text, or ask the user before trying again."
)
"""What the model reads in place of a tool result the user denied."""

TOOL_DENIED_BY_NEW_MESSAGE = "The user sent a new message instead of answering this approval request."
"""What the model reads for a pending call the user skipped by sending another message."""

QUESTION_ANSWERED_BY_NEW_MESSAGE = "The user replied in their next message."
"""What the model reads as the answer to a question, whether the user clicked an option or typed."""

TOOL_HELD_FOR_QUESTION_MESSAGE = (
    "Not run, because you asked the user a question in the same step. The user has not seen or declined this call. "
    "If it is still needed after their answer, call it again."
)
"""What the model reads for a call that was waiting for approval beside a question."""

TOOL_STOPPED_WHILE_RUNNING_MESSAGE = (
    "The user stopped the reply after this started. It may still be running or may have finished. "
    "Check before running it again."
)
"""What the model reads for an approved call that was running when the user cancelled the reply."""


def _always_in_chat_workflow() -> bool:
    return True


@dataclass(frozen=True)
class ToolApprovalDeps:
    """Approval state for one agent run, passed as the run's ``deps``.

    Attributes:
        granted: Grant keys the user approved for the whole conversation. A gated
            call runs without asking when all of its grant keys are in here.
        in_chat_workflow: Whether the run's tool calls act on the workflow the chat is in, which
            the user's tab shows. Read at each call, since a call can move the rest to another
            workflow. Grants for tools that act on a workflow apply only while this is true.
    """

    granted: frozenset[str] = field(default_factory=frozenset)
    in_chat_workflow: Callable[[], bool] = _always_in_chat_workflow


def needs_approval(deps: object, grant_keys: Sequence[str]) -> bool:
    """Whether a call with these grant keys must wait for the user.

    ``deps`` is the run's ``ctx.deps``. Anything other than a
    :class:`ToolApprovalDeps` raises rather than letting a gated call run
    unasked. An empty ``grant_keys`` means the call has nothing that needs
    approving.

    Raises:
        TypeError: ``deps`` is not a :class:`ToolApprovalDeps`.
    """
    approval = _approval_deps(deps)
    if not grant_keys:
        return False
    return not approval.granted.issuperset(grant_keys)


def needs_workflow_approval(deps: object, grant_keys: Sequence[str], *, switches_workflow: bool = False) -> bool:
    """Whether a call to a tool that acts on a workflow must wait for the user.

    Like :func:`needs_approval`, except the conversation's grants apply only while the run acts on
    the chat's own workflow, so a grant the user gave there never runs work in another workflow
    without asking. ``switches_workflow`` marks a call that can move to another workflow before it
    runs the work, such as a batch holding ``OpenWorkflowRequest``. It asks too, since this check
    happens before the call runs.

    Raises:
        TypeError: ``deps`` is not a :class:`ToolApprovalDeps`.
    """
    approval = _approval_deps(deps)
    if not grant_keys:
        return False
    if switches_workflow or not approval.in_chat_workflow():
        return True
    return not approval.granted.issuperset(grant_keys)


def _approval_deps(deps: object) -> ToolApprovalDeps:
    """``deps`` as the run's approval state; raises rather than letting a gated call run unasked."""
    if not isinstance(deps, ToolApprovalDeps):
        msg = (
            "Attempted to check whether a chat agent tool call needs the user's approval. Failed because the "
            f"run carried no approval state (got {type(deps).__name__})."
        )
        raise TypeError(msg)
    return deps


def pending_tool_calls(history: Sequence[ModelMessage]) -> list[ToolCallPart]:
    """Return the tool calls a paused turn is still waiting on, in call order.

    A turn that paused for approval ends in the ``ModelResponse`` carrying the
    calls, optionally followed by a ``ModelRequest`` holding only tool results:
    those of the calls that ran without asking, and any a cancelled resume
    saved. The pending calls are the ones with no result. Any other shape,
    including a trailing request with a user prompt in it, has nothing pending.
    """
    tail = _tool_call_tail(history)
    if tail is None:
        return []
    answered = _answered_ids(tail.results)
    return [call for call in tail.response.tool_calls if call.tool_call_id not in answered]


def results_for_new_message(waiting: Sequence[ToolCallPart]) -> DeferredToolResults:
    """Answer every call a paused turn is waiting on, for a user who sent a message.

    The message answers a waiting question, and the calls made beside the question are held back
    for the agent to reconsider. With no question waiting, it declines the calls.
    """
    questions = [call for call in waiting if is_question(call)]
    not_run_message = TOOL_HELD_FOR_QUESTION_MESSAGE if questions else TOOL_DENIED_BY_NEW_MESSAGE
    return DeferredToolResults(
        calls={call.tool_call_id: QUESTION_ANSWERED_BY_NEW_MESSAGE for call in questions},
        approvals={call.tool_call_id: ToolDenied(not_run_message) for call in waiting if not is_question(call)},
    )


def ends_in_tool_results(history: Sequence[ModelMessage]) -> bool:
    """Whether history ends in a response's tool calls followed by a request of only their results."""
    tail = _tool_call_tail(history)
    if tail is None:
        return False
    return tail.results is not None


@dataclass(frozen=True)
class SettledResume:
    """History after saving what a cancelled resume did, and the results it added.

    Attributes:
        messages: The full history to save.
        added_parts: The results this added for calls the run had not reported a
            result for, so the caller can tell the editor those calls are over.
    """

    messages: list[ModelMessage]
    added_parts: list[ToolReturnPart]


def pending_response_index(history: Sequence[ModelMessage]) -> int | None:
    """The index in ``history`` of the response holding the calls a paused turn waits on, or None.

    The response is the last message, or the one before the request holding the results of calls
    that already ran, whether the paused run or a cancelled resume answered them.
    """
    tail = _tool_call_tail(history)
    if tail is None:
        return None
    if tail.results is None:
        return len(history) - 1
    return len(history) - 2


def settle_cancelled_resume(
    history: Sequence[ModelMessage],
    deferred_tool_results: DeferredToolResults,
    *,
    started_tool_call_ids: AbstractSet[str],
    tool_results: Mapping[str, ToolReturnPart | RetryPromptPart],
) -> SettledResume | None:
    """Give each paused call a result for what a cancelled resume did to it.

    A call that finished keeps its result. One that started but did not report a
    result gets :data:`TOOL_STOPPED_WHILE_RUNNING_MESSAGE`, since it may still be
    running. A denied one gets its denial. An approved one that never started
    gets nothing, so it stays pending and the user can answer it again. A question
    gets nothing either: its answer is the cancelled message, which is not saved.
    Returns ``None`` when there is nothing to add.

    Started means the run reached the call, which pydantic-ai reports for every
    call in a step before any of them executes, so a call that only got as far
    as validation is also treated as started. That errs toward telling the user
    to check rather than offering to run it twice.
    """
    tail = _tool_call_tail(history)
    if tail is None:
        return None
    answered = _answered_ids(tail.results)
    decisions = deferred_tool_results.to_tool_call_results()

    added: list[ToolReturnPart | RetryPromptPart] = []
    synthesized: list[ToolReturnPart] = []
    for call in tail.response.tool_calls:
        if call.tool_call_id in answered or is_question(call):
            continue
        finished = tool_results.get(call.tool_call_id)
        if finished is not None:
            added.append(finished)
            continue
        decision = decisions.get(call.tool_call_id)
        if isinstance(decision, ToolDenied):
            part = ToolReturnPart(
                tool_name=call.tool_name, content=decision.message, tool_call_id=call.tool_call_id, outcome="denied"
            )
        elif call.tool_call_id in started_tool_call_ids:
            part = ToolReturnPart(
                tool_name=call.tool_name,
                content=TOOL_STOPPED_WHILE_RUNNING_MESSAGE,
                tool_call_id=call.tool_call_id,
                outcome="interrupted",
            )
        else:
            continue
        added.append(part)
        synthesized.append(part)

    if not added:
        return None

    kept = list(history)
    existing_parts: list[ModelRequestPart] = []
    if tail.results is not None:
        kept = kept[:-1]
        existing_parts = list(tail.results.parts)
    return SettledResume(messages=[*kept, ModelRequest(parts=[*existing_parts, *added])], added_parts=synthesized)


@dataclass(frozen=True)
class _ToolCallTail:
    """The response a turn ended on, and the request of results after it, if any."""

    response: ModelResponse
    results: ModelRequest | None


def _tool_call_tail(history: Sequence[ModelMessage]) -> _ToolCallTail | None:
    if not history:
        return None
    last = history[-1]
    if isinstance(last, ModelResponse):
        return _ToolCallTail(response=last, results=None)
    if not isinstance(last, ModelRequest) or len(history) < 2:  # noqa: PLR2004
        return None
    previous = history[-2]
    only_results = all(isinstance(part, (ToolReturnPart, RetryPromptPart)) for part in last.parts)
    if not isinstance(previous, ModelResponse) or not only_results:
        return None
    return _ToolCallTail(response=previous, results=last)


def _answered_ids(results: ModelRequest | None) -> set[str]:
    if results is None:
        return set()
    return {part.tool_call_id for part in results.parts if isinstance(part, (ToolReturnPart, RetryPromptPart))}
