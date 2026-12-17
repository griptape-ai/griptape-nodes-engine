"""`OperationDepthManager.events_to_echo` reads config at use time, not just at construction."""

from unittest.mock import Mock

from griptape_nodes.retained_mode.managers.operation_manager import OperationDepthManager
from griptape_nodes.retained_mode.managers.settings import EVENTS_TO_ECHO_KEY


def test_events_to_echo_reflects_a_config_change_after_construction() -> None:
    """A project-layer change to `app_events.events_to_echo_as_retained_mode` takes effect live.

    Before this, the set was read once at construction and cached, so a project switch that
    changed the setting left the OLD project's echoed events in effect.
    """
    config_manager = Mock()
    config_manager.get_config_value.return_value = ["EventA"]
    manager = OperationDepthManager(config_manager)

    assert manager.events_to_echo == {"EventA"}

    config_manager.get_config_value.return_value = ["EventB", "EventC"]

    assert manager.events_to_echo == {"EventB", "EventC"}
    config_manager.get_config_value.assert_called_with(EVENTS_TO_ECHO_KEY)
