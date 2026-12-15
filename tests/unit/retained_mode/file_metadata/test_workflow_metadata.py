"""Unit tests for workflow_metadata.py provenance collection functions."""

import asyncio
import dataclasses
import json
import logging
import threading
from collections import OrderedDict
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, NamedTuple, Self
from unittest.mock import AsyncMock, Mock, patch

import pytest
from griptape.artifacts import (
    AudioArtifact,
    BlobArtifact,
    BooleanArtifact,
    ErrorArtifact,
    GenericArtifact,
    ImageArtifact,
    ImageUrlArtifact,
    JsonArtifact,
    ListArtifact,
    TextArtifact,
    VideoUrlArtifact,
)
from pydantic import BaseModel, ConfigDict

from griptape_nodes.app.worker_routing import register_remote_handlers
from griptape_nodes.common.node_execution_origin import NodeExecutionOrigin, current_node_execution_origin
from griptape_nodes.exe_types.core_types import ParameterMode
from griptape_nodes.exe_types.flow import ControlFlow
from griptape_nodes.exe_types.node_types import NODE_GROUP_FLOW, NodeDependencies
from griptape_nodes.node_library.workflow_registry import new_workflow_id
from griptape_nodes.retained_mode.events.base_events import EventRequest, EventResultFailure, EventResultSuccess
from griptape_nodes.retained_mode.events.flow_events import (
    SerializedFlowCommands,
    SerializeFlowToCommandsRequest,
    SerializeFlowToCommandsResultFailure,
    SerializeFlowToCommandsResultSuccess,
)
from griptape_nodes.retained_mode.file_metadata.workflow_metadata import (
    FLOW_COMMANDS_KEY,
    _collect_workflow_info,
    acollect_workflow_metadata,
    artifact_summary_line,
    collect_sidecar_provenance,
    collect_workflow_metadata,
    parameter_values_for_metadata,
)
from griptape_nodes.serialization.commands import decode_commands
from griptape_nodes.serialization.values import UndecodedValue, register_value_codec
from griptape_nodes.worker.wire import result_body

if TYPE_CHECKING:
    from griptape_nodes.retained_mode.engine import Engine

KB = 1024
MB = 1024 * 1024


class SceneDescription:
    """Stands in for an object a node library defines, which has no plain-data form."""


@dataclasses.dataclass
class Shot:
    """A library-defined dataclass holding an artifact."""

    image: ImageArtifact
    label: str


class Take(BaseModel):
    """A pydantic model whose dump fails on the artifact it holds."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    image: ImageArtifact


@register_value_codec
class Credentials(dict):
    """A dict subclass whose codec leaves its token out."""

    def to_state(self) -> dict[str, Any]:
        return {"user": self["user"]}

    @classmethod
    def from_state(cls, state: dict[str, Any]) -> Self:
        return cls(state)


@dataclasses.dataclass
class ClientConfig:
    """A library-defined dataclass that keeps its key out of its text."""

    endpoint: str
    client: Any
    api_key: str = dataclasses.field(repr=False, default="sk-test")


@register_value_codec
class Settings(dict):
    """A dict subclass whose codec fails when its model is missing."""

    def to_state(self) -> dict[str, Any]:
        return {"model": self["model"]}

    @classmethod
    def from_state(cls, state: dict[str, Any]) -> Self:
        return cls(state)


class Span(NamedTuple):
    start: int
    end: int


class Frames(tuple):
    """A subclass of a tuple with no codec of its own, which a saved workflow can't save."""

    __slots__ = ()


class Tags(frozenset):
    """A subclass of a frozenset with no codec of its own, which a saved workflow can't save."""

    __slots__ = ()


class Label(str):
    """A subclass of text with no codec of its own."""

    __slots__ = ()


def _metadata_value_of(value: Any) -> Any:
    """What parameter_values_for_metadata records for one parameter holding `value`."""
    param, _ = _make_param("value")
    node = Mock()
    # A Mock answers truthy to everything; this value is not a parked key.
    node.local_objects.contains_a_parked_object.return_value = False
    node.parameters = [param]
    node._get_raw_parameter_value.return_value = value

    result = parameter_values_for_metadata("my_node", node)

    assert result is not None
    return result.values["value"]


def _make_param(
    name: str, *, exclude_from_metadata: bool = False, value: Any = None, modes: set | None = None
) -> tuple[Mock, Any]:
    param = Mock()
    param.name = name
    param.exclude_from_metadata = exclude_from_metadata
    param.allowed_modes = modes if modes is not None else {ParameterMode.INPUT, ParameterMode.PROPERTY}
    return param, value


class TestCollectWorkflowInfo:
    def test_returns_name_when_registry_lookup_fails(self) -> None:
        engine = Mock()
        engine.workflow_registry.get_workflow_by_name.side_effect = KeyError("not found")

        result = _collect_workflow_info(engine, "my_workflow")

        assert result == {"name": "my_workflow"}

    def test_includes_dates_and_version_when_present(self) -> None:
        workflow = Mock()
        workflow.metadata.creation_date = datetime(2026, 1, 1, tzinfo=UTC)
        workflow.metadata.last_modified_date = datetime(2026, 6, 1, tzinfo=UTC)
        workflow.metadata.engine_version_created_with = "1.2.3"
        workflow.metadata.description = None

        engine = Mock()
        engine.workflow_registry.get_workflow_by_name.return_value = workflow

        result = _collect_workflow_info(engine, "my_workflow")

        assert result["name"] == "my_workflow"
        assert "created" in result
        assert "modified" in result
        assert result["engine_version"] == "1.2.3"
        assert "description" not in result

    def test_omits_none_metadata_fields(self) -> None:
        workflow = Mock()
        workflow.metadata.creation_date = None
        workflow.metadata.last_modified_date = None
        workflow.metadata.engine_version_created_with = None
        workflow.metadata.description = None

        engine = Mock()
        engine.workflow_registry.get_workflow_by_name.return_value = workflow

        result = _collect_workflow_info(engine, "my_workflow")

        assert result == {"name": "my_workflow"}


class TestParameterValuesOf:
    def test_returns_none_when_there_is_no_node(self, caplog: pytest.LogCaptureFixture) -> None:
        with caplog.at_level(logging.WARNING, logger="griptape_nodes"):
            result = parameter_values_for_metadata("missing_node", None)

        assert result is None
        assert "missing_node" in caplog.text

    def test_collects_non_excluded_parameters(self) -> None:
        p1, _ = _make_param("prompt", value=None)
        p2, _ = _make_param("model", value=None)

        values = {"prompt": "hello", "model": "gpt-4"}
        node = Mock()
        # A Mock answers truthy to everything; these values are not parked keys.
        node.local_objects.contains_a_parked_object.return_value = False
        node.parameters = [p1, p2]
        node._get_raw_parameter_value.side_effect = values.get

        result = parameter_values_for_metadata("my_node", node)

        assert result is not None
        assert result.values == {"prompt": "hello", "model": "gpt-4"}
        assert result.omitted == []

    def test_excludes_metadata_excluded_parameters_from_values(self) -> None:
        pub, _ = _make_param("prompt", value=None)
        priv, _ = _make_param("password", exclude_from_metadata=True, value=None)

        values = {"prompt": "hello", "password": "secret"}
        node = Mock()
        # A Mock answers truthy to everything; these values are not parked keys.
        node.local_objects.contains_a_parked_object.return_value = False
        node.parameters = [pub, priv]
        node._get_raw_parameter_value.side_effect = values.get

        result = parameter_values_for_metadata("my_node", node)

        assert result is not None
        assert "password" not in result.values
        assert "prompt" in result.values
        assert result.omitted == ["password"]

    def test_skips_none_values(self) -> None:
        p, _ = _make_param("optional_param", value=None)

        node = Mock()
        # A Mock answers truthy to everything; these values are not parked keys.
        node.local_objects.contains_a_parked_object.return_value = False
        node.parameters = [p]
        node._get_raw_parameter_value.return_value = None

        result = parameter_values_for_metadata("my_node", node)

        assert result is not None
        assert result.values == {}
        assert result.omitted == []

    def test_skips_output_only_parameters(self) -> None:
        p, _ = _make_param("output_image", value=None, modes={ParameterMode.OUTPUT})

        node = Mock()
        # A Mock answers truthy to everything; these values are not parked keys.
        node.local_objects.contains_a_parked_object.return_value = False
        node.parameters = [p]
        node._get_raw_parameter_value.return_value = "some_value"

        result = parameter_values_for_metadata("my_node", node)

        assert result is not None
        assert result.values == {}

    def test_multiple_excluded_params_all_listed_in_omitted(self) -> None:
        p1, _ = _make_param("api_password", exclude_from_metadata=True, value=None)
        p2, _ = _make_param("db_password", exclude_from_metadata=True, value=None)
        p3, _ = _make_param("prompt", value=None)

        values = {"api_password": "s3cr3t", "db_password": "hunter2", "prompt": "hello"}
        node = Mock()
        # A Mock answers truthy to everything; these values are not parked keys.
        node.local_objects.contains_a_parked_object.return_value = False
        node.parameters = [p1, p2, p3]
        node._get_raw_parameter_value.side_effect = values.get

        result = parameter_values_for_metadata("my_node", node)

        assert result is not None
        assert set(result.omitted) == {"api_password", "db_password"}
        assert result.values == {"prompt": "hello"}


class TestArtifactSummaryLine:
    def test_artifact_without_bytes_has_no_size(self) -> None:
        assert artifact_summary_line(TextArtifact("a prompt", name="prompt.txt")) == "TextArtifact 'prompt.txt'"

    def test_artifact_named_by_its_id_is_its_type_alone(self) -> None:
        assert artifact_summary_line(TextArtifact("a prompt")) == "TextArtifact"

    def test_long_name_is_cut_to_200_characters(self) -> None:
        blob = BlobArtifact(b"x", name="n" * 300)

        assert artifact_summary_line(blob) == f"BlobArtifact '{'n' * 199}…' (1 bytes)"

    def test_name_of_200_characters_is_kept_whole(self) -> None:
        blob = BlobArtifact(b"x", name="n" * 200)

        assert artifact_summary_line(blob) == f"BlobArtifact '{'n' * 200}' (1 bytes)"


class TestMetadataFormOfValues:
    def test_artifact_holding_bytes_is_one_line_with_its_name_and_size(self) -> None:
        image = ImageArtifact(b"x" * 300 * KB, format="png", width=512, height=512, name="render.png")

        assert _metadata_value_of(image) == "ImageArtifact 'render.png' (300 KB)"

    def test_artifact_named_by_its_id_leaves_the_name_out(self) -> None:
        blob = BlobArtifact(b"x" * 100 * KB)
        assert blob.name == blob.id

        assert _metadata_value_of(blob) == "BlobArtifact (100 KB)"

    @pytest.mark.parametrize(
        ("size_bytes", "size_text"),
        [(500, "500 bytes"), (KB, "1 KB"), (MB - 1, "1023 KB"), (MB, "1.0 MB"), (5 * MB // 2, "2.5 MB")],
    )
    def test_size_is_written_in_the_largest_unit_under_its_value(self, size_bytes: int, size_text: str) -> None:
        audio = AudioArtifact(b"x" * size_bytes, format="wav", name="take.wav")

        assert _metadata_value_of(audio) == f"AudioArtifact 'take.wav' ({size_text})"

    @pytest.mark.parametrize("artifact_type", [ImageUrlArtifact, VideoUrlArtifact])
    def test_url_artifact_is_its_path(self, artifact_type: type) -> None:
        assert _metadata_value_of(artifact_type("{outputs}/render.png")) == "{outputs}/render.png"

    @pytest.mark.parametrize(
        ("artifact", "value"),
        [
            (TextArtifact("a red fox", name="prompt.txt"), "a red fox"),
            (JsonArtifact({"seed": 7}), {"seed": 7}),
            (BooleanArtifact(value=True), True),
            (ErrorArtifact("boom"), "boom"),
        ],
    )
    def test_artifact_without_bytes_is_its_value(self, artifact: Any, value: Any) -> None:
        assert _metadata_value_of(artifact) == value

    def test_generic_artifact_is_the_short_form_of_what_it_wraps(self) -> None:
        image = ImageArtifact(b"x" * 300 * KB, format="png", width=1, height=1, name="render.png")

        assert _metadata_value_of(GenericArtifact(image)) == "ImageArtifact 'render.png' (300 KB)"

    def test_generic_artifact_holding_itself_ends_at_its_type_name(self) -> None:
        wrapper: GenericArtifact[Any] = GenericArtifact(None)
        wrapper.value = wrapper

        assert _metadata_value_of(wrapper) == "GenericArtifact"

    def test_value_with_no_plain_data_form_is_its_type_name(self) -> None:
        assert _metadata_value_of(SceneDescription()) == "SceneDescription"

    def test_list_artifact_is_a_list_of_its_items_short_forms(self) -> None:
        images = ListArtifact([ImageArtifact(b"x" * 100 * KB, format="png", width=1, height=1, name="a.png")] * 3)

        assert _metadata_value_of(images) == ["ImageArtifact 'a.png' (100 KB)"] * 3

    def test_list_tuple_and_dict_keep_their_shape_with_each_item_shortened(self) -> None:
        image = ImageArtifact(b"x" * 2 * KB, format="png", width=1, height=1, name="a.png")
        value = {"shots": [image, (SceneDescription(), 3)], "label": "hero"}

        assert _metadata_value_of(value) == {
            "shots": ["ImageArtifact 'a.png' (2 KB)", ["SceneDescription", 3]],
            "label": "hero",
        }

    def test_list_holding_itself_ends_at_its_type_name(self) -> None:
        value: list[Any] = ["a"]
        value.append(value)

        assert _metadata_value_of(value) == ["a", "list"]

    def test_the_same_list_twice_keeps_its_shape_both_times(self) -> None:
        shots = [SceneDescription()]

        assert _metadata_value_of([shots, shots]) == [["SceneDescription"], ["SceneDescription"]]

    @pytest.mark.parametrize(
        ("value", "line"), [(b"x" * 3 * KB, "bytes (3 KB)"), (bytearray(5), "bytearray (5 bytes)")]
    )
    def test_bytes_on_their_own_are_their_type_and_size(self, value: bytes | bytearray, line: str) -> None:
        assert _metadata_value_of(value) == line

    def test_dict_with_keys_that_are_not_text_keeps_its_shape_with_text_keys(self) -> None:
        image = ImageArtifact(b"x" * 2 * KB, format="png", width=1, height=1, name="a.png")

        assert _metadata_value_of({1: image}) == {"1": "ImageArtifact 'a.png' (2 KB)"}

    def test_dict_key_that_is_an_object_is_its_type_name(self) -> None:
        assert _metadata_value_of({SceneDescription(): 1}) == {"SceneDescription": 1}

    def test_dict_key_that_is_bytes_is_its_type_and_size(self) -> None:
        assert _metadata_value_of({b"x" * 2 * KB: 1}) == {"bytes (2 KB)": 1}

    def test_dict_key_with_a_short_form_that_is_not_text_is_its_json_text(self) -> None:
        assert _metadata_value_of({Span(start=1, end=4): "a"}) == {'{"start": 1, "end": 4}': "a"}

    def test_subclass_of_a_container_keeps_its_shape(self) -> None:
        value = OrderedDict(scene=SceneDescription())

        assert _metadata_value_of(value) == {"scene": "SceneDescription"}

    def test_undecoded_value_keeps_the_encoding_it_arrived_as(self) -> None:
        data = {"$type": "some_library.nodes:Scene", "shots": 3}

        assert _metadata_value_of(UndecodedValue(data, reason="not loaded here")) == data

    def test_object_with_a_codec_is_the_state_it_saves(self) -> None:
        assert _metadata_value_of(Path("render.png")) == "render.png"

    def test_object_with_a_codec_has_the_artifacts_in_its_state_shortened(self) -> None:
        image = ImageArtifact(b"x" * 300 * KB, format="png", width=1, height=1, name="render.png")

        assert _metadata_value_of(Shot(image=image, label="hero")) == {
            "image": "ImageArtifact 'render.png' (300 KB)",
            "label": "hero",
        }

    def test_object_whose_codec_fails_is_its_type_name(self) -> None:
        assert _metadata_value_of(Take(image=ImageArtifact(b"x", format="png", width=1, height=1))) == "Take"

    def test_dict_subclass_with_a_codec_is_the_state_its_codec_saves(self) -> None:
        assert _metadata_value_of(Credentials(user="ana", token="s3cr3t")) == {"user": "ana"}  # noqa: S106 test value

    def test_dict_subclass_whose_codec_fails_is_its_type_name(self) -> None:
        assert _metadata_value_of(Settings(api_key="sk-test")) == "Settings"

    def test_named_tuple_is_its_fields(self) -> None:
        assert _metadata_value_of(Span(start=1, end=4)) == {"start": 1, "end": 4}

    def test_object_with_a_part_that_cannot_be_saved_is_its_type_name(self) -> None:
        config = ClientConfig(endpoint="https://example.com", client=threading.Lock())

        assert _metadata_value_of(config) == "ClientConfig"

    def test_object_holding_one_with_a_part_that_cannot_be_saved_is_its_type_name(self) -> None:
        inner = ClientConfig(endpoint="https://example.com", client=threading.Lock())
        outer = ClientConfig(endpoint="https://example.org", client=[inner])

        assert _metadata_value_of(outer) == "ClientConfig"

    def test_object_beside_one_with_a_part_that_cannot_be_saved_is_its_state(self) -> None:
        config = ClientConfig(endpoint="https://example.com", client=threading.Lock())

        assert _metadata_value_of([config, Span(start=1, end=4)]) == ["ClientConfig", {"start": 1, "end": 4}]

    @pytest.mark.parametrize(
        "client",
        [
            pytest.param({SceneDescription: 1}, id="dict keyed by a class"),
            pytest.param(Frames((1, 2)), id="subclass of a tuple"),
            pytest.param(Tags({"hero"}), id="subclass of a frozenset"),
        ],
    )
    def test_object_holding_a_part_the_workflow_cannot_save_is_its_type_name(self, client: Any) -> None:
        assert _metadata_value_of(ClientConfig(endpoint="https://example.com", client=client)) == "ClientConfig"

    def test_object_whose_class_is_defined_in_a_function_is_its_type_name(self) -> None:
        @dataclasses.dataclass
        class LocalConfig:
            endpoint: str

        assert _metadata_value_of(LocalConfig(endpoint="https://example.com")) == "LocalConfig"

    def test_object_holding_a_list_that_holds_itself_is_its_type_name(self) -> None:
        looped: list[Any] = ["a"]
        looped.append(looped)

        assert _metadata_value_of(ClientConfig(endpoint="https://example.com", client=looped)) == "ClientConfig"

    def test_wrapped_object_with_a_part_that_cannot_be_saved_is_its_type_name(self) -> None:
        config = ClientConfig(endpoint="https://example.com", client=threading.Lock())

        assert _metadata_value_of(GenericArtifact(config)) == "ClientConfig"

    def test_set_is_a_list_of_its_items(self) -> None:
        assert _metadata_value_of({3}) == [3]

    def test_set_has_its_items_shortened_and_sorted(self) -> None:
        assert _metadata_value_of(frozenset({b"x" * 2 * KB, "a", 1})) == ["a", "bytes (2 KB)", 1]

    def test_infinite_float_is_its_text(self) -> None:
        assert _metadata_value_of(float("inf")) == "inf"

    def test_subclass_of_text_is_its_text(self) -> None:
        assert _metadata_value_of(Label("hero")) == "hero"


def _make_workflow(
    engine: Mock,
    *,
    workflow_name: str = "test_workflow",
    has_flow: bool = True,
    flow_name: str = "ControlFlow_1",
    resolving_nodes: list[str] | None = None,
) -> Mock:
    """Build a mock workflow runtime, and answer the engine's per-workflow lookups for it."""
    engine.library_manager.is_worker = False
    workflow = Mock()
    workflow.workflow_id = "wf-1"
    workflow.context.has_current_flow.return_value = has_flow
    flow = ControlFlow(flow_name, engine)
    workflow.context.get_current_flow.return_value = flow
    workflow.context.execution_flow_or_none.return_value = flow if has_flow else None
    workflow.objects.get_as_type.return_value = None
    engine.flow_manager.flow_state_in.return_value = (None, resolving_nodes or [], None)
    engine.workflow_registry.get.return_value.name = workflow_name
    return workflow


class TestCollectSidecarProvenance:
    def test_with_no_workflow_records_nothing(self) -> None:
        engine = Mock()

        assert collect_sidecar_provenance(engine, None) == {}

    def test_reads_the_given_workflow(self) -> None:
        engine = Mock()
        workflow = _make_workflow(engine, workflow_name="given", flow_name="GivenFlow")

        result = collect_sidecar_provenance(engine, workflow)

        assert result["workflow"]["name"] == "given"
        assert result["flow"]["name"] == "GivenFlow"
        engine.workflow_registry.get.assert_called_with("wf-1")

    def test_flow_block_uses_first_resolving_node_as_node_name(self) -> None:
        engine = Mock()
        workflow = _make_workflow(engine, resolving_nodes=["NodeA", "NodeB"])

        result = collect_sidecar_provenance(engine, workflow)

        assert result["flow"]["node_name"] == "NodeA"
        assert "resolving_nodes" not in result["flow"]

    def test_excluded_params_in_parameters_omitted_not_parameters(self) -> None:
        priv, _ = _make_param("password", exclude_from_metadata=True, value=None)
        pub, _ = _make_param("prompt", value=None)

        param_values = {"password": "s3cr3t", "prompt": "hi"}
        node = Mock()
        # A Mock answers truthy to everything; these values are not parked keys.
        node.local_objects.contains_a_parked_object.return_value = False
        node.parameters = [priv, pub]
        node._get_raw_parameter_value.side_effect = param_values.get

        engine = Mock()
        workflow = _make_workflow(engine, resolving_nodes=["MyNode"])
        workflow.objects.get_as_type.return_value = node

        result = collect_sidecar_provenance(engine, workflow)

        assert result["parameters"] == {"prompt": "hi"}
        assert result["parameters_omitted"] == ["password"]

    def test_parameters_omitted_absent_when_no_excluded_params(self) -> None:
        pub, _ = _make_param("prompt", value=None)

        node = Mock()
        # A Mock answers truthy to everything; these values are not parked keys.
        node.local_objects.contains_a_parked_object.return_value = False
        node.parameters = [pub]
        node._get_raw_parameter_value.return_value = "hello"

        engine = Mock()
        workflow = _make_workflow(engine, resolving_nodes=["MyNode"])
        workflow.objects.get_as_type.return_value = node

        result = collect_sidecar_provenance(engine, workflow)

        assert "parameters_omitted" not in result
        assert "prompt" in result["parameters"]

    def test_no_flow_block_when_no_flow_context(self) -> None:
        engine = Mock()
        workflow = _make_workflow(engine, has_flow=False)

        result = collect_sidecar_provenance(engine, workflow)

        assert "workflow" in result
        assert "flow" not in result
        assert "parameters" not in result


class TestCollectWorkflowMetadata:
    def test_returns_no_replacement_without_a_workflow(self) -> None:
        result = collect_workflow_metadata(Mock(), None)

        assert result == {}

    def test_reads_the_given_workflow(self) -> None:
        engine = Mock()
        workflow = _make_workflow(engine, workflow_name="given", flow_name="GivenFlow", resolving_nodes=["MyNode"])

        with patch(
            "griptape_nodes.retained_mode.file_metadata.workflow_metadata._serialize_flow",
            return_value="serialized commands",
        ) as serialize:
            result = collect_workflow_metadata(engine, workflow)

        assert result["gtn_workflow_name"] == "given"
        assert result["gtn_flow_name"] == "GivenFlow"
        assert result["gtn_node_name"] == "MyNode"
        serialize.assert_called_once_with(workflow, "GivenFlow")

    @pytest.mark.parametrize("canvas_state", ["available", "unregistered", "unparented"])
    def test_collector_walks_nested_group_bodies(self, canvas_state: str) -> None:
        engine = Mock()
        workflow = _make_workflow(engine, flow_name="InnerBody")
        inner_body = ControlFlow("InnerBody", engine, metadata={"flow_type": NODE_GROUP_FLOW})
        outer_body = ControlFlow("OuterBody", engine, metadata={"flow_type": NODE_GROUP_FLOW})
        canvas = ControlFlow("NestedCanvas", engine)
        workflow.context.execution_flow_or_none.return_value = inner_body
        workflow.flows.name_to_parent_name = {inner_body.name: outer_body.name}
        if canvas_state != "unparented":
            workflow.flows.name_to_parent_name[outer_body.name] = canvas.name
        available_flows = {outer_body.name: outer_body}
        if canvas_state == "available":
            available_flows[canvas.name] = canvas
        workflow.objects.get_as_type.side_effect = lambda name, _type: available_flows.get(name)

        with patch(
            "griptape_nodes.retained_mode.file_metadata.workflow_metadata._serialize_flow",
            return_value="serialized commands",
        ) as serialize:
            result = collect_workflow_metadata(engine, workflow)

        if canvas_state != "available":
            assert result == {}
            serialize.assert_not_called()
        else:
            assert result["gtn_flow_name"] == canvas.name
            serialize.assert_called_once_with(workflow, canvas.name)

    @pytest.mark.parametrize(
        "origin",
        [None, NodeExecutionOrigin("wf-1", None), NodeExecutionOrigin("other", "OtherFlow")],
        ids=["no_execution", "older_sender", "different_workflow"],
    )
    def test_worker_without_a_matching_flow_origin_omits_flow_metadata(
        self, origin: NodeExecutionOrigin | None
    ) -> None:
        engine = Mock()
        workflow = _make_workflow(engine, flow_name="__worker_node_copies__")
        engine.library_manager.is_worker = True

        token = current_node_execution_origin.set(origin)
        try:
            result = collect_workflow_metadata(engine, workflow)
        finally:
            current_node_execution_origin.reset(token)

        assert result == {}
        workflow.handle_request.assert_not_called()

    def test_worker_serialization_failure_returns_no_replacement(self) -> None:
        engine = Mock()
        workflow = _make_workflow(engine, flow_name="__worker_node_copies__")
        engine.library_manager.is_worker = True

        workflow.handle_request.return_value = SerializeFlowToCommandsResultFailure(result_details="Flow unavailable")
        token = current_node_execution_origin.set(NodeExecutionOrigin(workflow.workflow_id, "SourceFlow"))
        try:
            result = collect_workflow_metadata(engine, workflow)
        finally:
            current_node_execution_origin.reset(token)

        assert result == {}
        workflow.handle_request.assert_called_once()
        assert workflow.handle_request.call_args.args[0].flow_name == "SourceFlow"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("serialization_succeeds", [True, False], ids=["serialized", "denied"])
    async def test_async_worker_collection_uses_the_origin_flow(
        self, engine: "Engine", *, serialization_succeeds: bool
    ) -> None:
        workflow = engine.context_manager.adopt_orchestrator_workflow(new_workflow_id(), "Worker Test", None, None)
        entry = engine.workflow_registry.get(workflow.workflow_id)
        commands = SerializedFlowCommands(
            flow_initialization_command=None,
            serialized_node_commands=[],
            serialized_connections=[],
            unique_parameter_uuid_to_values={},
            set_parameter_value_commands={},
            set_lock_commands_per_node={},
            sub_flows_commands=[],
            node_dependencies=NodeDependencies(),
            node_types_used=set(),
            flow_name="SourceFlow",
        )
        success = SerializeFlowToCommandsResultSuccess(result_details="OK", serialized_flow_commands=commands)
        failure = SerializeFlowToCommandsResultFailure(result_details="Flow unavailable")

        async def answer(event: EventRequest) -> dict[str, Any]:
            if not serialization_succeeds:
                return result_body(EventResultFailure(request=event.request, result=failure))
            return result_body(EventResultSuccess(request=event.request, result=success))

        send = AsyncMock(side_effect=answer)
        transport = Mock(request_from_worker=send)
        engine.event_manager.configure_worker_forwarding(
            request_client=transport, websocket_event_loop=asyncio.get_running_loop()
        )
        register_remote_handlers(engine.event_manager)
        scratch_flow = ControlFlow("__worker_node_copies__", engine)
        token = current_node_execution_origin.set(NodeExecutionOrigin(workflow.workflow_id, "SourceFlow"))
        try:
            with (
                engine.run_in_worker_workflow(workflow),
                engine.event_manager.node_execution_scope(),
                workflow.context.flow(scratch_flow),
                patch.object(engine.library_manager, "_is_worker", True),
            ):
                result = await acollect_workflow_metadata(engine, workflow)
        finally:
            current_node_execution_origin.reset(token)

        send.assert_awaited_once()
        event = send.call_args.args[0]
        assert event.open_workflow_id == workflow.workflow_id
        request = event.request
        assert isinstance(request, SerializeFlowToCommandsRequest)
        assert request.flow_name == "SourceFlow"
        assert request.include_run_results is False

        if not serialization_succeeds:
            assert result == {}
            return

        assert result["gtn_workflow_name"] == entry.name
        assert datetime.fromisoformat(result["gtn_workflow_created"]) == entry.metadata.creation_date
        assert result["gtn_flow_name"] == "SourceFlow"
        assert datetime.fromisoformat(result["gtn_saved_at"]).tzinfo == UTC
        assert decode_commands(json.loads(result[FLOW_COMMANDS_KEY]), SerializedFlowCommands) == commands

    def test_excluded_params_excluded_from_png_metadata(self) -> None:
        priv, _ = _make_param("password", exclude_from_metadata=True, value=None)
        pub, _ = _make_param("prompt", value=None)

        param_values = {"password": "s3cr3t", "prompt": "hello"}
        node = Mock()
        # A Mock answers truthy to everything; these values are not parked keys.
        node.local_objects.contains_a_parked_object.return_value = False
        node.parameters = [priv, pub]
        node._get_raw_parameter_value.side_effect = param_values.get

        engine = Mock()
        workflow = _make_workflow(engine, resolving_nodes=["MyNode"])
        workflow.objects.get_as_type.return_value = node

        with patch(
            "griptape_nodes.retained_mode.file_metadata.workflow_metadata._serialize_flow",
            return_value="serialized commands",
        ):
            result = collect_workflow_metadata(engine, workflow)

        assert "gtn_param_prompt" in result
        assert "gtn_param_password" not in result
