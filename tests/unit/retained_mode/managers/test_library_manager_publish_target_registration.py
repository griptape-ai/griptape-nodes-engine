"""on_register_event_handler() rejects a Configuration node type with no library for it."""

from __future__ import annotations

from typing import TYPE_CHECKING
from unittest.mock import MagicMock

import pytest

from griptape_nodes.node_library.library_registry import LibrarySchema
from griptape_nodes.retained_mode.events.workflow_events import (
    PublishWorkflowRegisteredEventData,
    PublishWorkflowRequest,
)

if TYPE_CHECKING:
    from griptape_nodes.retained_mode.engine import Engine


def _library_data(name: str) -> LibrarySchema:
    schema = MagicMock(spec=LibrarySchema)
    schema.name = name
    return schema


def _event_data(
    *, configuration_node_type: str | None, configuration_node_library_name: str | None
) -> PublishWorkflowRegisteredEventData:
    return PublishWorkflowRegisteredEventData(
        start_flow_node_type="StartFlow",
        start_flow_node_library_name="Griptape Nodes Library",
        end_flow_node_type="EndFlow",
        end_flow_node_library_name="Griptape Nodes Library",
        configuration_node_type=configuration_node_type,
        configuration_node_library_name=configuration_node_library_name,
    )


class TestOnRegisterEventHandlerValidatesConfigurationNodeLibraryName:
    def test_a_configuration_node_type_with_no_library_name_raises(self, engine: Engine) -> None:
        event_data = _event_data(configuration_node_type="NukeConfiguration", configuration_node_library_name=None)

        with pytest.raises(ValueError, match="NukeConfiguration"):
            engine.library_manager.on_register_event_handler(
                PublishWorkflowRequest,
                MagicMock(),
                _library_data("Nuke"),
                event_data=event_data,
            )

    def test_a_configuration_node_type_with_a_library_name_registers(self, engine: Engine) -> None:
        event_data = _event_data(configuration_node_type="NukeConfiguration", configuration_node_library_name="Nuke")

        engine.library_manager.on_register_event_handler(
            PublishWorkflowRequest,
            MagicMock(),
            _library_data("Nuke"),
            event_data=event_data,
        )

        handlers = engine.library_manager.get_registered_event_handlers(PublishWorkflowRequest)
        assert "Nuke" in handlers

    def test_no_configuration_node_type_registers_without_a_library_name(self, engine: Engine) -> None:
        event_data = _event_data(configuration_node_type=None, configuration_node_library_name=None)

        engine.library_manager.on_register_event_handler(
            PublishWorkflowRequest,
            MagicMock(),
            _library_data("Folder"),
            event_data=event_data,
        )

        handlers = engine.library_manager.get_registered_event_handlers(PublishWorkflowRequest)
        assert "Folder" in handlers
