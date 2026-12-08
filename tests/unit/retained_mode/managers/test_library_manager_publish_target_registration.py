"""on_register_event_handler() rejects a publish target registration that could never work as written."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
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
    *,
    configuration_node_type: str | None,
    configuration_node_library_name: str | None,
    library_pre_run_hook: Any = None,
    library_post_run_hook: Any = None,
) -> PublishWorkflowRegisteredEventData:
    return PublishWorkflowRegisteredEventData(
        start_flow_node_type="StartFlow",
        start_flow_node_library_name="Griptape Nodes Library",
        end_flow_node_type="EndFlow",
        end_flow_node_library_name="Griptape Nodes Library",
        configuration_node_type=configuration_node_type,
        configuration_node_library_name=configuration_node_library_name,
        library_pre_run_hook=library_pre_run_hook,
        library_post_run_hook=library_post_run_hook,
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


class TestOnRegisterEventHandlerRequiresAConfigurationNodeForHooks:
    """A hook only runs when the bundle includes its library, which the Configuration node guarantees."""

    @pytest.mark.parametrize("hook", ["library_pre_run_hook", "library_post_run_hook"])
    def test_a_hook_with_no_configuration_node_type_raises(self, engine: Engine, hook: str) -> None:
        event_data = _event_data(
            configuration_node_type=None, configuration_node_library_name=None, **{hook: MagicMock()}
        )

        with pytest.raises(ValueError, match="configuration_node_type"):
            engine.library_manager.on_register_event_handler(
                PublishWorkflowRequest,
                MagicMock(),
                _library_data("Hooks"),
                event_data=event_data,
            )

        assert "Hooks" not in engine.library_manager.get_registered_event_handlers(PublishWorkflowRequest)

    def test_hooks_with_a_configuration_node_type_register(self, engine: Engine) -> None:
        event_data = _event_data(
            configuration_node_type="HooksConfiguration",
            configuration_node_library_name="Hooks",
            library_pre_run_hook=MagicMock(),
            library_post_run_hook=MagicMock(),
        )

        engine.library_manager.on_register_event_handler(
            PublishWorkflowRequest,
            MagicMock(),
            _library_data("Hooks"),
            event_data=event_data,
        )

        assert "Hooks" in engine.library_manager.get_registered_event_handlers(PublishWorkflowRequest)
