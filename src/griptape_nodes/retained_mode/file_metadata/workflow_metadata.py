"""Workflow metadata collection for files saved through the retained mode API."""

from __future__ import annotations

import logging
import math
from contextvars import ContextVar
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, NamedTuple, TypeGuard

from griptape.artifacts import BaseArtifact

from griptape_nodes.common.node_execution_origin import current_node_execution_origin
from griptape_nodes.exe_types.core_types import ParameterMode
from griptape_nodes.exe_types.flow import ControlFlow
from griptape_nodes.exe_types.node_types import NODE_GROUP_FLOW, BaseNode
from griptape_nodes.retained_mode.events.flow_events import (
    SerializeFlowToCommandsRequest,
    SerializeFlowToCommandsResultSuccess,
)
from griptape_nodes.serialization.commands import encode_commands
from griptape_nodes.serialization.values import (
    JsonValue,
    Unencodable,
    ValueEncodeError,
    codec_state,
    dump_json,
    try_encode,
    untag,
)

if TYPE_CHECKING:
    from griptape_nodes.retained_mode.engine import Engine
    from griptape_nodes.retained_mode.events.base_events import ResultPayload
    from griptape_nodes.retained_mode.runtime.workflow_runtime import WorkflowRuntime

logger = logging.getLogger("griptape_nodes")

# Metadata namespace prefix for all auto-injected fields
METADATA_NAMESPACE = "gtn_"

# Metadata key for storing flow commands
FLOW_COMMANDS_KEY = f"{METADATA_NAMESPACE}flow_commands"

_BYTES_PER_KB = 1024
_BYTES_PER_MB = 1024 * 1024
# Long enough for a file name or a path, short enough to read at a glance.
_SUMMARY_NAME_CHARS = 200

writing_image_preview: ContextVar[bool] = ContextVar("writing_image_preview", default=False)


class ParameterValueCollection(NamedTuple):
    """A node's parameter values as embedded in file metadata, and the names left out of them."""

    values: dict[str, Any]
    omitted: list[str]


def png_workflow_canvas(workflow: WorkflowRuntime) -> ControlFlow | None:
    """Find the canvas to embed, walking out of any internal group bodies."""
    flow = workflow.context.execution_flow_or_none()
    while flow is not None and flow.metadata.get("flow_type") == NODE_GROUP_FLOW:
        parent_name = workflow.flows.name_to_parent_name.get(flow.name)
        if parent_name is None:
            return None
        flow = workflow.objects.get_as_type(parent_name, ControlFlow)
    return flow


def _flow_serialization_request(flow_name: str) -> SerializeFlowToCommandsRequest:
    is_preview = writing_image_preview.get()
    return SerializeFlowToCommandsRequest(
        flow_name=flow_name,
        include_create_flow_command=False,
        include_run_results=is_preview,
        include_connected_input_values=is_preview,
    )


def _serialize_flow(workflow: WorkflowRuntime, flow_name: str) -> str | None:
    return _encode_flow_result(flow_name, workflow.handle_request(_flow_serialization_request(flow_name)))


def _encode_flow_result(flow_name: str, serialize_result: ResultPayload) -> str | None:
    if not isinstance(serialize_result, SerializeFlowToCommandsResultSuccess):
        logger.warning("Failed to serialize flow '%s' to commands", flow_name)
        return None
    for value_left_out in serialize_result.values_left_out:
        logger.warning(value_left_out.save_warning())

    try:
        text = dump_json(encode_commands(serialize_result.serialized_flow_commands), separators=(",", ":"))
    except ValueEncodeError as error:
        logger.warning("Attempted to embed flow '%s' in image metadata. Failed because %s", flow_name, error)
        return None
    return text


def parameter_values_for_metadata(node_name: str, node: BaseNode | None) -> ParameterValueCollection | None:
    """Collect current parameter values from a node's INPUT and PROPERTY parameters.

    Parameters marked exclude_from_metadata=True are excluded from the returned values and listed
    in the omitted field instead, so callers can surface the omission without revealing
    the value.

    Each value is recorded in a short form for a person to read, never to rebuild the value from:
    see `_metadata_form`.

    Returns:
        ParameterValueCollection with serialized values and omitted exclude_from_metadata parameter names,
        or None when there is no node.
    """
    if node is None:
        logger.warning("Node '%s' not found for parameter collection", node_name)
        return None

    eligible_parameters = [
        param
        for param in node.parameters
        if ParameterMode.INPUT in param.allowed_modes or ParameterMode.PROPERTY in param.allowed_modes
    ]

    values: dict[str, Any] = {}
    omitted: list[str] = []

    for param in eligible_parameters:
        if param.exclude_from_metadata:
            omitted.append(param.name)
            continue

        value = node._get_raw_parameter_value(param.name)
        if value is None:
            continue
        # A key into one process's memory is dead on reload, and this feeds image sidecar and PNG
        # provenance, so it must not carry one. Reported alongside the deliberately excluded ones because
        # the effect on the reader is the same: the value is not here.
        if node.local_objects.contains_a_parked_object(value):
            omitted.append(param.name)
            continue

        values[param.name] = _metadata_form(value, _Walk())

    return ParameterValueCollection(values=values, omitted=omitted)


class _Walk:
    """What a walk through one parameter value has seen so far."""

    def __init__(self) -> None:
        # The ids of the values being walked, so one that holds itself ends at its type's name.
        self.entered: set[int] = set()
        # Whether the walk is inside an object already found to have a saveable form, so every part of
        # it has one too.
        self.inside_saveable_object = False


def _metadata_form(value: Any, walk: _Walk) -> JsonValue:
    """The short form of a parameter value for a saved file's metadata.

    - An artifact holding bytes becomes its `artifact_summary_line`, such as
      "ImageArtifact 'render.png' (300 KB)", and bytes on their own become "bytes (300 KB)".
    - Any other artifact becomes the short form of its value: a URL artifact its path, a text
      artifact its text, a list artifact a list.
    - A list, tuple or dict keeps its shape, each item in its short form. A dict key that is not
      text becomes its short form's text; when two keys have the same text, the later one is kept.
    - A set becomes a list of its items' short forms, sorted.
    - Any other object becomes the short form of the state its codec saves, such as a dataclass's
      fields, so an artifact inside it is shortened too. A griptape object's state is what its
      `to_dict()` saves, which already holds any artifact inside it in full. An object with a part
      that can't be saved becomes its type's name, as the saved workflow leaves it out.
    - A value with no plain-data form, or one that holds itself, becomes its type's name.
    """
    if isinstance(value, BaseArtifact) and isinstance(value.value, bytes):
        return artifact_summary_line(value)
    if isinstance(value, (bytes, bytearray)):
        return f"{type(value).__name__} ({_size_text(len(value))})"
    if _is_plain_scalar(value):
        return value
    if id(value) in walk.entered:
        return type(value).__name__
    walk.entered.add(id(value))
    form = _parts_form(value, walk)
    walk.entered.discard(id(value))
    return form


def _parts_form(value: Any, walk: _Walk) -> JsonValue:
    """The short form of a value that is not plain data, built from the short forms of its parts."""
    if isinstance(value, BaseArtifact):
        return _metadata_form(value.value, walk)
    # Before the container checks, so a list or dict subclass with a codec saves only what its codec does.
    try:
        state = codec_state(value)
    except ValueEncodeError:
        # A saved workflow leaves out a value whose codec fails, so its parts aren't recorded either.
        return type(value).__name__
    if not isinstance(state, Unencodable):
        return _codec_state_form(value, state, walk)
    return _codecless_form(value, walk)


def _codecless_form(value: Any, walk: _Walk) -> JsonValue:
    """The short form of a value whose class has no codec: a container, or a value the encoder handles."""
    if isinstance(value, dict):
        return {_key_text(key, walk): _metadata_form(item, walk) for key, item in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return _items_form(value, walk)
    # Anything else: a subclass of a plain type, or a value with no plain-data form at all.
    encoded = try_encode(value)
    if isinstance(encoded, Unencodable):
        return type(value).__name__
    return untag(encoded)


def _codec_state_form(value: Any, state: Any, walk: _Walk) -> JsonValue:
    """The short form of an object's codec state, or its type's name when a saved workflow can't save it.

    A saved workflow leaves out an object with a part it can't save, so the metadata does too. Its
    state may hold a field the object keeps out of its text, such as a key marked `repr=False`, and
    recording that state part by part would put the field in a file meant to be shared.
    """
    if walk.inside_saveable_object:
        return _metadata_form(state, walk)
    # The workflow encoder decides, so the two can't disagree. Only the outermost object is encoded: once
    # it has a saveable form, so does every part of it, and each part's bytes are encoded once.
    if isinstance(try_encode(value), Unencodable):
        return type(value).__name__
    walk.inside_saveable_object = True
    form = _metadata_form(state, walk)
    walk.inside_saveable_object = False
    return form


def _key_text(key: Any, walk: _Walk) -> str:
    """A dict key as text: its short form, or that form's JSON text when it is not text itself."""
    form = _metadata_form(key, walk)
    if isinstance(form, str):
        return form
    return dump_json(form)


def _items_form(value: list | tuple | set | frozenset, walk: _Walk) -> list[JsonValue]:
    """The short forms of a list's, tuple's or set's items, in order."""
    forms = [_metadata_form(item, walk) for item in value]
    if isinstance(value, (set, frozenset)):
        # A set has no order of its own, so its items are sorted to record the same set the same way.
        forms.sort(key=dump_json)
    return forms


def _is_plain_scalar(value: Any) -> TypeGuard[bool | int | float | str | None]:
    """Whether `value` is None, or exactly a bool, int, text or finite float."""
    if value is None or type(value) in (bool, int, str):
        return True
    return type(value) is float and math.isfinite(value)


def artifact_summary_line(artifact: BaseArtifact) -> str:
    """One line naming an artifact for a person to read, such as "ImageArtifact 'render.png' (300 KB)".

    It gives the artifact's type, its name when it has one of its own (cut to 200 characters), and its
    size when it holds bytes. Saved-file metadata and provenance records describe an artifact with
    this line, so the same artifact reads the same way in both.
    """
    parts = [type(artifact).__name__]
    # An artifact nobody named takes its random id as its name, which tells a reader nothing.
    if artifact.name and artifact.name != artifact.id:
        parts.append(f"'{_cut_name(artifact.name)}'")
    if isinstance(artifact.value, bytes):
        parts.append(f"({_size_text(len(artifact.value))})")
    return " ".join(parts)


def _cut_name(name: str) -> str:
    if len(name) <= _SUMMARY_NAME_CHARS:
        return name
    return name[: _SUMMARY_NAME_CHARS - 1] + "…"


def _size_text(size_bytes: int) -> str:
    if size_bytes < _BYTES_PER_KB:
        return f"{size_bytes} bytes"
    if size_bytes < _BYTES_PER_MB:
        return f"{size_bytes // _BYTES_PER_KB} KB"
    return f"{size_bytes / _BYTES_PER_MB:.1f} MB"


def _collect_workflow_info(engine: Engine, workflow_name: str) -> dict[str, Any]:
    """Build the structured workflow provenance block for a given workflow name."""
    info: dict[str, Any] = {"name": workflow_name}
    try:
        workflow = engine.workflow_registry.get_workflow_by_name(workflow_name)
        if workflow.metadata.creation_date:
            info["created"] = workflow.metadata.creation_date.isoformat()
        if workflow.metadata.last_modified_date:
            info["modified"] = workflow.metadata.last_modified_date.isoformat()
        if workflow.metadata.engine_version_created_with:
            info["engine_version"] = workflow.metadata.engine_version_created_with
        if workflow.metadata.description:
            info["description"] = workflow.metadata.description
    except Exception:  # noqa: S110
        pass
    return info


def _collect_raw_provenance_in(
    engine: Engine, workflow: WorkflowRuntime, *, include_flow: bool = True, for_png: bool = False
) -> dict[str, Any]:
    """Collect structured provenance for `workflow` without any output formatting.

    collect_workflow_metadata() flattens the result into PNG text-chunk strings, and
    collect_sidecar_provenance() formats it as JSON.

    Collect workflow identity on every path. A worker embedding PNG metadata supplies its
    originating flow separately because its local graph only holds node copies.

    Returns:
        Dict with 'workflow' and optional 'flow', 'parameters', and 'parameters_omitted' keys.
        'flow' always includes a 'resolving_nodes' list so callers can decide how to present
        multiple nodes. 'parameters_omitted' is present when at least one parameter has
        exclude_from_metadata=True.
    """
    result: dict[str, Any] = {
        "workflow": _collect_workflow_info(engine, engine.workflow_registry.get(workflow.workflow_id).name)
    }

    if not include_flow:
        return result

    try:
        if for_png:
            flow = png_workflow_canvas(workflow)
        elif workflow.context.has_current_flow():
            flow = workflow.context.get_current_flow()
        else:
            return result
        if flow is None:
            return result
        _, resolving_nodes, _ = engine.flow_manager.flow_state_in(workflow, flow)
        collection = None
        if resolving_nodes:
            node_name = resolving_nodes[0]
            collection = parameter_values_for_metadata(node_name, workflow.objects.get_as_type(node_name, BaseNode))
        _add_flow_provenance(result, flow.name, resolving_nodes, collection)
    except Exception:
        logger.exception("Failed to collect flow/node metadata for provenance")

    return result


def _add_flow_provenance(
    result: dict[str, Any], flow_name: str, resolving_nodes: list[str], collection: ParameterValueCollection | None
) -> None:
    """Add the flow block, and the first resolving node's parameters when collected, to `result`."""
    result["flow"] = {"name": flow_name, "resolving_nodes": list(resolving_nodes)}
    if collection is None:
        return
    if collection.values:
        result["parameters"] = collection.values
    if collection.omitted:
        result["parameters_omitted"] = collection.omitted


def collect_sidecar_provenance(engine: Engine, workflow: WorkflowRuntime | None) -> dict[str, Any]:
    """Collect structured provenance data for the sidecar JSON file of a file written for `workflow`.

    Collects the raw provenance and reshapes the flow block for the
    sidecar's JSON schema. Private parameters are already excluded by
    parameter_values_for_metadata(); this function passes 'parameters_omitted' through
    unchanged. Unlike collect_workflow_metadata(), values stay typed (not stringified).

    Args:
        engine: The engine whose flow manager and workflow registry supply the metadata.
        workflow: The workflow the file was written for, or None, which records no provenance.

    Returns:
        Dict with optional 'workflow', 'flow', 'parameters', and 'parameters_omitted' keys.
    """
    if workflow is None:
        return {}
    raw = _collect_raw_provenance_in(engine, workflow)
    result: dict[str, Any] = {}

    if "workflow" in raw:
        result["workflow"] = raw["workflow"]

    if "flow" in raw:
        resolving_nodes = raw["flow"]["resolving_nodes"]
        flow_info: dict[str, Any] = {"name": raw["flow"]["name"]}
        if resolving_nodes:
            flow_info["node_name"] = resolving_nodes[0]
        result["flow"] = flow_info

    if "parameters" in raw:
        result["parameters"] = raw["parameters"]

    if "parameters_omitted" in raw:
        result["parameters_omitted"] = raw["parameters_omitted"]

    return result


def _flatten_workflow_info(wf: dict[str, Any], metadata: dict[str, str]) -> None:
    """Write a workflow provenance block into a flat gtn_-prefixed string dict."""
    metadata[f"{METADATA_NAMESPACE}workflow_name"] = wf["name"]
    if wf.get("created"):
        metadata[f"{METADATA_NAMESPACE}workflow_created"] = wf["created"]
    if wf.get("modified"):
        metadata[f"{METADATA_NAMESPACE}workflow_modified"] = wf["modified"]
    if wf.get("engine_version"):
        metadata[f"{METADATA_NAMESPACE}engine_version"] = wf["engine_version"]
    if wf.get("description"):
        metadata[f"{METADATA_NAMESPACE}workflow_description"] = wf["description"]


def collect_workflow_metadata(engine: Engine, workflow: WorkflowRuntime | None) -> dict[str, str]:
    """Collect the PNG workflow metadata from a synchronous caller."""
    metadata = _collect_png_fields(engine, workflow)
    flow_name = metadata.get(f"{METADATA_NAMESPACE}flow_name")
    if workflow is None or flow_name is None:
        return {}
    return _complete_png_fields(metadata, _serialize_flow(workflow, flow_name))


async def acollect_workflow_metadata(engine: Engine, workflow: WorkflowRuntime | None) -> dict[str, str]:
    """Collect the PNG workflow metadata without blocking on a forwarded request."""
    metadata = _collect_png_fields(engine, workflow)
    flow_name = metadata.get(f"{METADATA_NAMESPACE}flow_name")
    if workflow is None or flow_name is None:
        return metadata if writing_image_preview.get() else {}
    result = await workflow.ahandle_request(_flow_serialization_request(flow_name))
    return _complete_png_fields(metadata, _encode_flow_result(flow_name, result))


def _complete_png_fields(metadata: dict[str, str], commands: str | None) -> dict[str, str]:
    if commands is None:
        return metadata if writing_image_preview.get() else {}
    return {**metadata, FLOW_COMMANDS_KEY: commands}


def _collect_png_fields(engine: Engine, workflow: WorkflowRuntime | None) -> dict[str, str]:
    metadata = {f"{METADATA_NAMESPACE}saved_at": datetime.now(UTC).isoformat()}
    if workflow is None:
        return metadata

    is_worker = engine.library_manager.is_worker
    raw = _collect_raw_provenance_in(engine, workflow, include_flow=not is_worker, for_png=True)

    if is_worker:
        origin = current_node_execution_origin.get()
        if (
            origin is not None
            and origin.active
            and origin.workflow_id == workflow.workflow_id
            and origin.flow_name is not None
        ):
            _add_flow_provenance(raw, origin.flow_name, [], None)

    if "workflow" in raw:
        _flatten_workflow_info(raw["workflow"], metadata)

    if "flow" not in raw:
        return metadata

    fl = raw["flow"]
    metadata[f"{METADATA_NAMESPACE}flow_name"] = fl["name"]
    resolving_nodes = fl["resolving_nodes"]

    if resolving_nodes:
        metadata[f"{METADATA_NAMESPACE}node_name"] = ", ".join(resolving_nodes)

    if "parameters" in raw:
        for param_name, param_value in raw["parameters"].items():
            metadata[f"{METADATA_NAMESPACE}param_{param_name}"] = str(param_value)

    return metadata
