"""Which publish target the current work packages a bundle for.

`WorkflowPublishing.on_publish_workflow_request` sets this around the publisher's call, and
`asyncio.to_thread` carries it into the publisher's thread the same way it carries the bound
workflow (see `binding.py`). `WorkflowPackager` reads it to tell the target's own Configuration
node from every other target's. Kept apart from the packager so engine code can set it without
importing what the packager imports.
"""

from __future__ import annotations

from contextvars import ContextVar
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from griptape_nodes.retained_mode.events.workflow_events import PublishWorkflowRegisteredEventData

# None outside a publish, such as a publisher packaging on its own.
publishing_target: ContextVar[PublishWorkflowRegisteredEventData | None] = ContextVar(
    "griptape_nodes_publishing_target", default=None
)
