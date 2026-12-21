"""The workflow each conversation's tool calls act on."""

from __future__ import annotations

from collections import OrderedDict

# Conversations end without telling the engine, so only this many of the most recently used are kept.
MAX_CONVERSATIONS = 1000


def conversation_key(conversation_id: str) -> str:
    """The key of a chat conversation, which the MCP server reads from `X-Griptape-Conversation-Id`."""
    return f"conversation:{conversation_id}"


def session_key(session_id: str) -> str:
    """The key of an MCP session that sends no conversation id."""
    return f"session:{session_id}"


class ConversationWorkflows:
    """The workflow each conversation's calls act on after it moved to one, by conversation key.

    A conversation is a chat (`conversation_key`), or else the MCP session of a call that names no workflow
    (`session_key`). A call that names only a workflow always acts on that one. A conversation keeps its
    workflow after it closes, so each call fails saying so until it opens another, unless it closed the
    workflow itself. Read and written only on the engine loop.
    """

    def __init__(self, *, limit: int = MAX_CONVERSATIONS) -> None:
        """Make an empty store.

        Args:
            limit: How many conversations to keep. The least recently used go first.
        """
        self._limit = limit
        self._workflow_ids: OrderedDict[str, str] = OrderedDict()

    def get(self, key: str) -> str | None:
        """The workflow `key` moved to, or None. Does not count as use."""
        return self._workflow_ids.get(key)

    def use(self, key: str) -> str | None:
        """The workflow `key` moved to, or None, counting a hit as the most recent use."""
        workflow_id = self._workflow_ids.get(key)
        if workflow_id is not None:
            self._workflow_ids.move_to_end(key)
        return workflow_id

    def remember(self, key: str, workflow_id: str) -> None:
        """Make `workflow_id` the workflow `key` acts on, and drop the least recently used past the limit."""
        self._workflow_ids[key] = workflow_id
        self._workflow_ids.move_to_end(key)
        while len(self._workflow_ids) > self._limit:
            self._workflow_ids.popitem(last=False)

    def forget(self, key: str) -> None:
        """Send `key`'s later calls back to the workflow their header names."""
        self._workflow_ids.pop(key, None)

    def keys(self) -> list[str]:
        """The conversations kept, least recently used first."""
        return list(self._workflow_ids)
