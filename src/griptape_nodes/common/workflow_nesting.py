"""What the engine remembers about each workflow imported into another one.

A node that runs a workflow (a Workflow node, or the standard library's `SubflowWorkflowNode`) imports
that workflow's file into a flow of its own. The engine records, on that flow, which workflow it was,
which file was read and the hash of the bytes that ran, so a provenance record can say which version
of the inner workflow produced an output even if the file is edited later.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class ImportedWorkflow:
    """The workflow an import ran into a flow.

    Args:
        workflow_name: The workflow's registry name.
        file_path: The workflow's file, as the registry records it.
        file_hash: The hash of the file's bytes as they ran ('blake2b-256:<hex>'), or None when the
            runner didn't report one.
    """

    workflow_name: str
    file_path: str
    file_hash: str | None
