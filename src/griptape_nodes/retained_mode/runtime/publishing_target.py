"""Which publish target the current work packages a bundle for.

`WorkflowPublishing.on_publish_workflow_request` sets this around the publisher's call, and
`asyncio.to_thread` carries it into the publisher's thread the same way it carries the bound
workflow (see `binding.py`). `WorkflowPackager` reads it to tell the target's own Configuration
node from every other target's, and to write the target's name into the bundle's config so a run
of the bundle can find the target's hooks. Kept apart from the packager so engine code can set it
without importing what the packager imports.
"""

from __future__ import annotations

from contextvars import ContextVar
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from griptape_nodes.retained_mode.events.workflow_events import PublishWorkflowRegisteredEventData


@dataclass(frozen=True)
class PublishingTarget:
    """The publish target a bundle is being packaged for.

    Args:
        library_name: The library whose publisher is running, the name its handler is registered
            under and the name a run of the bundle looks its hooks up by.
        event_data: What that library registered for its publisher, or None if it registered
            something else.
    """

    library_name: str
    event_data: PublishWorkflowRegisteredEventData | None


# None outside a publish, such as a publisher packaging on its own.
publishing_target: ContextVar[PublishingTarget | None] = ContextVar("griptape_nodes_publishing_target", default=None)
