"""Which workflows a node runs inside, and what the engine remembers about each import.

A node that runs a workflow (a Workflow node, or the standard library's `SubflowWorkflowNode`) imports
that workflow's file into a flow of its own. The engine records, on that flow, which file was read and
the hash of the bytes that ran, so a provenance record can say which version of the inner workflow
produced an output even if the file is edited later. The workflow's name is already on the flow, in
`flow_to_referenced_workflow_name`.

`GetLoopPassForNodeRequest` builds a `NodeNesting` from those records: each node that runs a
workflow around the node asked about, with the loop passes around each.
"""

from __future__ import annotations

from dataclasses import dataclass

# Imported at runtime: the event converters read the result's annotations, the way events modules import them.
from griptape_nodes.common.loop_body_scope import LoopPass  # noqa: TC001


@dataclass(frozen=True)
class ImportedWorkflow:
    """The workflow file an import ran into a flow.

    Args:
        file_path: The workflow's file, as the registry records it.
        file_hash: The hash of the file's bytes as they ran ('blake2b-256:<hex>').
    """

    file_path: str
    file_hash: str


@dataclass(frozen=True)
class WorkflowNodeLevel:
    """One node that runs an imported workflow, among those a node runs inside.

    Args:
        node_name: The node that runs the workflow, named as the workflow holding it names it: the
            node the artist placed, not a loop's copy of it, and not the name an import gave it.
        workflow_name: The registry name of the workflow the node runs.
        workflow_file_path: That workflow's file, as the registry records it.
        workflow_file_hash: The hash of the file's bytes as they ran ('blake2b-256:<hex>').
        depth: The level's nesting depth, starting at 1 for the node on the canvas and counting every
            level, whichever workflow it runs.
        loop_passes: The pass of each loop around the node, in the workflow holding it, outermost
            loop first. Loop nodes are named the way `node_name` is.
    """

    node_name: str
    workflow_name: str
    workflow_file_path: str
    workflow_file_hash: str
    depth: int
    loop_passes: tuple[LoopPass, ...]


@dataclass(frozen=True)
class NodeNesting:
    """Every node that runs an imported workflow around a node, and every loop pass, outermost first.

    Args:
        node_name: The node, named as the innermost workflow holding it names it.
        workflow_nodes: The nodes that run an imported workflow around it, outermost first. Empty
            when the node runs on the canvas.
        loop_passes: The pass of each loop around the node inside the innermost workflow, outermost
            loop first.
    """

    node_name: str
    workflow_nodes: tuple[WorkflowNodeLevel, ...]
    loop_passes: tuple[LoopPass, ...]
