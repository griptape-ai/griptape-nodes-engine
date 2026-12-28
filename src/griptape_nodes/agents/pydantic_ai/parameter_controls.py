"""The sidebar agent's tool for putting node parameters in the chat as live controls.

The editor draws each parameter with the node's own control and sends the user's changes straight to
the node, so the tool changes nothing: it checks the parameters exist and names the workflow they are in.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Annotated, Any

from pydantic import BaseModel, ConfigDict, Field
from pydantic_ai.exceptions import ModelRetry
from pydantic_ai.toolsets import FunctionToolset

from griptape_nodes.agents.pydantic_ai.mcp_servers import DEFAULT_TOOL_MAX_RETRIES
from griptape_nodes.retained_mode.events.flow_events import GetFlowSummaryRequest, GetFlowSummaryResultSuccess
from griptape_nodes.retained_mode.events.node_events import (
    ListParametersOnNodeRequest,
    ListParametersOnNodeResultSuccess,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from griptape_nodes.retained_mode.runtime.workflow_runtime import WorkflowRuntime

PARAMETER_CONTROLS_TOOL_NAME = "show_parameter_controls"

# A valid call's arguments are streamed to the editor whole, so these bound them.
MAX_PARAMETERS = 20
MAX_NAME_LENGTH = 200

PARAMETER_CONTROLS_INSTRUCTIONS = (
    "Showing controls:\n"
    "  - When the user wants to adjust something by eye rather than to a value they named, find the node and "
    f"parameter with the GriptapeNodes tools and call {PARAMETER_CONTROLS_TOOL_NAME} instead of asking for a "
    "number.\n"
    "  - Include the node's preview widget parameter (preview on the Adjust Image nodes) or its result image, so "
    "the user sees the effect.\n"
    "  - Pass min and max only to narrow a range the user asked about.\n"
    "  - When the user names a value, set it with GriptapeNodes_SetParameterValueRequest instead.\n"
)

SHOWN_MESSAGE = (
    "The user sees these parameters as controls in the chat. Their changes go straight to the nodes without "
    "telling you, so read a value back with GriptapeNodes_GetParameterValueRequest when you need it."
)

NO_WORKFLOW_MESSAGE = "Attempted to show parameter controls. Failed because no workflow is open in this chat."

# The editor draws only JSON numbers, so a quoted or non-finite number fails here rather than there.
_Number = Annotated[float, Field(strict=True, allow_inf_nan=False)]


class ShownParameter(BaseModel):
    model_config = ConfigDict(extra="forbid")

    node_name: str = Field(max_length=MAX_NAME_LENGTH, description="The node's name, as the flow lists it.")
    parameter_name: str = Field(max_length=MAX_NAME_LENGTH, description="The parameter's name on that node.")
    min: _Number | None = Field(default=None, description="With max, draws a number as a slider from min to max.")
    max: _Number | None = Field(default=None, description="With min, draws a number as a slider from min to max.")
    step: _Number | None = Field(default=None, description="The step of a number's control, above 0.")


class ParameterControlsToolset(FunctionToolset[Any]):
    def __init__(self, acting_workflow: Callable[[], WorkflowRuntime | None]) -> None:
        super().__init__(max_retries=DEFAULT_TOOL_MAX_RETRIES, instructions=PARAMETER_CONTROLS_INSTRUCTIONS)
        # Asked at each call, since the agent can open another workflow partway through a reply.
        self._acting_workflow = acting_workflow
        self.add_function(self.show_parameter_controls, name=PARAMETER_CONTROLS_TOOL_NAME)

    async def show_parameter_controls(
        self, parameters: Annotated[list[ShownParameter], Field(min_length=1, max_length=MAX_PARAMETERS)]
    ) -> dict[str, str]:
        """Show node parameters in the chat as controls the user can change, drawn like the node's own.

        Args:
            parameters: The parameters to show, with the node's preview or result image among them.
        """
        workflow = self._acting_workflow()
        if workflow is None:
            raise ModelRetry(NO_WORKFLOW_MESSAGE)
        misses = await _misses(workflow, parameters)
        if misses:
            lines = ["Attempted to show parameter controls. Failed because some names aren't in the workflow:"]
            lines.extend(f"- {miss}" for miss in misses)
            raise ModelRetry("\n".join(lines))
        return {"workflow_id": workflow.workflow_id, "message": SHOWN_MESSAGE}


async def _misses(workflow: WorkflowRuntime, parameters: Sequence[ShownParameter]) -> list[str]:
    wanted: dict[str, list[str]] = {}
    for shown in parameters:
        wanted.setdefault(shown.node_name, []).append(shown.parameter_name)

    misses: list[str] = []
    missing_nodes: list[str] = []
    for node_name, parameter_names in wanted.items():
        listed = await workflow.ahandle_request(
            ListParametersOnNodeRequest(node_name=node_name, broadcast_result=False, failure_log_level=logging.DEBUG)
        )
        if not isinstance(listed, ListParametersOnNodeResultSuccess):
            missing_nodes.append(node_name)
            continue
        absent = [name for name in dict.fromkeys(parameter_names) if name not in listed.parameter_names]
        if absent:
            misses.append(
                f"The node '{node_name}' has no parameter {_quoted(absent)}. "
                f"Its parameters are {_quoted(listed.parameter_names)}."
            )
    if missing_nodes:
        misses.insert(0, await _missing_nodes_line(workflow, missing_nodes))
    return misses


async def _missing_nodes_line(workflow: WorkflowRuntime, missing_nodes: list[str]) -> str:
    line = f"The workflow has no node {_quoted(missing_nodes)}."
    summary = await workflow.ahandle_request(
        GetFlowSummaryRequest(broadcast_result=False, failure_log_level=logging.DEBUG)
    )
    if not isinstance(summary, GetFlowSummaryResultSuccess) or not summary.nodes:
        return f"{line} It has no nodes."
    return f"{line} Its nodes are {_quoted([node.name for node in summary.nodes])}."


def _quoted(names: Sequence[str]) -> str:
    return ", ".join(f"'{name}'" for name in names)
