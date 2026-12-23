"""Fixture nodes for the workflow-backed node e2e test.

Provides the Start Flow / End Flow pair and a transform node that ``shout_workflow.py`` wires
together, plus ``CountdownNode``, a branching node that ``countdown_workflow.py`` uses to stop
its own recursion, ``FailingNode``, which always raises, ``IndexFailingNode``, which raises a
different error for even and odd indexes, ``FixtureGroupNode``, a group that runs its
members, ``ImportAndRunWorkflowNode``, which runs a workflow the way the standard library's
``SubflowWorkflowNode`` does, and ``NestingProbeNode``, which records the loop pass the engine
reports for it. The library JSON declares ``shout_workflow.py`` in its ``workflow_nodes`` list, so
registering this library also produces a ``ShoutWorkflow`` node type generated from the workflow
file.
"""

from __future__ import annotations

from typing import Any, ClassVar

from griptape_nodes.exe_types.core_types import (
    ControlParameterInput,
    ControlParameterOutput,
    NodeError,
    Parameter,
    ParameterMode,
)
from griptape_nodes.exe_types.node_groups.subflow_node_group import SubflowNodeGroup
from griptape_nodes.exe_types.node_types import BaseNode, ControlNode, EndNode, StartNode
from griptape_nodes.retained_mode.events.execution_events import (
    GetLoopPassForNodeRequest,
    GetLoopPassForNodeResultSuccess,
    StartLocalSubflowRequest,
    StartLocalSubflowResultSuccess,
)
from griptape_nodes.retained_mode.events.node_events import (
    GetFlowForNodeRequest,
    GetFlowForNodeResultSuccess,
    SetNodeMetadataRequest,
)
from griptape_nodes.retained_mode.events.workflow_events import (
    ImportWorkflowAsReferencedSubFlowRequest,
    ImportWorkflowAsReferencedSubFlowResultSuccess,
)
from griptape_nodes.retained_mode.griptape_nodes import GriptapeNodes


class TextStartNode(StartNode):
    """Start Flow node exposing a single ``text`` input to the workflow."""

    def __init__(self, name: str, metadata: dict[Any, Any] | None = None) -> None:
        super().__init__(name, metadata)
        self.add_parameter(
            Parameter(
                name="text",
                type="str",
                default_value="",
                tooltip="Text handed to the workflow",
                allowed_modes={ParameterMode.INPUT, ParameterMode.PROPERTY, ParameterMode.OUTPUT},
            )
        )

    def process(self) -> None:
        self.parameter_output_values["text"] = self.get_parameter_value("text") or ""


class ShoutNode(ControlNode):
    """Uppercases ``text`` and appends an exclamation mark."""

    def __init__(self, name: str, metadata: dict[Any, Any] | None = None) -> None:
        super().__init__(name, metadata)
        self.add_parameter(
            Parameter(
                name="text",
                type="str",
                default_value="",
                tooltip="Text to shout",
                allowed_modes={ParameterMode.INPUT, ParameterMode.PROPERTY},
            )
        )
        self.add_parameter(
            Parameter(
                name="shouted",
                type="str",
                default_value="",
                tooltip="The shouted text",
                allowed_modes={ParameterMode.OUTPUT},
            )
        )

    def process(self) -> None:
        text = self.get_parameter_value("text") or ""
        self.parameter_output_values["shouted"] = f"{text.upper()}!"


class CountdownNode(BaseNode):
    """Drops the first character of ``text`` and takes ``Then`` while there was text to drop."""

    def __init__(self, name: str, metadata: dict[Any, Any] | None = None) -> None:
        super().__init__(name, metadata)
        self.add_parameter(ControlParameterInput(tooltip="Flow in", name="exec_in"))
        self.add_parameter(ControlParameterOutput(tooltip="Taken while text is left", name="Then"))
        self.add_parameter(ControlParameterOutput(tooltip="Taken once text is empty", name="Else"))
        self.add_parameter(
            Parameter(
                name="text",
                type="str",
                default_value="",
                tooltip="Text to count down",
                allowed_modes={ParameterMode.INPUT, ParameterMode.PROPERTY},
            )
        )
        self.add_parameter(
            Parameter(
                name="rest",
                type="str",
                default_value="",
                tooltip="The text without its first character",
                allowed_modes={ParameterMode.OUTPUT},
            )
        )

    def process(self) -> None:
        text = self.get_parameter_value("text") or ""
        self.parameter_output_values["rest"] = text[1:]

    def get_next_control_output(self) -> Parameter | None:
        if self.get_parameter_value("text"):
            return self.get_parameter_by_name("Then")
        return self.get_parameter_by_name("Else")


class FailingNode(ControlNode):
    """Always fails with a ``NodeError``, so a workflow can fail on purpose."""

    FAILURE_MESSAGE = "The fixture node refused to run"

    def process(self) -> None:
        raise NodeError(self.FAILURE_MESSAGE)


class IndexFailingNode(ControlNode):
    """Fails with a reason that depends on the parity of its ``index``, so a loop's iterations disagree."""

    EVEN_FAILURE_MESSAGE = "The fixture node refused an even-numbered item"
    ODD_FAILURE_MESSAGE = "The fixture node refused an odd-numbered item"

    def __init__(self, name: str, metadata: dict[Any, Any] | None = None) -> None:
        super().__init__(name, metadata)
        self.add_parameter(
            Parameter(
                name="index",
                type="int",
                default_value=0,
                tooltip="Position of the item, wired from the loop",
                allowed_modes={ParameterMode.INPUT, ParameterMode.PROPERTY},
            )
        )

    def process(self) -> None:
        if self.get_parameter_value("index") % 2 == 0:
            raise NodeError(self.EVEN_FAILURE_MESSAGE)
        raise NodeError(self.ODD_FAILURE_MESSAGE)


class FixtureGroupNode(SubflowNodeGroup):
    """A group that runs its members in-process and passes their outputs on."""

    async def aprocess(self) -> None:
        await self.execute_subflow()

    def process(self) -> Any:
        pass


class ImportAndRunWorkflowNode(ControlNode):
    """Runs the workflow named by ``workflow_name`` the way the standard library's Subflow Workflow node does.

    It imports the workflow into its own flow, records the imported flow under the ``subflow_name`` metadata
    key and starts it, without entering a nested-workflow scope of its own.
    """

    def __init__(self, name: str, metadata: dict[Any, Any] | None = None) -> None:
        super().__init__(name, metadata)
        self.add_parameter(
            Parameter(
                name="workflow_name",
                type="str",
                default_value="",
                tooltip="Registry key of the workflow to run",
                allowed_modes={ParameterMode.PROPERTY},
            )
        )

    async def aprocess(self) -> None:
        flow_result = GriptapeNodes.handle_request(GetFlowForNodeRequest(node_name=self.name))
        if not isinstance(flow_result, GetFlowForNodeResultSuccess):
            msg = f"Could not find the flow holding the node: {flow_result.result_details}"
            raise NodeError(msg)
        import_result = await GriptapeNodes.ahandle_request(
            ImportWorkflowAsReferencedSubFlowRequest(
                workflow_name=self.get_parameter_value("workflow_name"),
                flow_name=flow_result.flow_name,
                imported_flow_metadata={"transient": True},
            )
        )
        if not isinstance(import_result, ImportWorkflowAsReferencedSubFlowResultSuccess):
            msg = f"Could not import the workflow: {import_result.result_details}"
            raise NodeError(msg)
        subflow_name = import_result.created_flow_name
        GriptapeNodes.handle_request(
            SetNodeMetadataRequest(node_name=self.name, metadata={"subflow_name": subflow_name})
        )
        run_result = await GriptapeNodes.ahandle_request(StartLocalSubflowRequest(flow_name=subflow_name))
        if not isinstance(run_result, StartLocalSubflowResultSuccess):
            msg = f"The workflow failed: {run_result.result_details}"
            raise NodeError(msg)

    def process(self) -> None:
        pass


class NestingProbeNode(ControlNode):
    """Asks the engine for the loop pass it runs in, and keeps every answer in ``found``."""

    found: ClassVar[list[GetLoopPassForNodeResultSuccess]] = []

    def process(self) -> None:
        result = GriptapeNodes.handle_request(GetLoopPassForNodeRequest(node_name=self.name))
        if not isinstance(result, GetLoopPassForNodeResultSuccess):
            msg = f"Could not look up the loop pass: {result.result_details}"
            raise NodeError(msg)
        NestingProbeNode.found.append(result)


class TextEndNode(EndNode):
    """End Flow node exposing a single ``result`` output from the workflow."""

    def __init__(self, name: str, metadata: dict[Any, Any] | None = None) -> None:
        super().__init__(name, metadata)
        self.add_parameter(
            Parameter(
                name="result",
                type="str",
                default_value="",
                tooltip="Text produced by the workflow",
                allowed_modes={ParameterMode.INPUT, ParameterMode.PROPERTY, ParameterMode.OUTPUT},
            )
        )
