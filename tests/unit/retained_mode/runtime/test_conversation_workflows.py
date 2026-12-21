"""Tests for the engine's record of the workflow each conversation acts on."""

from __future__ import annotations

from typing import TYPE_CHECKING

from griptape_nodes.retained_mode.runtime.conversation_workflows import (
    ConversationWorkflows,
    conversation_key,
    session_key,
)

if TYPE_CHECKING:
    from griptape_nodes.retained_mode.engine import Engine


class TestConversationWorkflows:
    def test_a_conversation_has_no_workflow_until_it_moves_to_one(self) -> None:
        store = ConversationWorkflows()

        assert store.get(conversation_key("chat-1")) is None
        store.remember(conversation_key("chat-1"), "workflow-a")

        assert store.get(conversation_key("chat-1")) == "workflow-a"
        assert store.get(conversation_key("chat-2")) is None

    def test_a_chat_and_a_session_with_the_same_id_are_kept_apart(self) -> None:
        store = ConversationWorkflows()
        store.remember(conversation_key("same"), "workflow-a")

        assert store.get(session_key("same")) is None

    def test_forgetting_sends_the_conversation_back_to_its_header(self) -> None:
        store = ConversationWorkflows()
        store.remember(conversation_key("chat-1"), "workflow-a")

        store.forget(conversation_key("chat-1"))
        store.forget(conversation_key("never-seen"))

        assert store.get(conversation_key("chat-1")) is None

    def test_the_least_recently_used_conversations_go_first_past_the_limit(self) -> None:
        store = ConversationWorkflows(limit=2)
        store.remember("oldest", "a")
        store.remember("used", "b")
        store.use("oldest")
        store.remember("newest", "c")

        assert store.keys() == ["oldest", "newest"]

    def test_reading_without_using_does_not_refresh_a_conversation(self) -> None:
        store = ConversationWorkflows(limit=2)
        store.remember("oldest", "a")
        store.remember("newer", "b")
        store.get("oldest")
        store.remember("newest", "c")

        assert store.keys() == ["newer", "newest"]


def test_each_engine_keeps_its_own_conversations(engine: Engine) -> None:
    """The store is the engine's, so another one, such as another engine's, starts empty."""
    other = ConversationWorkflows()
    engine.conversation_workflows.remember(conversation_key("chat-1"), "workflow-a")

    assert other.get(conversation_key("chat-1")) is None
    assert engine.conversation_workflows.get(conversation_key("chat-1")) == "workflow-a"
