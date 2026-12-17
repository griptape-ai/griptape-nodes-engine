"""A publish target's Configuration node: the engine creates and reuses it, and a run never executes it.

A library ships one ``ConfigurationNode`` subclass per publish target and names it when it registers
its publisher. The engine finds that node in the workflow, hands its values to the publisher, writes
back what the publisher returns, and creates the node on the first publish.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any, ClassVar
from unittest.mock import MagicMock, patch

import pytest

from griptape_nodes.exe_types.core_types import Parameter, ParameterMode
from griptape_nodes.exe_types.node_types import ConfigurationNode, ControlNode, EndNode, StartNode
from griptape_nodes.node_library.library_registry import (
    LibraryMetadata,
    LibraryRegistry,
    LibrarySchema,
    NodeMetadata,
)
from griptape_nodes.node_library.workflow_registry import WorkflowMetadata
from griptape_nodes.retained_mode.events.connection_events import CreateConnectionRequest, CreateConnectionResultSuccess
from griptape_nodes.retained_mode.events.execution_events import StartFlowRequest, StartFlowResultSuccess
from griptape_nodes.retained_mode.events.flow_events import CreateFlowRequest, CreateFlowResultSuccess
from griptape_nodes.retained_mode.events.node_events import (
    CreateNodeRequest,
    CreateNodeResultSuccess,
    DuplicateSelectedNodesRequest,
    DuplicateSelectedNodesResultSuccess,
    SerializeSelectedNodesToCommandsRequest,
    SerializeSelectedNodesToCommandsResultSuccess,
)
from griptape_nodes.retained_mode.events.object_events import ClearAllObjectStateRequest
from griptape_nodes.retained_mode.events.parameter_events import (
    SetParameterValueRequest,
    SetParameterValueResultSuccess,
)
from griptape_nodes.retained_mode.events.workflow_events import (
    GetPublishOptionsRequest,
    GetPublishOptionsResultSuccess,
    PublishWorkflowRegisteredEventData,
    PublishWorkflowRequest,
    PublishWorkflowResultSuccess,
    SaveWorkflowRequest,
    SaveWorkflowResultSuccess,
)
from griptape_nodes.retained_mode.managers.event_manager import ResultContext
from griptape_nodes.retained_mode.managers.library_manager import RegisteredEventHandler
from griptape_nodes.retained_mode.managers.workflow.shape import extract_workflow_shape
from griptape_nodes.retained_mode.publishing.workflow_packager import WorkflowPackager
from griptape_nodes.retained_mode.runtime.publishing_target import PublishingTarget, publishing_target

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from griptape_nodes.retained_mode.engine import Engine
    from griptape_nodes.retained_mode.events.base_events import RequestPayload, ResultPayload
    from griptape_nodes.retained_mode.runtime.workflow_runtime import WorkflowRuntime

_LIBRARY_NAME = "publish-configuration-node-test-library"
_FLOW = "canvas"


class _Start(StartNode):
    def process(self) -> None:
        pass


class _End(EndNode):
    pass


class _TargetConfiguration(ConfigurationNode):
    """A target with one remembered setting and one value its runtime supplies."""

    process_calls: ClassVar[int] = 0

    def __init__(self, name: str, metadata: dict | None = None) -> None:
        super().__init__(name, metadata)
        self.add_parameter(
            Parameter(
                name="setting",
                tooltip="A remembered publish setting",
                type="str",
                default_value="",
                allowed_modes={ParameterMode.PROPERTY},
            )
        )
        self.add_parameter(
            Parameter(
                name="runtime_value",
                tooltip="A value the target supplies when the published workflow runs",
                type="str",
                default_value="",
                allowed_modes={ParameterMode.OUTPUT},
            )
        )

    def process(self) -> None:
        type(self).process_calls += 1


class _OtherTargetConfiguration(ConfigurationNode):
    """A different target's Configuration node, with its own remembered (possibly sensitive) setting."""

    def __init__(self, name: str, metadata: dict | None = None) -> None:
        super().__init__(name, metadata)
        self.add_parameter(
            Parameter(
                name="secret",
                tooltip="A remembered publish setting for a different target",
                type="str",
                default_value="",
                allowed_modes={ParameterMode.PROPERTY},
            )
        )


class _Consumer(ControlNode):
    """Records the value it was handed each time it runs."""

    seen: ClassVar[list[Any]] = []

    def __init__(self, name: str, metadata: dict | None = None) -> None:
        super().__init__(name, metadata)
        self.add_parameter(
            Parameter(
                name="value",
                tooltip="Value to record",
                type="str",
                default_value="",
                allowed_modes={ParameterMode.INPUT},
            )
        )

    def process(self) -> None:
        type(self).seen.append(self.get_parameter_value("value"))


@pytest.fixture
def workflow(engine: Engine, tmp_path: Path) -> Iterator[WorkflowRuntime]:
    """An open, saved workflow with Start -> Consumer -> End in its top-level flow."""
    engine.handle_request(ClearAllObjectStateRequest(i_know_what_im_doing=True))
    LibraryRegistry._clear()
    _TargetConfiguration.process_calls = 0
    _Consumer.seen = []
    library = LibraryRegistry.generate_new_library(
        LibrarySchema(
            name=_LIBRARY_NAME,
            library_schema_version=LibrarySchema.LATEST_SCHEMA_VERSION,
            metadata=LibraryMetadata(
                author="test", description="test", library_version="0.1.0", engine_version="0.0.0", tags=[]
            ),
            categories=[],
            nodes=[],
        )
    )
    for node_class, display_name in (
        (_Start, "Start"),
        (_End, "End"),
        (_Consumer, "Consumer"),
        (_TargetConfiguration, "Target Configuration"),
        (_OtherTargetConfiguration, "Other Target Configuration"),
    ):
        library.register_new_node_type(
            node_class, NodeMetadata(category="test", description="d", display_name=display_name)
        )

    path = tmp_path.resolve() / "published.py"
    path.write_text("# a saved workflow\n", encoding="utf-8")
    saved = engine.workflow_registry.register_file(
        path,
        WorkflowMetadata(
            name=path.stem,
            schema_version=WorkflowMetadata.LATEST_SCHEMA_VERSION,
            engine_version_created_with="0.0.0",
            node_libraries_referenced=[],
        ),
    )
    opened = engine.open_workflow(saved.workflow_id)
    flow = _send(engine, CreateFlowRequest(parent_flow_name=None, flow_name=_FLOW), opened)
    assert isinstance(flow, CreateFlowResultSuccess), flow.result_details
    for node_type, node_name in (("_Start", "Start"), ("_Consumer", "Consumer"), ("_End", "End")):
        _create(engine, opened, node_type, node_name)
    _connect(engine, opened, ("Start", "exec_out"), ("Consumer", "exec_in"))
    _connect(engine, opened, ("Consumer", "exec_out"), ("End", "exec_in"))
    try:
        yield opened
    finally:
        engine.handle_request(ClearAllObjectStateRequest(i_know_what_im_doing=True))
        LibraryRegistry._clear()


def _send(engine: Engine, request: RequestPayload, workflow: WorkflowRuntime) -> ResultPayload:
    return asyncio.run(
        engine.event_manager.ahandle_request(
            request, result_context=ResultContext(open_workflow_id=workflow.workflow_id)
        )
    ).result


def _create(engine: Engine, workflow: WorkflowRuntime, node_type: str, node_name: str) -> None:
    created = _send(
        engine,
        CreateNodeRequest(
            node_type=node_type,
            specific_library_name=_LIBRARY_NAME,
            node_name=node_name,
            override_parent_flow_name=_FLOW,
        ),
        workflow,
    )
    assert isinstance(created, CreateNodeResultSuccess), created.result_details


def _connect(engine: Engine, workflow: WorkflowRuntime, source: tuple[str, str], target: tuple[str, str]) -> None:
    connected = _send(
        engine,
        CreateConnectionRequest(
            source_node_name=source[0],
            source_parameter_name=source[1],
            target_node_name=target[0],
            target_parameter_name=target[1],
        ),
        workflow,
    )
    assert isinstance(connected, CreateConnectionResultSuccess), connected.result_details


def _set(engine: Engine, workflow: WorkflowRuntime, node: str, parameter: str, value: Any) -> None:
    result = _send(engine, SetParameterValueRequest(node_name=node, parameter_name=parameter, value=value), workflow)
    assert isinstance(result, SetParameterValueResultSuccess), result.result_details


def _run(engine: Engine, workflow: WorkflowRuntime) -> None:
    result = _send(engine, StartFlowRequest(flow_name=_FLOW, flow_node_name=None), workflow)
    assert isinstance(result, StartFlowResultSuccess), result.result_details


def _configuration_nodes(engine: Engine, workflow: WorkflowRuntime) -> list[ConfigurationNode]:
    nodes = engine.flow_manager.get_flow_by_name_in(workflow, _FLOW).nodes
    return [node for node in nodes.values() if isinstance(node, ConfigurationNode)]


def _publisher(
    handler: Any,
    get_publish_options: Any = None,
    *,
    configuration_node_type: str | None = "_TargetConfiguration",
    configuration_node_library_name: str | None = _LIBRARY_NAME,
) -> RegisteredEventHandler:
    return RegisteredEventHandler(
        handler=handler,
        library_data=MagicMock(),
        event_data=PublishWorkflowRegisteredEventData(
            start_flow_node_type="_Start",
            start_flow_node_library_name=_LIBRARY_NAME,
            end_flow_node_type="_End",
            end_flow_node_library_name=_LIBRARY_NAME,
            get_publish_options=get_publish_options,
            configuration_node_type=configuration_node_type,
            configuration_node_library_name=configuration_node_library_name,
        ),
    )


def _target() -> PublishingTarget:
    """The binding a publish to `_publisher`'s target sets while its publisher runs."""
    return PublishingTarget(library_name="lib", event_data=_publisher(MagicMock()).event_data)


class _Publisher:
    """Records the configuration each publish is handed and returns the next one to remember."""

    def __init__(self, *returned: dict[str, Any] | None) -> None:
        self.returned = list(returned)
        self.received: list[dict[str, Any] | None] = []

    def __call__(self, request: PublishWorkflowRequest) -> PublishWorkflowResultSuccess:
        self.received.append(request.configuration)
        return PublishWorkflowResultSuccess(
            published_workflow_file_path="",
            skip_published_workflow_registration=True,
            configuration=self.returned.pop(0),
            result_details="published",
        )


class _Saves:
    """Stands in for saving the open workflow, recording which nodes each save would have written."""

    def __init__(self, engine: Engine) -> None:
        self.engine = engine
        self.configuration_nodes_at_save: list[list[str]] = []

    async def save(self, workflow: WorkflowRuntime, _request: SaveWorkflowRequest, **_: Any) -> Any:
        self.configuration_nodes_at_save.append([node.name for node in _configuration_nodes(self.engine, workflow)])
        return SaveWorkflowResultSuccess(file_path="", workflow_name="", result_details="saved")


def _publish(
    engine: Engine,
    workflow: WorkflowRuntime,
    handler: RegisteredEventHandler,
    saves: _Saves,
    *,
    configuration: dict[str, Any] | None = None,
) -> ResultPayload:
    name = engine.workflow_registry.get(workflow.workflow_id).name
    request = PublishWorkflowRequest(workflow_name=name, publisher_name="lib", configuration=configuration)
    with (
        patch.object(engine.library_manager, "get_registered_event_handlers", return_value={"lib": handler}),
        patch.object(engine.workflow_manager.saver, "save_open_workflow", side_effect=saves.save),
    ):
        return _send(engine, request, workflow)


class TestARunNeverExecutesAConfigurationNode:
    def test_an_unconnected_configuration_node_keeps_its_values_and_never_runs(
        self, engine: Engine, workflow: WorkflowRuntime
    ) -> None:
        _create(engine, workflow, "_TargetConfiguration", "Target Configuration")
        _set(engine, workflow, "Target Configuration", "setting", "remembered")

        _run(engine, workflow)
        _run(engine, workflow)

        configuration = engine.node_manager.get_node_by_name_in(workflow, "Target Configuration")
        assert _TargetConfiguration.process_calls == 0
        assert configuration.get_parameter_value("setting") == "remembered"
        assert _Consumer.seen == ["", ""]

    def test_a_runtime_value_wired_into_the_flow_reaches_the_node_it_feeds(
        self, engine: Engine, workflow: WorkflowRuntime
    ) -> None:
        _create(engine, workflow, "_TargetConfiguration", "Target Configuration")
        _connect(engine, workflow, ("Target Configuration", "runtime_value"), ("Consumer", "value"))
        # What a target's entry point does before the published workflow starts.
        configuration = engine.node_manager.get_node_by_name_in(workflow, "Target Configuration")
        configuration.parameter_output_values["runtime_value"] = "from the target"

        _run(engine, workflow)
        _run(engine, workflow)

        assert _TargetConfiguration.process_calls == 0
        assert _Consumer.seen == ["from the target", "from the target"]
        assert configuration.parameter_output_values["runtime_value"] == "from the target"

    def test_a_configuration_node_is_not_part_of_the_published_inputs_or_outputs(
        self, engine: Engine, workflow: WorkflowRuntime
    ) -> None:
        _create(engine, workflow, "_TargetConfiguration", "Target Configuration")

        shape = extract_workflow_shape(engine.flow_manager, workflow, "published")

        assert set(shape["input"]) == {"Start"}
        assert set(shape["output"]) == {"End"}


class TestPublishingRemembersTheTargetsSettings:
    def test_the_first_publish_adds_the_configuration_node_with_the_returned_values_and_saves_it(
        self, engine: Engine, workflow: WorkflowRuntime
    ) -> None:
        publisher = _Publisher({"setting": "first"})
        saves = _Saves(engine)

        result = _publish(engine, workflow, _publisher(publisher), saves)

        assert isinstance(result, PublishWorkflowResultSuccess), result.result_details
        assert publisher.received == [None]
        nodes = _configuration_nodes(engine, workflow)
        assert [node.name for node in nodes] == ["Target Configuration"]
        assert nodes[0].get_parameter_value("setting") == "first"
        # Created and saved before publishing, so the publisher's own bundle already has it; saved
        # again once it holds what the publisher returned.
        assert saves.configuration_nodes_at_save == [["Target Configuration"], ["Target Configuration"]]

    def test_the_node_exists_before_the_publisher_runs_even_on_the_first_publish(
        self, engine: Engine, workflow: WorkflowRuntime
    ) -> None:
        """The publisher packages what's on disk when it runs, so the node must already be in the graph by then.

        Created only afterward, a target's first bundle would carry neither the node nor its library.
        """
        seen_before_publish: list[list[str]] = []

        def handler(_request: PublishWorkflowRequest) -> PublishWorkflowResultSuccess:
            seen_before_publish.append([node.name for node in _configuration_nodes(engine, workflow)])
            return PublishWorkflowResultSuccess(
                published_workflow_file_path="",
                skip_published_workflow_registration=True,
                configuration={"setting": "first"},
                result_details="published",
            )

        result = _publish(engine, workflow, _publisher(handler), _Saves(engine))

        assert isinstance(result, PublishWorkflowResultSuccess), result.result_details
        assert seen_before_publish == [["Target Configuration"]]

    def test_the_next_publish_is_handed_the_remembered_values_and_reuses_the_node(
        self, engine: Engine, workflow: WorkflowRuntime
    ) -> None:
        publisher = _Publisher({"setting": "first"}, {"setting": "second"})
        saves = _Saves(engine)

        _publish(engine, workflow, _publisher(publisher), saves)
        result = _publish(engine, workflow, _publisher(publisher), saves)

        assert isinstance(result, PublishWorkflowResultSuccess), result.result_details
        assert publisher.received == [None, {"setting": "first"}]
        nodes = _configuration_nodes(engine, workflow)
        assert [node.name for node in nodes] == ["Target Configuration"]
        assert nodes[0].get_parameter_value("setting") == "second"

    def test_returning_no_configuration_leaves_the_remembered_values_alone(
        self, engine: Engine, workflow: WorkflowRuntime
    ) -> None:
        publisher = _Publisher({"setting": "first"}, None)
        saves = _Saves(engine)

        _publish(engine, workflow, _publisher(publisher), saves)
        _publish(engine, workflow, _publisher(publisher), saves)

        assert _configuration_nodes(engine, workflow)[0].get_parameter_value("setting") == "first"

    def test_a_target_without_a_configuration_node_type_gets_none(
        self, engine: Engine, workflow: WorkflowRuntime
    ) -> None:
        publisher = _Publisher({"setting": "ignored"})
        saves = _Saves(engine)

        result = _publish(engine, workflow, _publisher(publisher, configuration_node_type=None), saves)

        assert isinstance(result, PublishWorkflowResultSuccess), result.result_details
        assert _configuration_nodes(engine, workflow) == []
        assert len(saves.configuration_nodes_at_save) == 1

    def test_a_value_the_node_does_not_have_is_reported_without_failing_the_publish(
        self, engine: Engine, workflow: WorkflowRuntime
    ) -> None:
        publisher = _Publisher({"setting": "first", "no_such_parameter": "x"})

        result = _publish(engine, workflow, _publisher(publisher), _Saves(engine))

        assert isinstance(result, PublishWorkflowResultSuccess), result.result_details
        assert "no_such_parameter" in str(result.result_details)
        assert _configuration_nodes(engine, workflow)[0].get_parameter_value("setting") == "first"

    def test_the_publish_dialog_is_handed_the_remembered_values(
        self, engine: Engine, workflow: WorkflowRuntime
    ) -> None:
        _publish(engine, workflow, _publisher(_Publisher({"setting": "first"})), _Saves(engine))
        seen: list[dict[str, Any] | None] = []

        def get_publish_options(request: GetPublishOptionsRequest) -> GetPublishOptionsResultSuccess:
            seen.append(request.configuration)
            return GetPublishOptionsResultSuccess(fields=[], result_details="options")

        name = engine.workflow_registry.get(workflow.workflow_id).name
        with patch.object(
            engine.library_manager,
            "get_registered_event_handlers",
            return_value={"lib": _publisher(MagicMock(), get_publish_options)},
        ):
            result = _send(engine, GetPublishOptionsRequest(workflow_name=name, publisher_name="lib"), workflow)

        assert isinstance(result, GetPublishOptionsResultSuccess), result.result_details
        assert seen == [{"setting": "first"}]

    def test_a_start_nodes_legacy_publish_config_metadata_is_never_read_by_the_engine(
        self, engine: Engine, workflow: WorkflowRuntime
    ) -> None:
        """`request.configuration` means only the Configuration node's values, nothing else.

        A Start node's legacy ``publish_config`` metadata, from before Configuration nodes existed,
        is each library's own fallback to read -- the engine does not resolve it.
        """
        engine.node_manager.get_node_by_name_in(workflow, "Start").metadata["publish_config"] = {"setting": "legacy"}
        seen: list[dict[str, Any] | None] = []

        def get_publish_options(request: GetPublishOptionsRequest) -> GetPublishOptionsResultSuccess:
            seen.append(request.configuration)
            return GetPublishOptionsResultSuccess(fields=[], result_details="options")

        name = engine.workflow_registry.get(workflow.workflow_id).name
        with patch.object(
            engine.library_manager,
            "get_registered_event_handlers",
            return_value={"lib": _publisher(MagicMock(), get_publish_options)},
        ):
            result = _send(engine, GetPublishOptionsRequest(workflow_name=name, publisher_name="lib"), workflow)

        assert isinstance(result, GetPublishOptionsResultSuccess), result.result_details
        assert seen == [None]

    def test_a_configuration_a_client_sets_never_reaches_the_publisher(
        self, engine: Engine, workflow: WorkflowRuntime
    ) -> None:
        """Clients leave `configuration` unset; on a first publish there's no node, so the publisher gets None."""
        publisher = _Publisher({"setting": "first"})

        result = _publish(engine, workflow, _publisher(publisher), _Saves(engine), configuration={"setting": "spoofed"})

        assert isinstance(result, PublishWorkflowResultSuccess), result.result_details
        assert publisher.received == [None]

    def test_a_configuration_a_client_sets_never_reaches_the_publish_dialog(
        self, engine: Engine, workflow: WorkflowRuntime
    ) -> None:
        seen: list[dict[str, Any] | None] = []

        def get_publish_options(request: GetPublishOptionsRequest) -> GetPublishOptionsResultSuccess:
            seen.append(request.configuration)
            return GetPublishOptionsResultSuccess(fields=[], result_details="options")

        name = engine.workflow_registry.get(workflow.workflow_id).name
        request = GetPublishOptionsRequest(
            workflow_name=name, publisher_name="lib", configuration={"setting": "spoofed"}
        )
        with patch.object(
            engine.library_manager,
            "get_registered_event_handlers",
            return_value={"lib": _publisher(MagicMock(), get_publish_options)},
        ):
            result = _send(engine, request, workflow)

        assert isinstance(result, GetPublishOptionsResultSuccess), result.result_details
        assert seen == [None]


class TestPublishingNeverChangesAnotherTargetsSettings:
    """Another target's settings are left out of a bundle where the bundle is written, not in the workflow.

    So a publish never changes another target's Configuration node in the open workflow or its
    saved file, and a crash, an overlapping publish, or an edit made during a publish can't lose them.
    """

    def test_another_targets_node_keeps_its_values_while_the_publisher_runs(
        self, engine: Engine, workflow: WorkflowRuntime
    ) -> None:
        _create(engine, workflow, "_OtherTargetConfiguration", "Other Configuration")
        _set(engine, workflow, "Other Configuration", "secret", "do-not-ship-me")
        seen_secret_during_publish: list[str] = []

        def handler(_request: PublishWorkflowRequest) -> PublishWorkflowResultSuccess:
            other = engine.node_manager.get_node_by_name_in(workflow, "Other Configuration")
            seen_secret_during_publish.append(other.get_parameter_value("secret"))
            return PublishWorkflowResultSuccess(
                published_workflow_file_path="",
                skip_published_workflow_registration=True,
                configuration={"setting": "first"},
                result_details="published",
            )

        result = _publish(engine, workflow, _publisher(handler), _Saves(engine))

        assert isinstance(result, PublishWorkflowResultSuccess), result.result_details
        assert seen_secret_during_publish == ["do-not-ship-me"]

    def test_the_publisher_runs_with_its_target_bound(self, engine: Engine, workflow: WorkflowRuntime) -> None:
        """`WorkflowPackager` reads the binding to pick the target's own Configuration node and name the target.

        The event data tells the target's own Configuration node from the others; the library name
        is written into the bundle's config, where a run looks the target's hooks up by it.
        """
        bound_during_publish: list[object] = []

        def handler(_request: PublishWorkflowRequest) -> PublishWorkflowResultSuccess:
            bound_during_publish.append(publishing_target.get())
            return PublishWorkflowResultSuccess(
                published_workflow_file_path="",
                skip_published_workflow_registration=True,
                result_details="published",
            )

        registered = _publisher(handler)
        result = _publish(engine, workflow, registered, _Saves(engine))

        assert isinstance(result, PublishWorkflowResultSuccess), result.result_details
        assert bound_during_publish == [PublishingTarget(library_name="lib", event_data=registered.event_data)]
        assert publishing_target.get() is None

    def test_a_publish_saves_only_before_and_after_publishing(self, engine: Engine, workflow: WorkflowRuntime) -> None:
        _create(engine, workflow, "_OtherTargetConfiguration", "Other Configuration")
        saves = _Saves(engine)

        result = _publish(engine, workflow, _publisher(_Publisher({"setting": "first"})), saves)

        assert isinstance(result, PublishWorkflowResultSuccess), result.result_details
        both = ["Other Configuration", "Target Configuration"]
        assert [sorted(names) for names in saves.configuration_nodes_at_save] == [both, both]


class TestABundleCarriesOnlyItsOwnTargetsSettings:
    """The bundle's workflow file is generated from the open graph, with every other target's settings left out."""

    @staticmethod
    def _bundle_file(engine: Engine, workflow: WorkflowRuntime, tmp_path: Path, target: PublishingTarget | None) -> str:
        destination = tmp_path / "bundle" / "published.py"
        destination.parent.mkdir()
        saved = engine.workflow_registry.get(workflow.workflow_id)
        token = publishing_target.set(target)
        try:
            with engine.bind_workflow(workflow):
                WorkflowPackager.write_entrypoint_workflow(saved, destination)
        finally:
            publishing_target.reset(token)
        return destination.read_text(encoding="utf-8")

    @pytest.fixture
    def two_targets(self, engine: Engine, workflow: WorkflowRuntime) -> None:
        _create(engine, workflow, "_TargetConfiguration", "Target Configuration")
        _set(engine, workflow, "Target Configuration", "setting", "this-targets-setting")
        _create(engine, workflow, "_OtherTargetConfiguration", "Other Configuration")
        _set(engine, workflow, "Other Configuration", "secret", "do-not-ship-me")

    @pytest.mark.usefixtures("two_targets")
    def test_the_publishing_targets_own_values_ship_and_the_others_do_not(
        self, engine: Engine, workflow: WorkflowRuntime, tmp_path: Path
    ) -> None:
        bundle = self._bundle_file(engine, workflow, tmp_path, _target())

        assert "this-targets-setting" in bundle
        assert "do-not-ship-me" not in bundle
        # The other target's node still ships, at its defaults, so its library is still bundled.
        assert "node_name='Other Configuration'" in bundle

    @pytest.mark.usefixtures("two_targets")
    def test_outside_a_publish_no_configuration_values_ship(
        self, engine: Engine, workflow: WorkflowRuntime, tmp_path: Path
    ) -> None:
        bundle = self._bundle_file(engine, workflow, tmp_path, None)

        assert "this-targets-setting" not in bundle
        assert "do-not-ship-me" not in bundle

    @pytest.mark.usefixtures("two_targets")
    def test_the_open_workflow_keeps_every_targets_values(
        self, engine: Engine, workflow: WorkflowRuntime, tmp_path: Path
    ) -> None:
        self._bundle_file(engine, workflow, tmp_path, _target())

        other = engine.node_manager.get_node_by_name_in(workflow, "Other Configuration")
        assert other.get_parameter_value("secret") == "do-not-ship-me"

    @pytest.mark.usefixtures("two_targets")
    def test_a_value_another_node_also_holds_still_ships_for_that_node(
        self, engine: Engine, workflow: WorkflowRuntime, tmp_path: Path
    ) -> None:
        """Equal values share one pooled entry, so leaving a node's value out must not drop it for others."""
        _set(engine, workflow, "Consumer", "value", "do-not-ship-me")

        bundle = self._bundle_file(engine, workflow, tmp_path, _target())

        assert "do-not-ship-me" in bundle
        assert "parameter_name='secret'" not in bundle


class TestAConfigurationNodeCanBeCopiedWithAWarning:
    """Refusing the whole selection broke select-all copy and Duplicate on every published workflow.

    A copy's Configuration node is harmless clutter rather than a correctness problem:
    `_find_configuration_node` already tolerates more than one node for the same target by warning
    and using the first (the original, since it was always created first), so the next publish
    still reads from and writes to the original node, not the copy.
    """

    def test_copying_a_selection_that_holds_one_succeeds_with_a_warning(
        self, caplog: pytest.LogCaptureFixture, engine: Engine, workflow: WorkflowRuntime
    ) -> None:
        _create(engine, workflow, "_TargetConfiguration", "Target Configuration")

        result = _send(
            engine,
            SerializeSelectedNodesToCommandsRequest(
                nodes_to_serialize=[["Consumer", "1"], ["Target Configuration", "2"]]
            ),
            workflow,
        )

        assert isinstance(result, SerializeSelectedNodesToCommandsResultSuccess)
        assert any("Target Configuration" in record.message for record in caplog.records)

    def test_duplicating_one_succeeds_with_a_warning_and_the_original_is_still_found_first(
        self, caplog: pytest.LogCaptureFixture, engine: Engine, workflow: WorkflowRuntime
    ) -> None:
        _create(engine, workflow, "_TargetConfiguration", "Target Configuration")
        original = _configuration_nodes(engine, workflow)[0]

        result = _send(
            engine, DuplicateSelectedNodesRequest(nodes_to_duplicate=[["Target Configuration", "1"]]), workflow
        )

        assert isinstance(result, DuplicateSelectedNodesResultSuccess)
        assert any("Target Configuration" in record.message for record in caplog.records)
        assert len(_configuration_nodes(engine, workflow)) == 2  # noqa: PLR2004
        event_data = _publisher(MagicMock()).event_data
        assert isinstance(event_data, PublishWorkflowRegisteredEventData)
        assert engine.workflow_manager.publishing._find_configuration_node(workflow, event_data) is original
