"""Tests for SubprocessWorkflowExecutor orchestrator workflow context handoff (issue #6262)."""

from __future__ import annotations

from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, patch

import pytest

from griptape_nodes.bootstrap.workflow_executors.local_workflow_executor import LocalWorkflowExecutor
from griptape_nodes.bootstrap.workflow_executors.subprocess_workflow_executor import SubprocessWorkflowExecutor
from griptape_nodes.common.workflow_context_handoff import WorkflowContextSnapshot
from griptape_nodes.retained_mode.events.project_events import (
    GetCurrentProjectRequest,
    GetCurrentProjectResultSuccess,
)

if TYPE_CHECKING:
    from pathlib import Path

    from griptape_nodes.retained_mode.engine import Engine


@pytest.mark.asyncio
async def test_arun_passes_orchestrator_workflow_context_to_subprocess(tmp_path: Path) -> None:
    """Isolated Execution must tell the subprocess the editor workflow folder, not the temp copy's."""
    workflow_file = tmp_path / "editor_workflow.py"
    workflow_file.write_text("# stub\n", encoding="utf-8")
    orchestrator_dir = tmp_path / "shot_folder"
    orchestrator_dir.mkdir()

    captured_args: list[list[str]] = []

    async def capture_execute(*_args: object, **kwargs: object) -> None:
        script_args = kwargs.get("args", [])
        assert isinstance(script_args, list)
        captured_args.append(script_args)

    executor = SubprocessWorkflowExecutor(
        workflow_path=str(workflow_file),
        orchestrator_workflow_context=WorkflowContextSnapshot(
            workflow_id="wf-id",
            name="shots/lighting",
            file_path=str(orchestrator_dir / "lighting.py"),
            working_directory=str(orchestrator_dir),
        ),
    )

    with (
        patch.object(executor, "execute_python_script", side_effect=capture_execute),
        patch.object(executor, "_start_websocket_listener", new=AsyncMock()),
        patch.object(executor, "_stop_websocket_listener", new=AsyncMock()),
    ):
        await executor.arun(flow_input={})

    assert captured_args, "subprocess should have been started"
    args = captured_args[0]
    assert "--orchestrator-workflow-file-path" in args
    file_path_index = args.index("--orchestrator-workflow-file-path") + 1
    assert args[file_path_index] == str(orchestrator_dir / "lighting.py")
    assert "--orchestrator-workflow-working-directory" in args
    working_dir_index = args.index("--orchestrator-workflow-working-directory") + 1
    assert args[working_dir_index] == str(orchestrator_dir)


def test_apply_orchestrator_workflow_context_points_project_paths_at_editor_folder(
    tmp_path: Path, engine: Engine
) -> None:
    """After handoff, `{workflow_dir}` answers from the orchestrator workflow, not the temp copy."""
    editor_dir = tmp_path / "editor_shot"
    editor_dir.mkdir()
    editor_file = editor_dir / "workflow.py"
    editor_file.write_text("# editor\n", encoding="utf-8")

    temp_dir = tmp_path / "temp_copy"
    temp_dir.mkdir()
    temp_file = temp_dir / "workflow.py"
    temp_file.write_text("# temp\n", encoding="utf-8")

    engine.config_manager.workspace_path = tmp_path
    context_manager = engine.context_manager
    context_manager.push_workflow(file_path=str(temp_file))
    workflow = engine.current_workflow_or_none()
    assert workflow is not None
    entry_before = engine.workflow_registry.get(workflow.workflow_id)
    assert entry_before.absolute_path == temp_file.resolve()

    try:
        executor = LocalWorkflowExecutor(
            orchestrator_workflow_file_path=str(editor_file),
            orchestrator_workflow_working_directory=str(editor_dir),
        )
        executor._apply_orchestrator_workflow_context()

        entry_after = engine.workflow_registry.get(workflow.workflow_id)
        assert entry_after.absolute_path == editor_file.resolve()
        current_project = engine.handle_request(GetCurrentProjectRequest())
        assert isinstance(current_project, GetCurrentProjectResultSuccess)
        resolved_dir = engine.project_manager._resolve_workflow_dir(
            current_project.project_info,
            workflow,
        )
        assert resolved_dir == str(editor_dir.resolve())
    finally:
        context_manager.pop_workflow()
