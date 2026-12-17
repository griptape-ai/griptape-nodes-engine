"""Identity of a running node in the orchestrator's workflow graph."""

from __future__ import annotations

from contextvars import ContextVar
from dataclasses import dataclass, field
from threading import Event


@dataclass(frozen=True)
class NodeExecutionOrigin:
    workflow_id: str
    flow_name: str | None
    _finished: Event = field(default_factory=Event, init=False, repr=False, compare=False)

    @property
    def active(self) -> bool:
        return not self._finished.is_set()

    def finish(self) -> None:
        self._finished.set()


current_node_execution_origin: ContextVar[NodeExecutionOrigin | None] = ContextVar(
    "current_node_execution_origin", default=None
)
