"""Project activation re-merges config, exercised through a real Engine against real files on disk.

Before this re-merge, a project template's `environment` entries (the `GTN_CONFIG_*` values that
pin a setting for the life of the engine) only reached `merged_config` at the NEXT unrelated
config write. At boot and on worker adoption that write never happens, so the value sat in
`os.environ` without ever taking effect. `_activate_project` now calls `load_configs()` right after
`_apply_project_env`, so the mock-based project-manager suite (which stubs `ConfigManager` and so
cannot observe a real re-merge) cannot cover this; these tests build a real Engine instead.
"""

import json
import os
from pathlib import Path

from griptape_nodes.common.project_templates import ProjectTemplate
from griptape_nodes.retained_mode.engine import Engine
from griptape_nodes.retained_mode.events.project_events import (
    LoadProjectTemplateRequest,
    LoadProjectTemplateResultSuccess,
    SetCurrentProjectRequest,
)
from griptape_nodes.retained_mode.managers.settings import WORKER_LIBRARY_LOAD_TIMEOUT_KEY

ENV_TIMEOUT_VAR = "GTN_CONFIG_WORKER__LIBRARY_LOAD_TIMEOUT_S"
ENV_ECHO_VAR = "GTN_ECHO_WORKSPACE"


def _write_project_template(path: Path, *, name: str, environment: dict[str, str]) -> None:
    lines = [
        f'project_template_schema_version: "{ProjectTemplate.LATEST_SCHEMA_VERSION}"',
        f"name: {name}",
        "environment:",
    ]
    lines.extend(f'  {key}: "{value}"' for key, value in environment.items())
    path.write_text("\n".join(lines) + "\n")


class TestProjectActivationRemergesTemplateEnv:
    """A project template's `GTN_CONFIG_*` environment values take effect as activation returns."""

    def test_template_env_reaches_merged_config_at_activation(self, engine: Engine, tmp_path: Path) -> None:
        """`GTN_CONFIG_WORKER__LIBRARY_LOAD_TIMEOUT_S` in a template's environment is merged immediately.

        No further config write happens in this test: if the re-merge regressed, the pinned
        timeout would sit in `os.environ` but `get_config_value` would still report the old one.
        """
        original_workspace = engine.config_manager.workspace_path
        project_dir = tmp_path / "templated"
        project_dir.mkdir()
        project_yml = project_dir / "griptape-nodes-project.yml"
        _write_project_template(project_yml, name="Templated Project", environment={ENV_TIMEOUT_VAR: "123"})
        os.environ.pop(ENV_TIMEOUT_VAR, None)

        try:
            load_result = engine.handle_request(LoadProjectTemplateRequest(project_path=project_yml))
            assert isinstance(load_result, LoadProjectTemplateResultSuccess)

            engine.handle_request(SetCurrentProjectRequest(project_id=load_result.project_id))

            assert os.environ[ENV_TIMEOUT_VAR] == "123"
            assert engine.config_manager.get_config_value(WORKER_LIBRARY_LOAD_TIMEOUT_KEY) == 123.0  # noqa: PLR2004
        finally:
            engine.handle_request(SetCurrentProjectRequest(project_id=None))
            engine.config_manager.workspace_path = original_workspace
            os.environ.pop(ENV_TIMEOUT_VAR, None)

    def test_template_env_workspace_dir_resolves_after_workspace_layer_repoints_it(
        self, engine: Engine, tmp_path: Path
    ) -> None:
        """`{workspace_dir}` in a template's environment resolves to the workspace activation settles on.

        The project-adjacent config declares `workspace_directory` as `ws1`; `ws1`'s own config
        file then re-points `workspace_directory` to `ws2`. `_apply_project_env` must run after
        that re-pointing resolves, or `{workspace_dir}` would bake in `ws1` -- a directory
        activation never actually uses as the workspace.
        """
        original_workspace = engine.config_manager.workspace_path
        project_dir = tmp_path / "project"
        project_dir.mkdir()
        ws1 = tmp_path / "ws1"
        ws2 = tmp_path / "ws2"
        ws1.mkdir()
        ws2.mkdir()

        (project_dir / "griptape_nodes_config.json").write_text(json.dumps({"workspace_directory": str(ws1)}))
        (ws1 / "griptape_nodes_config.json").write_text(json.dumps({"workspace_directory": str(ws2)}))

        project_yml = project_dir / "griptape-nodes-project.yml"
        _write_project_template(
            project_yml, name="Repointed Project", environment={ENV_ECHO_VAR: "{workspace_dir}/echo"}
        )
        os.environ.pop(ENV_ECHO_VAR, None)

        try:
            load_result = engine.handle_request(LoadProjectTemplateRequest(project_path=project_yml))
            assert isinstance(load_result, LoadProjectTemplateResultSuccess)

            engine.handle_request(SetCurrentProjectRequest(project_id=load_result.project_id))

            assert Path(engine.config_manager.workspace_path) == ws2
            assert os.environ[ENV_ECHO_VAR] == f"{ws2}/echo"
        finally:
            engine.handle_request(SetCurrentProjectRequest(project_id=None))
            engine.config_manager.workspace_path = original_workspace
            os.environ.pop(ENV_ECHO_VAR, None)
